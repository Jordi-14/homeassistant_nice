"""Native command references, bounded movement, cancellation and scoped stops."""

import asyncio
import threading
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.exceptions import HomeAssistantError

from custom_components.nice_bidiwifi import motor_control
from custom_components.nice_bidiwifi.controller_catalog import PARAMETERS_BY_KEY
from custom_components.nice_bidiwifi.entities.motor_cover import (
    MotorCover,
    setup_motor_covers,
)
from custom_components.nice_bidiwifi.errors import (
    NiceBidiConnectionError,
)
from custom_components.nice_bidiwifi.models.commands import CommandReceipt
from custom_components.nice_bidiwifi.models.events import (
    NiceEvent,
    NiceEventCategory,
    NiceEventKind,
)
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo
from custom_components.nice_bidiwifi.protocol.t4.motor_actions import (
    build_motor_action_frame,
)
from custom_components.nice_bidiwifi.scheduler import OperationPriority
from tests.conftest import FakeClient, make_device_info
from tests.native_menu_fixtures import install_menu_fixture, set_pro_controls
from tests.test_client import _client
from tests.test_connection_router import _router
from tests.test_controller_menu import instance
from tests.test_entity_update_churn import add_entity, changes, flush


@pytest.mark.parametrize(
    "motor,direction,frame",
    [
        (0, "stop", "55 0c 00 03 50 91 01 05 c6 01 c1 00 64 a4 0c"),
        (0, "open", "55 0c 00 03 50 91 01 05 c6 01 c1 01 64 a5 0c"),
        (0, "close", "55 0c 00 03 50 91 01 05 c6 01 c1 02 64 a6 0c"),
        (1, "stop", "55 0c 00 03 50 91 01 05 c6 01 c1 10 64 b4 0c"),
        (1, "open", "55 0c 00 03 50 91 01 05 c6 01 c1 11 64 b5 0c"),
        (1, "close", "55 0c 00 03 50 91 01 05 c6 01 c1 12 64 b6 0c"),
    ],
)
def test_frames_match_supplied_native_compilepackage(motor, direction, frame):
    # Independent reference: ARM64 compilePackage @21D30 with the real command map.
    assert build_motor_action_frame(motor, direction) == bytes.fromhex(frame)


@pytest.mark.parametrize(
    "motor,direction",
    [(True, "open"), (-1, "open"), (2, "stop"), (0, "invalid"), (0.0, "open")],
)
def test_unbound_motor_commands_are_rejected_before_io(motor, direction):
    client = _client()
    client._ensure_connected_locked = Mock(side_effect=AssertionError("Unexpected IO"))
    with pytest.raises(ValueError):
        client.send_motor_action(motor, direction)
    client._ensure_connected_locked.assert_not_called()


def test_uncertain_native_pulse_is_not_replayed(monkeypatch):
    client = _client()
    monkeypatch.setattr(client, "_ensure_connected_locked", lambda: None)
    send = Mock(side_effect=OSError("lost response"))
    monkeypatch.setattr(client, "_t4_request_locked", send)
    with pytest.raises(NiceBidiConnectionError):
        client.send_motor_action(0, "open")
    assert send.call_count == 1
    assert send.call_args.args[0] == "DEP"
    assert send.call_args.args[1] == build_motor_action_frame(0, "open")


def test_start_callback_occurs_only_immediately_before_the_native_request(monkeypatch):
    client = _client()
    order = []
    monkeypatch.setattr(
        client, "_ensure_connected_locked", lambda: order.append("connected")
    )
    monkeypatch.setattr(
        client,
        "_t4_request_locked",
        lambda *args: (order.append("wire") or b"<Response/>", []),
    )
    client.send_motor_action(
        0,
        "open",
        before_dispatch=lambda: order.append("guard"),
        on_dispatch=lambda: order.append("dispatched"),
    )
    assert order[-3:] == ["guard", "dispatched", "wire"]
    assert order.index("connected") < order.index("dispatched")


def test_router_motor_stop_has_stop_priority_and_uses_manual_transport(monkeypatch):
    router, _, _ = _router("local_only")
    call = Mock()
    monkeypatch.setattr(router, "_write", call)
    router.send_motor_action(1, "stop")
    assert call.call_args.args == ("send_motor_action", 1, "stop")
    assert call.call_args.kwargs["operation_priority"] is OperationPriority.STOP
    router.send_motor_action(0, "open")
    assert call.call_args.kwargs["operation_priority"] is OperationPriority.CONTROL
    router.close()


# Motion is exercised only against this scripted controller, never a real gate.


INFO = DmpInfo(2, 0, 0x13, 0x81, minimum=0, maximum=1000, step=1, array_size=2)


class MotorClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.dmp_info = {(4, p): INFO for p in motor_control.POSITION_PARAMETERS}
        self.positions = {0: 0, 1: 1000}
        self.opened = {0: 1000, 1: 1000}
        self.closed = {0: 0, 1: 0}
        self.motor_calls = []
        self.step = 250
        self.before_send = None
        self.before_read = None
        self.fail_start = False
        self.fail_stop = False
        self._motor_send_lock = threading.RLock()

    def read_dmp_indexed(self, group, parameter, index, **kwargs):
        if self.before_read:
            self.before_read(parameter, index)
        mapping = {0x11: self.positions, 0x18: self.opened, 0x19: self.closed}[
            parameter
        ]
        return bytes([index]) + mapping[index].to_bytes(2, "big")

    def open_motor_session(self, scope, *, before_dispatch):
        from types import SimpleNamespace
        before_dispatch()
        return SimpleNamespace(report=lambda: {"scripted": True})

    def end_motor_session(self, session):
        pass

    def send_motor_action(
        self, motor, direction, *, before_dispatch=None, on_dispatch=None, on_sent=None
    ):
        if self.before_send:
            self.before_send(motor, direction)
        with self._motor_send_lock:
            if before_dispatch:
                before_dispatch()
            if on_dispatch:
                on_dispatch()
            self.motor_calls.append((motor, direction))
            if on_sent:
                on_sent()
            if direction == "stop":
                if self.fail_stop:
                    raise NiceBidiConnectionError("Stop acknowledgement lost")
            else:
                if self.fail_start:
                    raise NiceBidiConnectionError("Start acknowledgement lost")
                delta = self.step if direction == "open" else -self.step
                self.positions[motor] = max(
                    self.closed[motor],
                    min(self.opened[motor], self.positions[motor] + delta),
                )
            return CommandReceipt()


async def fixture_owner(hass, monkeypatch):
    owner = await instance(hass)
    owner.client = MotorClient()
    owner.async_set_updated_data(replace(owner.data, obstacle=False))
    owner.device_info = make_device_info(
        device_product="MC824H", device_description="HYKE"
    )
    await owner.access.async_refresh()
    monkeypatch.setattr(owner.configuration, "schedule_pro_metadata", lambda: None)
    monkeypatch.setattr(owner, "_request_refresh_in_background", Mock())
    install_menu_fixture(owner, bytes.fromhex("70 11 70 18 70 19"))
    await owner.controller_menu.async_refresh()
    for p in motor_control.POSITION_PARAMETERS:
        owner.parameters.record_info(owner.parameters.address(4, p), INFO)
        for motor in range(2):
            raw = owner.client.read_dmp_indexed(4, p, motor)
            owner.parameters.observe(owner.parameters.address(4, p, index=motor), raw)
    monkeypatch.setattr(motor_control, "HEARTBEAT_SECONDS", 0.03)
    monkeypatch.setattr(motor_control, "FEEDBACK_INTERVAL", 0.01)
    monkeypatch.setattr(motor_control, "FEEDBACK_MAX_AGE", 1.0)
    monkeypatch.setattr(motor_control, "PROGRESS_TIMEOUT", 0.5)
    monkeypatch.setattr(motor_control, "MAX_TRAVEL_SECONDS", 3.0)
    return owner


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.001)


async def finished(owner):
    await until(lambda: not owner.motor_control.busy)


async def test_real_motor_covers_discover_once_and_do_not_create_jog_buttons(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    entities = []
    remove = setup_motor_covers(owner, owner.config_entry, entities.extend)
    try:
        assert len(entities) == 2
        assert [x.name for x in entities] == ["Motor M1", "Motor M2"]
        assert all(
            isinstance(x, MotorCover) and not x.entity_registry_enabled_default
            for x in entities
        )
        assert len({x.unique_id for x in entities}) == 2
        owner.async_update_listeners()
        assert len(entities) == 2
        assert (
            entities[0].current_cover_position == 0
            and entities[1].current_cover_position == 100
        )
        assert (
            entities[0].supported_features
            == CoverEntityFeature.OPEN
            | CoverEntityFeature.CLOSE
            | CoverEntityFeature.STOP
            | CoverEntityFeature.SET_POSITION
        )
    finally:
        remove()
        await owner.async_shutdown()


async def test_percentage_uses_each_motors_own_limits_and_handles_reversed_encoder(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    try:
        values = {
            0x11: {0: 600, 1: 600},
            0x18: {0: 1000, 1: 200},
            0x19: {0: 200, 1: 1000},
        }
        for p, motors in values.items():
            for i, v in motors.items():
                owner.parameters.observe(
                    owner.parameters.address(4, p, index=i),
                    bytes([i]) + v.to_bytes(2, "big"),
                )
        assert owner.motor_control.position(0).percent == 50
        assert owner.motor_control.position(1).percent == 50
        assert MotorCover(owner, owner.config_entry, 0).current_cover_position == 50
        assert owner.client.motor_calls == []
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize(
    "bad", ["missing", "zero_span", "units", "array_count", "invalid_reading"]
)
async def test_unreliable_bounds_or_position_never_enable_automatic_motion(
    hass, monkeypatch, bad
):
    owner = await fixture_owner(hass, monkeypatch)
    if bad == "missing":
        owner.parameters.observe(owner.parameters.address(4, 0x19, index=0), None)
    elif bad == "zero_span":
        owner.parameters.observe(
            owner.parameters.address(4, 0x18, index=0), b"\x00\x00\x00"
        )
    elif bad == "units":
        owner.parameters.record_info(
            owner.parameters.address(4, 0x18), replace(INFO, function=0x17)
        )
    elif bad == "array_count":
        owner.parameters.record_info(
            owner.parameters.address(4, 0x19), replace(INFO, array_size=1)
        )
    else:
        owner.parameters.observe(
            owner.parameters.address(4, 0x11, index=0), b"\x00\xff\xff"
        )
    try:
        cover = MotorCover(owner, owner.config_entry, 0)
        assert cover.current_cover_position is None
        assert not cover.supported_features & CoverEntityFeature.SET_POSITION
        with pytest.raises(HomeAssistantError):
            await cover.async_open_cover()
        assert not owner.client.motor_calls
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize("target", [100, 50, 0])
async def test_cover_moves_to_confirmed_target_and_stops_without_changing_controller_parameters(
    hass, monkeypatch, target
):
    owner = await fixture_owner(hass, monkeypatch)
    motor = 0
    if target == 0:
        owner.client.positions[0] = 1000
    for p in motor_control.POSITION_PARAMETERS:
        raw = owner.client.read_dmp_indexed(4, p, 0)
        owner.parameters.observe(owner.parameters.address(4, p, index=0), raw)
    before = dict(owner.client.opened), dict(owner.client.closed)
    try:
        await MotorCover(owner, owner.config_entry, motor).async_set_cover_position(
            position=target
        )
        await finished(owner)
        direction = "close" if target == 0 else "open"
        assert owner.client.motor_calls[-1] == (motor, "stop")
        assert all(call == (motor, direction) for call in owner.client.motor_calls[:-1])
        assert owner.motor_control.position(motor).percent == target
        assert owner.motor_control.last_reason == "target_reached"
        assert not owner.client.dmp_writes
        assert before == (owner.client.opened, owner.client.closed)
        assert owner.client.positions[1] == 1000
        assert owner.position_controller.animation.action is None
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize(
    "motor,target,positions", [(0, 100, {0: 0, 1: 0}), (1, 0, {0: 1000, 1: 1000})]
)
async def test_independent_motor_motion_does_not_require_a_fixed_peer_endpoint(
    hass, monkeypatch, motor, target, positions
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.positions = positions
    peer_before = positions[1 - motor]
    try:
        await owner.motor_control.async_move(motor, target)
        await finished(owner)
        assert owner.motor_control.position(motor).percent == target
        assert owner.client.positions[1 - motor] == peer_before
        assert owner.client.motor_calls[-1] == (motor, "stop")
        assert all(index == motor for index, _ in owner.client.motor_calls)
        assert owner.motor_control.last_reason == "target_reached"
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize(
    "change",
    ["pro", "role", "calibration", "moving", "installer", "readonly_positions"],
)
async def test_failed_preflight_sends_no_movement(hass, monkeypatch, change):
    owner = await fixture_owner(hass, monkeypatch)
    if change == "pro":
        set_pro_controls(owner, False)
    elif change == "role":
        owner.access.invalidate()
    elif change == "calibration":
        owner.calibration_controller.calibration_state = "running"
    elif change == "moving":
        owner.async_set_updated_data(replace(owner.data, state="opening"))
    elif change == "installer":
        monkeypatch.setattr(
            owner.lifecycle,
            "require_idle",
            Mock(side_effect=HomeAssistantError("Installer busy")),
        )
    else:
        install_menu_fixture(owner, bytes.fromhex("40 11 40 18 40 19"))
        await owner.controller_menu.async_refresh()
    try:
        with pytest.raises(HomeAssistantError):
            await owner.motor_control.async_move(0, 100)
        assert owner.client.motor_calls == []
    finally:
        owner.calibration_controller.calibration_state = "idle"
        await owner.async_shutdown()


@pytest.mark.parametrize(
    "change", ["scope", "generation", "identity", "metadata", "ratio", "role"]
)
async def test_queued_pulses_recheck_scoped_evidence_before_transmission(
    hass, monkeypatch, change
):
    owner = await fixture_owner(hass, monkeypatch)

    def change_before(motor, direction):
        if direction == "stop":
            return
        if change == "scope":
            owner.client.reconnect_count += 1
        elif change == "generation":
            owner.observations.generation += 1
        elif change == "identity":
            owner.device_info = replace(
                owner.device_info, device_fw_version="different"
            )
        elif change == "metadata":
            owner.parameters.record_info(
                owner.parameters.address(4, 0x11), replace(INFO, array_size=1)
            )
        elif change == "ratio":
            owner.parameters.record_position_ratio(b"\x02")
        else:
            owner.access.invalidate()

    owner.client.before_send = change_before
    try:
        with pytest.raises(HomeAssistantError):
            await owner.motor_control.async_move(0, 100)
        assert not owner.client.motor_calls
    finally:
        await owner.async_shutdown()


async def test_uncertain_start_is_not_replayed_and_still_attempts_stop(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.fail_start = True
    try:
        with pytest.raises(HomeAssistantError):
            await owner.motor_control.async_move(0, 100)
        assert owner.client.motor_calls == [(0, "open"), (0, "stop")]
        assert not owner.motor_control.busy
    finally:
        await owner.async_shutdown()


async def test_unknown_stop_blocks_another_movement_until_explicit_stop(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.fail_stop = True
    try:
        await owner.motor_control.async_move(0, 50)
        await finished(owner)
        assert owner.motor_control.last_stop == "unknown"
        with pytest.raises(HomeAssistantError, match="previous stop"):
            await owner.motor_control.async_move(0, 100)
        owner.client.fail_stop = False
        await owner.motor_control.async_stop(0)
        assert owner.motor_control.last_stop == "accepted"
    finally:
        await owner.async_shutdown()


async def test_stalled_motor_stops_without_restarting_it(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 0
    try:
        await owner.motor_control.async_move(0, 100)
        await finished(owner)
        assert owner.client.motor_calls[-1] == (0, "stop")
        count = len(owner.client.motor_calls)
        await asyncio.sleep(0.05)
        assert len(owner.client.motor_calls) == count
        assert owner.motor_control.last_error == "NiceParameterError"
    finally:
        await owner.async_shutdown()


async def test_explicit_stop_remains_usable_during_motion_after_pro_is_disabled(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 10
    try:
        await owner.motor_control.async_move(0, 100)
        set_pro_controls(owner, False)
        owner.access.invalidate()
        await owner.motor_control.async_stop(0)
        assert not owner.motor_control.busy
        assert owner.client.motor_calls[-1] == (0, "stop")
    finally:
        await owner.async_shutdown()


async def test_global_gate_command_runs_after_all_owned_motor_stops(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 10
    owner.client.send_action = lambda action, **kwargs: owner.client.motor_calls.append(
        ("gate", action)
    )
    try:
        await owner.motor_control.async_move(0, 100)
        await owner.async_send_action("open")
        assert owner.client.motor_calls[-2:] == [(0, "stop"), ("gate", "open")]
        await asyncio.sleep(0.05)
        assert owner.client.motor_calls[-1] == ("gate", "open")
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize(
    "event_type", ["force", "obstruction", "foreign_stop", "endpoint"]
)
async def test_controller_intervention_cancels_keepalive_and_never_resumes(
    hass, monkeypatch, event_type
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 10
    try:
        await owner.motor_control.async_move(0, 100)
        event = NiceEvent(
            NiceEventKind.CHANGE,
            NiceEventCategory.STATE_CHANGE,
            datetime.now(UTC),
            t4_change_state="force_limiter_intervent"
            if event_type == "force"
            else "stopped_in_opened"
            if event_type == "endpoint"
            else "stopped_for_command_arrival"
            if event_type == "foreign_stop"
            else None,
            obstruction=True if event_type == "obstruction" else None,
        )
        owner.motor_control.observe_event(event)
        await finished(owner)
        assert owner.client.motor_calls[-1] == (0, "stop")
        count = len(owner.client.motor_calls)
        await asyncio.sleep(0.05)
        assert len(owner.client.motor_calls) == count
    finally:
        await owner.async_shutdown()


async def test_actual_event_controller_delivers_manual_motor_intervention(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 10
    try:
        await owner.motor_control.async_move(0, 100)
        owner.event_controller._apply_event(
            NiceEvent(
                NiceEventKind.CHANGE,
                NiceEventCategory.STATE_CHANGE,
                datetime.now(UTC),
                t4_change_state="force_limiter_intervent",
            )
        )
        await finished(owner)
        assert owner.motor_control.last_reason == "controller_intervention"
    finally:
        await owner.async_shutdown()


async def test_shutdown_stops_motor_before_closing_and_prevents_restart(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 10
    await owner.motor_control.async_move(0, 100)
    await owner.async_shutdown()
    assert owner.client.motor_calls[-1] == (0, "stop")
    with pytest.raises(HomeAssistantError):
        await owner.motor_control.async_move(0, 100)


@pytest.mark.parametrize("bad", [True, float("nan"), float("inf"), -1, 101, "50"])
async def test_invalid_motor_targets_never_create_jobs(hass, monkeypatch, bad):
    owner = await fixture_owner(hass, monkeypatch)
    try:
        with pytest.raises(HomeAssistantError):
            await owner.motor_control.async_move(0, bad)
        assert not owner.motor_control.busy and not owner.client.motor_calls
    finally:
        await owner.async_shutdown()


async def test_sensor_rereads_do_not_make_motor_cover_state_events(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    monkeypatch.setattr(owner.configuration, "watch", lambda key: lambda: None)
    entity = MotorCover(owner, owner.config_entry, 0)
    events = await add_entity(hass, entity, "cover")
    try:
        for _ in range(20):
            owner.parameters.observe(
                owner.parameters.address(4, 0x11, index=0), b"\x00\x00\x00"
            )
            await flush(owner)
        assert not changes(events, entity)
        assert hass.states.get(entity.entity_id).state == "closed"
    finally:
        await hass.data["cover"].async_remove_entity(entity.entity_id)
        await owner.async_shutdown()


async def test_read_only_extra_motors_are_not_mapped_to_m2(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    for p in motor_control.POSITION_PARAMETERS:
        owner.parameters.record_info(
            owner.parameters.address(4, p), replace(INFO, array_size=3)
        )
        value = 500 if p == 0x11 else 1000 if p == 0x18 else 0
        owner.parameters.observe(
            owner.parameters.address(4, p, index=2), b"\x02" + value.to_bytes(2, "big")
        )
    try:
        entity = MotorCover(owner, owner.config_entry, 2)
        assert entity.current_cover_position == 50 and not entity.supported_features
        with pytest.raises(HomeAssistantError):
            await entity.async_open_cover()
        assert not owner.client.motor_calls
    finally:
        await owner.async_shutdown()


async def test_stale_feedback_queues_stop_before_a_blocked_read_finishes(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 10
    blocked = threading.Event()
    release = threading.Event()

    def read(parameter, index):
        if owner.motor_control.active and parameter == 0x11 and index == 0:
            blocked.set()
            assert release.wait(2)

    owner.client.before_read = read
    try:
        await owner.motor_control.async_move(0, 100)
        # Exercise stale feedback after dispatch, without racing the startup
        # command against an artificial 80 ms deadline on a busy test host.
        monkeypatch.setattr(motor_control, "FEEDBACK_MAX_AGE", 0.08)
        await until(blocked.is_set)
        await until(
            lambda: any(
                direction == "stop" for _, direction in owner.client.motor_calls
            )
        )
        assert owner.motor_control.busy
        release.set()
        await finished(owner)
        assert owner.client.motor_calls[-1] == (0, "stop")
    finally:
        release.set()
        await owner.async_shutdown()


async def test_cancelled_request_cannot_send_a_start_after_its_queued_stop(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    entered = threading.Event()
    release = threading.Event()

    def before(motor, direction):
        if direction != "stop":
            entered.set()
            assert release.wait(2)

    owner.client.before_send = before
    request = asyncio.create_task(owner.motor_control.async_move(0, 100))
    try:
        await until(entered.is_set)
        request.cancel()
        await asyncio.sleep(0.01)
        assert owner.motor_control.busy
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert not owner.client.motor_calls
        assert not owner.motor_control.busy
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        await owner.async_shutdown()


async def test_explicit_stop_inflight_prevents_a_new_movement_until_all_stops_finish(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 10
    entered = threading.Event()
    release = threading.Event()
    stops = []

    def before(motor, direction):
        if direction == "stop":
            stops.append(1)
            if len(stops) == 1:
                entered.set()
                assert release.wait(2)

    owner.client.before_send = before
    try:
        await owner.motor_control.async_move(0, 100)
        stop = asyncio.create_task(owner.motor_control.async_stop(0))
        await until(entered.is_set)
        next_move = asyncio.create_task(owner.motor_control.async_move(0, 0))
        await asyncio.sleep(0.03)
        assert not any(
            direction == "close" for _, direction in owner.client.motor_calls
        )
        assert owner.motor_control.busy
        release.set()
        await stop
        await next_move
        await finished(owner)
        first_close = next(
            i
            for i, (_, direction) in enumerate(owner.client.motor_calls)
            if direction == "close"
        )
        assert owner.client.motor_calls[first_close - 1] == (0, "stop")
    finally:
        release.set()
        await owner.async_shutdown()


async def test_time_limit_stops_a_slow_but_progressing_motor(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 1
    monkeypatch.setattr(motor_control, "MAX_TRAVEL_SECONDS", 0.1)
    try:
        try:
            await owner.motor_control.async_move(0, 100)
        except HomeAssistantError:
            pass  # The short test deadline can expire before the first ACK is published.
        await finished(owner)
        assert owner.client.motor_calls[0] == (0, "open")
        assert owner.client.motor_calls[-1] == (0, "stop")
        assert owner.motor_control.last_error == "NiceParameterError"
        assert owner.motor_control.position(0).percent < 100
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize("kind", ["peer", "reverse"])
async def test_unexpected_peer_motion_or_reversal_stops_individual_control(
    hass, monkeypatch, kind
):
    owner = await fixture_owner(hass, monkeypatch)
    first_fault_pulse_count = []
    observe = owner.parameters.observe

    def record_fault(address, raw, **kwargs):
        result = observe(address, raw, **kwargs)
        watched_motor = 0 if kind == "reverse" else 1
        if (
            owner.motor_control.active
            and address.parameter == 0x11
            and address.index == watched_motor
            and result.raw_value < (500 if kind == "reverse" else 1000)
            and not first_fault_pulse_count
        ):
            first_fault_pulse_count.append(len(owner.client.motor_calls))
        return result

    monkeypatch.setattr(owner.parameters, "observe", record_fault)
    if kind == "reverse":
        owner.client.positions[0] = 500
        owner.client.step = -10
    else:

        def before(motor, direction):
            if direction != "stop":
                owner.client.positions[1] = 900

        owner.client.before_send = before
    try:
        try:
            await owner.motor_control.async_move(0, 100)
        except HomeAssistantError:
            pass  # The feedback fault can arrive before the first ACK is published.
        await finished(owner)
        assert owner.client.motor_calls[0] == (0, "open")
        assert owner.client.motor_calls[-1] == (0, "stop")
        assert first_fault_pulse_count
        # Keepalives can precede the first fresh fault observation. Once it is
        # known, neither the feedback loop nor dispatch may restart movement.
        assert all(
            call == (0, "stop")
            for call in owner.client.motor_calls[first_fault_pulse_count[0]:]
        )
        assert owner.motor_control.last_reason in {"feedback_error", "movement_error"}
    finally:
        await owner.async_shutdown()


async def test_authentication_is_renewed_during_longer_moves_and_role_revocation_stops(
    hass, monkeypatch
):
    from custom_components.nice_bidiwifi.errors import NicePermissionError
    from custom_components.nice_bidiwifi.protocol.nhk.access import (
        PairedUser,
        PairingsSnapshot,
        UserRole,
    )

    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 10
    monkeypatch.setattr(motor_control, "AUTH_REFRESH_SECONDS", 0.01)
    # Isolate permission revocation from the independent progress/travel tests.
    monkeypatch.setattr(motor_control, "PROGRESS_TIMEOUT", 5)
    monkeypatch.setattr(motor_control, "MAX_TRAVEL_SECONDS", 10)
    monkeypatch.setattr(motor_control, "FEEDBACK_MAX_AGE", 5)
    revoke = threading.Event()
    denied_at = []
    require_admin = owner.access.require_admin
    def checked_admin():
        try:
            require_admin()
        except NicePermissionError:
            # Finish any frame already committing at the last successful
            # permission check, then fence all subsequently queued repeats.
            with owner.client._motor_send_lock:
                denied_at.append(len(owner.client.motor_calls))
            raise
    monkeypatch.setattr(owner.access, "require_admin", checked_admin)
    owner.client.read_pairings = lambda **kwargs: PairingsSnapshot((
        PairedUser("1", "user", "source", UserRole.USER if revoke.is_set() else UserRole.ADMIN),))
    try:
        await owner.motor_control.async_move(0, 100)
        revoke.set()
        await finished(owner)
        assert denied_at
        assert owner.client.motor_calls[0] == (0, "open")
        assert owner.client.motor_calls[denied_at[0]:] == [(0, "stop")]
        assert owner.motor_control.last_error in {"NicePermissionError", "NiceParameterError"}
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize("parameter", [0x21, 0x22, 0x23, 0x1B, 0x1C, 0x1D])
async def test_partial_profile_targets_can_be_independent_without_rewriting_them_for_a_move(
    hass, monkeypatch, parameter
):
    owner = await fixture_owner(hass, monkeypatch)
    definition = next(
        d for d in PARAMETERS_BY_KEY.values() if d.binding == (4, parameter)
    )
    targets = {0: 250, 1: 750}
    original_read = owner.client.read_dmp_indexed

    def read(group, p, index, **kwargs):
        if p == parameter:
            return bytes([index]) + targets[index].to_bytes(2, "big")
        return original_read(group, p, index, **kwargs)

    def write(prepared, *, before_dispatch):
        before_dispatch()
        owner.client.dmp_writes.append(prepared)
        targets[prepared.address.index] = prepared.value
        return CommandReceipt()

    owner.client.read_dmp_indexed = read
    owner.client.write_parameter = write
    owner.client.dmp_info[(4, parameter)] = INFO
    owner.parameters.record_info(owner.parameters.address(4, parameter), INFO)
    install_menu_fixture(owner, bytes([0x70, parameter]))
    await owner.controller_menu.async_refresh()
    await owner.configuration.async_refresh_parameter(definition.key)
    try:
        await owner.configuration.async_write(definition.key, 1000, index=0)
        assert targets == {0: 1000, 1: 750}
        await owner.configuration.async_write(definition.key, 0, index=1)
        assert targets == {0: 1000, 1: 0}
        assert all(
            write.address.parameter == parameter for write in owner.client.dmp_writes
        )
        assert not owner.client.motor_calls
    finally:
        await owner.async_shutdown()


async def test_watchdog_queues_stop_even_if_start_acknowledgement_is_still_inflight(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 10
    monkeypatch.setattr(motor_control, "PROGRESS_TIMEOUT", 0.05)
    entered = threading.Event()
    release = threading.Event()
    original = owner.client.send_motor_action

    def send(motor, direction, **kwargs):
        receipt = original(motor, direction, **kwargs)
        if direction != "stop":
            entered.set()
            assert release.wait(2)
        return receipt

    owner.client.send_motor_action = send

    def blocked_feedback(parameter, index):
        if parameter == 0x11 and index == 0 and entered.is_set():
            assert release.wait(2)

    owner.client.before_read = blocked_feedback
    request = asyncio.create_task(owner.motor_control.async_move(0, 100))
    try:
        await until(entered.is_set)
        await until(
            lambda: any(
                direction == "stop" for _, direction in owner.client.motor_calls
            )
        )
        assert not request.done() and owner.motor_control.busy
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        await finished(owner)
        # Repeats may now be transmitted while the first ACK is pending.
        assert 1 <= owner.client.motor_calls.count((0, "open")) <= motor_control.MAX_PENDING_PULSES
        assert owner.client.motor_calls[-1] == (0, "stop")
        assert owner.motor_control.last_reason == "watchdog"
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        await owner.async_shutdown()


async def test_stopping_other_motor_does_not_clear_an_unconfirmed_stop(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.fail_stop = True
    try:
        await owner.motor_control.async_move(0, 50)
        await finished(owner)
        assert owner.motor_control.unconfirmed_stops == {0}
        owner.client.fail_stop = False
        await owner.motor_control.async_stop(1)
        assert owner.motor_control.unconfirmed_stops == {0}
        with pytest.raises(HomeAssistantError, match="previous stop"):
            await owner.motor_control.async_move(0, 100)
        await owner.motor_control.async_stop(0)
        assert not owner.motor_control.unconfirmed_stops
    finally:
        await owner.async_shutdown()


async def test_motor_cover_exits_opening_state_when_intermediate_target_is_stopped(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    monkeypatch.setattr(owner.configuration, "watch", lambda key: lambda: None)
    entity = MotorCover(owner, owner.config_entry, 0)
    await add_entity(hass, entity, "cover")
    try:
        await entity.async_set_cover_position(position=50)
        await finished(owner)
        await owner.configuration.async_refresh_parameter("ctrl_position_current")
        await flush(owner)
        assert hass.states.get(entity.entity_id).state == "open"
        # A sampled controller can cross the target between replies. Display
        # the actual final reading rather than forcing the requested percent.
        assert entity.current_cover_position == round(owner.client.positions[0] / 10)
        assert entity.current_cover_position >= 50
        assert not entity.is_opening and not entity.is_closing
    finally:
        await hass.data["cover"].async_remove_entity(entity.entity_id)
        await owner.async_shutdown()


async def test_reported_ordinary_command_yields_motor_control_instead_of_fighting_it(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 10
    try:
        await owner.motor_control.async_move(0, 100)
        owner.motor_control.observe_event(
            NiceEvent(
                NiceEventKind.CHANGE,
                NiceEventCategory.STATE_CHANGE,
                datetime.now(UTC),
                t4_command="close",
            )
        )
        await finished(owner)
        assert owner.motor_control.last_reason == "reported_gate_command"
        assert owner.client.motor_calls[-1] == (0, "stop")
    finally:
        await owner.async_shutdown()


async def test_yielded_position_read_is_retried_without_restarting_motion(
    hass, monkeypatch
):
    from custom_components.nice_bidiwifi.errors import NiceReadPreemptedError

    owner = await fixture_owner(hass, monkeypatch)
    yielded = []

    def read(parameter, index):
        if owner.motor_control.active and parameter == 0x11 and not yielded:
            yielded.append(True)
            raise NiceReadPreemptedError("Heartbeat acquired the session first")

    owner.client.before_read = read
    try:
        await owner.motor_control.async_move(0, 50)
        await finished(owner)
        assert yielded and owner.motor_control.last_reason == "target_reached"
        assert owner.client.motor_calls == [(0, "open"), (0, "open"), (0, "stop")]
        assert owner.motor_control.last_error is None
    finally:
        await owner.async_shutdown()


async def test_target_feedback_arriving_before_dispatch_does_not_send_an_extra_pulse(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)

    def reached(motor, direction):
        if direction == "open":
            owner.client.positions[0] = 1000
            owner.parameters.observe(
                owner.parameters.address(4, 0x11, index=0), b"\x00\x03\xe8"
            )

    owner.client.before_send = reached
    try:
        await owner.motor_control.async_move(0, 100)
        await finished(owner)
        assert not owner.client.motor_calls
        assert owner.motor_control.last_reason == "target_reached"
        assert owner.motor_control.last_error is None
    finally:
        await owner.async_shutdown()


async def test_fresh_unreviewed_motor_count_cannot_inherit_a_cached_two_motor_policy(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.dmp_info = {
        (4, p): replace(INFO, array_size=3) for p in motor_control.POSITION_PARAMETERS
    }
    try:
        with pytest.raises(HomeAssistantError, match="unreviewed motor count"):
            await owner.motor_control.async_move(0, 100)
        assert not owner.client.motor_calls
    finally:
        await owner.async_shutdown()


async def test_measured_overshoot_is_reported_as_stopped_position_not_requested_target(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.step = 750
    monkeypatch.setattr(motor_control, "HEARTBEAT_SECONDS", 0.5)
    monkeypatch.setattr(owner.configuration, "watch", lambda key: lambda: None)
    entity = MotorCover(owner, owner.config_entry, 0)
    await add_entity(hass, entity, "cover")
    try:
        await entity.async_set_cover_position(position=50)
        await finished(owner)
        await owner.configuration.async_refresh_parameter("ctrl_position_current")
        await flush(owner)
        assert entity.current_cover_position == 75
        assert hass.states.get(entity.entity_id).state == "open"
        assert not entity.is_opening and not entity.is_closing
        assert owner.client.motor_calls == [(0, "open"), (0, "stop")]
    finally:
        await hass.data["cover"].async_remove_entity(entity.entity_id)
        await owner.async_shutdown()


async def test_pre_movement_telemetry_cannot_overwrite_feedback_after_motor_stop(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    original = owner.client.read_dmp_indexed
    entered, release = threading.Event(), threading.Event()

    def delayed(group, parameter, index, **kwargs):
        raw = original(group, parameter, index, **kwargs)
        if parameter == 0x11 and index == 0 and kwargs.get("background"):
            entered.set()
            assert release.wait(3)
        return raw

    owner.client.read_dmp_indexed = delayed
    old_poll = asyncio.create_task(
        owner.configuration.async_refresh_parameter("ctrl_position_current")
    )
    try:
        await until(entered.is_set)
        await owner.motor_control.async_move(0, 50)
        await finished(owner)
        actual = owner.motor_control.position(0).raw
        assert actual >= 500
        release.set()
        await old_poll
        assert owner.motor_control.position(0).raw == actual
    finally:
        release.set()
        await asyncio.gather(old_poll, return_exceptions=True)
        await owner.async_shutdown()


@pytest.mark.parametrize("target", [100, 0])
async def test_reversal_snapshot_blocks_keepalive_while_peer_read_is_pending(hass, monkeypatch, target):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.positions[0] = 500
    owner.client.step = -10
    selected_observed = threading.Event()
    peer_blocked = threading.Event()
    release_peer = threading.Event()
    allow_keepalive = threading.Event()
    pulse_count_at_reversal = []
    observe = owner.parameters.observe

    def record_selected(address, raw, **kwargs):
        result = observe(address, raw, **kwargs)
        if (
            owner.motor_control.active
            and address.parameter == 0x11
            and address.index == 0
            and (result.raw_value < 500 if target == 100 else result.raw_value > 500)
            and not selected_observed.is_set()
        ):
            pulse_count_at_reversal.append(len(owner.client.motor_calls))
            selected_observed.set()
        return result

    def block_peer(parameter, index):
        if parameter == 0x11 and index == 0 and owner.motor_control.active:
            assert peer_blocked.wait(1)
        if parameter == 0x11 and index == 1 and owner.motor_control.active:
            peer_blocked.set()
            assert release_peer.wait(2)

    def hold_keepalive(motor, direction):
        if direction != "stop" and owner.motor_control.active:
            assert allow_keepalive.wait(2)

    monkeypatch.setattr(owner.parameters, "observe", record_selected)
    owner.client.before_read = block_peer
    owner.client.before_send = hold_keepalive
    try:
        try:
            await owner.motor_control.async_move(0, target)
        except HomeAssistantError:
            pass  # Dispatch can reject the reversal before the first ACK wakes the caller.
        await until(peer_blocked.is_set)
        allow_keepalive.set()
        await until(lambda: (0, "stop") in owner.client.motor_calls)
        assert owner.motor_control.busy  # The feedback batch is still blocked.
        assert pulse_count_at_reversal
        assert all(
            call == (0, "stop")
            for call in owner.client.motor_calls[pulse_count_at_reversal[0]:]
        )
        release_peer.set()
        await finished(owner)
        assert owner.motor_control.last_reason in {"movement_error", "feedback_error"}
        assert "reversed" in owner.motor_control.last_error_detail.lower()
        assert owner.motor_control.last_error == "NiceParameterError"
    finally:
        allow_keepalive.set()
        release_peer.set()
        await owner.async_shutdown()


async def test_selected_feedback_becoming_unavailable_at_dispatch_prevents_start(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    original_send = owner.client.send_motor_action
    original_context = owner.motor_control._context
    original_position = owner.motor_control.position
    dispatch_state = threading.local()

    def context(operation):
        original_context(operation)
        if getattr(dispatch_state, "dispatching", False):
            dispatch_state.unavailable = True

    def position(motor):
        # Inject precisely the selected lookup after the final context check.
        # Concurrent feedback reads cannot consume or repair this test sample.
        if motor == 0 and getattr(dispatch_state, "unavailable", False):
            dispatch_state.unavailable = False
            return None
        return original_position(motor)

    def send(motor, direction, *, before_dispatch=None, on_dispatch=None, on_sent=None):
        def dispatched():
            dispatch_state.dispatching = direction != "stop"
            try:
                if on_dispatch is not None:
                    on_dispatch()
            finally:
                dispatch_state.dispatching = False
                dispatch_state.unavailable = False

        return original_send(motor, direction, before_dispatch=before_dispatch, on_dispatch=dispatched, on_sent=on_sent)

    monkeypatch.setattr(owner.motor_control, "_context", context)
    monkeypatch.setattr(owner.motor_control, "position", position)
    monkeypatch.setattr(owner.client, "send_motor_action", send)
    try:
        with pytest.raises(HomeAssistantError) as error:
            await owner.motor_control.async_move(0, 100)
        assert not owner.client.motor_calls
        assert "unavailable before dispatch" in str(error.value)
        assert owner.motor_control.last_reason == "movement_error"
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize("closed", [0, 100])
async def test_mc824h_closing_limit_fallback_supports_motion(hass, monkeypatch, closed):
    owner = await fixture_owner(hass, monkeypatch)
    owner.client.closed = {0: closed, 1: closed}
    owner.client.positions[0] = closed
    # Fresh MC824H discovery: 04/19 does not exist, 04/13 is indexed.
    owner.parameters.record_info(owner.parameters.address(4, 0x19), None)
    original_read = owner.client.read_dmp_indexed
    owner.client.read_dmp_indexed = lambda g, p, i, **kw: original_read(
        g, 0x19 if p == 0x13 else p, i, **kw)
    owner.client.dmp_info.pop((4, 0x19))
    owner.client.dmp_info[(4, 0x13)] = INFO
    for p in (0x11, 0x18, 0x13):
        owner.parameters.record_info(owner.parameters.address(4, p), INFO)
        for i in range(2):
            owner.parameters.observe(owner.parameters.address(4, p, index=i),
                owner.client.read_dmp_indexed(4, p, i))
    runtime = owner.motor_control
    assert runtime.position_parameters() == (0x11, 0x18, 0x13)
    assert runtime.profile_supported()
    entities = []
    remove = setup_motor_covers(owner, owner.config_entry, entities.extend)
    assert len(entities) == 2
    remove()
    assert runtime.position(0).closed == closed
    assert runtime.position(1).percent == 100
    await runtime.async_move(0, 100)
    await finished(owner)
    assert runtime.position(0).percent == 100
    assert owner.client.motor_calls[-1] == (0, "stop")
    assert owner.client.positions[1] == 1000
    assert not owner.client.dmp_writes
    await owner.async_shutdown()


async def test_explicit_closing_target_is_preferred_over_closing_limit(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    owner.parameters.record_info(owner.parameters.address(4, 0x13), INFO)
    assert owner.motor_control.position_parameters() == (0x11, 0x18, 0x19)
    await owner.async_shutdown()


async def test_closing_fallback_rejects_mismatched_motor_count(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    owner.parameters.record_info(owner.parameters.address(4, 0x19), None)
    owner.parameters.record_info(owner.parameters.address(4, 0x13), replace(INFO, array_size=1))
    assert not owner.motor_control.profile_supported()
    assert owner.motor_control.position(0) is None
    await owner.async_shutdown()
