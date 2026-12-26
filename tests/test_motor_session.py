"""Motor runtime + real router/signing/dispatcher under delayed NHK responses."""

from __future__ import annotations

import asyncio
import base64
import heapq
import threading
import time
import xml.etree.ElementTree as ET

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.nice_bidiwifi import motor_control
from custom_components.nice_bidiwifi.connection import (
    NiceConnectionHealth,
    NiceConnectionRoute,
)
from custom_components.nice_bidiwifi.connection_router import NiceConnectionRouter
from custom_components.nice_bidiwifi.errors import (
    NiceParameterError,
    NiceReadPreemptedError,
)
from custom_components.nice_bidiwifi.protocol.nhk.codec import frame_xml, xml_payload
from custom_components.nice_bidiwifi.protocol.t4.codec import xor_sha256
from custom_components.nice_bidiwifi.transport.lan import SocketFrameTransport
from tests.test_client import _dmp_response
from tests.test_motor_covers import finished, fixture_owner


class DelayedMotorTransport:
    """Full framed NHK fake. Replies can arrive out of order on one reader.

    It accepts actual signed/encrypted requests, never opens a socket, and
    snapshots each indexed value independently. One queued frame may be held
    without holding up any later send or response.
    """

    def __init__(self, positions):
        self.positions = positions
        self.step = 1
        self.ack_delay = 0.0
        self.read_delay = {0: 0.0, 1: 0.0}
        self.role_delay = 0.0
        self.role = "admin"
        self.drop_acks = False
        self.drop_reads = False
        self.wrong_index = False
        self.ack_error = None
        self.wrong_ack_id = False
        self.action_count = 0
        self.connected = True
        self.condition = threading.Condition()
        self.responses = []
        self.trace = []
        self.replies = []
        self._counter = 0
        self.readers = set()

    def send_frame(self, frame):
        request = ET.fromstring(xml_payload(frame))
        request_id = int(request.attrib["id"])
        kind = request.attrib["type"]
        payload = ""
        delay = 0
        detail = None
        if kind == "PAIRINGS":
            detail = ("role", self.role)
            payload = f'<Users><User id="1" username="user" controllerID="source" perm="{self.role}"/></Users>'
            delay = self.role_delay
        elif kind == "T4_REQUEST":
            encoded = request.find(".//T4")
            plain = xor_sha256(
                base64.b64decode(encoded.text), base64.b64decode(encoded.attrib["key"])
            )
            if request.find(".//Protocol").text == "DEP":
                assert (
                    request.find(".//Protocol").get("tout") is None
                )  # app's default DEP timeout
                motor, action = divmod(plain[11], 16)
                direction = {0: "stop", 1: "open", 2: "close"}[action]
                detail = (direction, motor)
                if action:
                    self.positions[motor] += self.step if action == 1 else -self.step
                    self.action_count += 1
                    delay = (
                        self.ack_delay(self.action_count)
                        if callable(self.ack_delay)
                        else self.ack_delay
                    )
                    if self.ack_error:
                        payload = f"<Error>{self.ack_error}</Error>"
                if action and self.drop_acks:
                    delay = None
            else:
                assert plain[9:11] == bytes([4, 0x11])
                index = int.from_bytes(plain[14 : 14 + plain[13]], "big")
                detail = ("get", index)
                value = bytes(
                    [1 - index if self.wrong_index and self.action_count else index]
                ) + self.positions[index].to_bytes(2, "big")
                raw = _dmp_response(4, 0x11, value)
                key = b"reply-key"
                payload = (
                    '<Interface><T4 key="'
                    + base64.b64encode(key).decode()
                    + '">'
                    + base64.b64encode(xor_sha256(raw, key)).decode()
                    + "</T4></Interface>"
                )
                delay = (
                    None
                    if self.drop_reads and self.action_count
                    else self.read_delay[index]
                )
        else:
            raise AssertionError(f"Unexpected network operation {kind}")
        response_id = (
            request_id + 1000
            if self.wrong_ack_id and detail[0] in {"open", "close"}
            else request_id
        )
        response = frame_xml(
            f'<Response type="{kind}" id="{response_id}">{payload}</Response>'
        )
        with self.condition:
            self.trace.append((time.monotonic(), request_id, detail))
            if delay is not None:
                self._counter += 1
                heapq.heappush(
                    self.responses,
                    (
                        time.monotonic() + delay,
                        self._counter,
                        response,
                        request_id,
                        detail,
                    ),
                )
            self.condition.notify_all()

    def read_frame(self, timeout):
        with self.condition:
            self.readers.add(threading.get_ident())
            deadline = time.monotonic() + timeout
            while self.connected:
                now = time.monotonic()
                if self.responses and self.responses[0][0] <= now:
                    _, _, frame, request_id, detail = heapq.heappop(self.responses)
                    self.replies.append((now, request_id, detail))
                    return frame
                if now >= deadline:
                    return b""
                wake = (
                    min(deadline, self.responses[0][0]) if self.responses else deadline
                )
                self.condition.wait(max(0, wake - now))
            return b""

    def shutdown(self):
        self.close()

    def close(self):
        with self.condition:
            self.connected = False
            self.condition.notify_all()

    def actions(self, direction):
        return [(t, i, d) for t, i, d in self.trace if d[0] == direction]


class MotorSocket:
    """Emulate a socket under the production TLS I/O serialization layer."""

    def __init__(self, server):
        self.server = server
        self.timeout = 10.0

    def gettimeout(self):
        return self.timeout

    def settimeout(self, value):
        self.timeout = value

    def sendall(self, frame):
        self.server.send_frame(frame)

    def recv(self, size):
        frame = self.server.read_frame(self.timeout)
        if not frame and self.server.connected:
            raise TimeoutError
        return frame

    def shutdown(self, direction):
        self.server.shutdown()

    def close(self):
        self.server.close()


async def real_owner(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    fake = owner.client
    transport = DelayedMotorTransport(fake.positions)
    health = NiceConnectionHealth.from_policy(owner.entry_config.connection)
    router = NiceConnectionRouter(
        owner.entry_config, health, parameters=owner.parameters
    )
    client = router._local
    client._set_transport(SocketFrameTransport(MotorSocket(transport)))
    client.add_event_callback(lambda _frame: None)
    client._session_key = b"\x11" * 32
    client._session_id = 1
    # Same prepared scope as the scripted preflight. There is no reconnect.
    client.session_state.generation = fake.reconnect_count
    client.session_state.state = "authenticated"
    client.session_state.connected_once = True
    router._mark_success(NiceConnectionRoute.LOCAL)
    # Preflight remains the existing tested metadata/menu fixture. Once the
    # lease opens, pulses, both GETs, roles and Stop all use real NHK exchanges.
    for name in (
        "read_dmp_indexed",
        "read_dmp_info",
        "read_pairings",
        "read_controller_menu",
    ):
        monkeypatch.setattr(client, name, getattr(fake, name))
    owner.client = router
    for name, value in {
        "HEARTBEAT_SECONDS": 0.4,
        "FEEDBACK_INTERVAL": 0.25,
        "FEEDBACK_MAX_AGE": 2.0,
        "PROGRESS_TIMEOUT": 3.0,
        "MAX_TRAVEL_SECONDS": 60.0,
    }.items():
        monkeypatch.setattr(motor_control, name, value)
    return owner, router, client, transport


async def wait_for(predicate, seconds=4):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.005)


async def clean(owner, router):
    await owner.async_shutdown()
    router.shutdown()
    assert router.wait_closed(3)


@pytest.mark.parametrize("motor", [0, 1])
@pytest.mark.parametrize("read_delay,ack_delay", [(0.65, 0), (0, 0.65), (1.05, 1.05)])
async def test_slow_gets_and_acks_do_not_delay_400ms_pulses(
    hass, monkeypatch, read_delay, ack_delay, motor
):
    owner, router, client, transport = await real_owner(hass, monkeypatch)
    transport.positions[motor] = 0
    transport.read_delay = {0: read_delay, 1: read_delay}
    transport.ack_delay = ack_delay
    generation = client.session_state.generation
    try:
        await owner.motor_control.async_move(motor, 100)
        await wait_for(lambda: len(transport.actions("open")) >= 4)
        await owner.motor_control.async_stop(motor)
        pulses = [t for t, _, _ in transport.actions("open")]
        gaps = [b - a for a, b in zip(pulses, pulses[1:], strict=False)]
        assert len(gaps) >= 3
        assert all(d[1] == motor for _, _, d in transport.actions("open"))
        assert transport.positions[1 - motor] == (1000 if motor == 0 else 0)
        assert all(0.3 < gap < 0.6 for gap in gaps), gaps
        stop = transport.actions("stop")[0][0]
        assert all(t < stop for t in pulses)
        assert owner.motor_control.last_stop == "accepted"
        assert client.session_state.generation == generation
        assert client.reconnect_count == 0
        assert len(transport.readers) == 1
        assert owner.motor_control.last_timing["maximum_pending"] <= 7
        assert not router._motor_session
        ids = [request_id for _, request_id, _ in transport.trace]
        assert ids == sorted(set(ids))
    finally:
        await clean(owner, router)


@pytest.mark.parametrize("bad_id", [False, True])
async def test_lost_acks_are_bounded_and_stop_is_sent_before_waits_expire(
    hass, monkeypatch, bad_id
):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    transport.drop_acks = not bad_id
    transport.wrong_ack_id = bad_id
    try:
        with pytest.raises(HomeAssistantError, match="unacknowledged"):
            await owner.motor_control.async_move(0, 100)
        assert len(transport.actions("open")) == motor_control.MAX_PENDING_PULSES
        first = transport.actions("open")[0][0]
        stopped = transport.actions("stop")[0][0]
        # Allow host scheduling jitter; the unchanged feedback/progress guards
        # still apply, and capacity must stop us before a fifth command.
        assert stopped - first < 2.3
        assert owner.motor_control.last_stop == "accepted"
        assert "unacknowledged" in owner.motor_control.last_error_detail
        assert not router._motor_session
    finally:
        await clean(owner, router)


async def test_selected_target_stops_while_peer_reply_is_pending(hass, monkeypatch):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    transport.step = 1000
    transport.read_delay = {0: 0.02, 1: 1.05}
    try:
        await owner.motor_control.async_move(0, 100)
        await wait_for(lambda: bool(transport.actions("stop")))
        stop = transport.actions("stop")[0][0]
        assert any(d == ("get", 1) and t < stop for t, _, d in transport.trace)
        first_pulse = transport.actions("open")[0][0]
        prepared_ids = {
            i for t, i, d in transport.replies if d[0] == "get" and t < first_pulse
        }
        assert not any(
            d == ("get", 1) and i not in prepared_ids and t < stop
            for t, i, d in transport.replies
        )
        await finished(owner)
        assert owner.motor_control.last_reason == "target_reached"
        assert len(transport.actions("open")) == 1
        assert owner.motor_control.last_stop == "accepted"
    finally:
        await clean(owner, router)


async def test_feedback_loss_stops_without_extending_feedback_deadline(
    hass, monkeypatch
):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    transport.drop_reads = True
    try:
        await owner.motor_control.async_move(0, 100)
        await wait_for(lambda: bool(transport.actions("stop")))
        assert transport.actions("stop")[0][0] - transport.actions("open")[0][0] < 2.3
        await finished(owner)
        assert owner.motor_control.last_reason in {"watchdog", "feedback_error"}
        assert owner.motor_control.last_stop == "accepted"
    finally:
        await clean(owner, router)


async def test_bad_motor_index_in_correct_nhk_response_cannot_update_position(
    hass, monkeypatch
):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    transport.wrong_index = True
    try:
        try:
            await owner.motor_control.async_move(0, 100)
        except HomeAssistantError:
            pass
        await finished(owner)
        assert owner.motor_control.last_error == "NiceProtocolError"
        assert owner.motor_control.last_stop == "accepted"
        assert (
            owner.parameters.observation_for(
                owner.parameters.address(4, 0x11, index=1)
            ).raw_value
            == 1000
        )
        assert all(d[1] == 0 for _, _, d in transport.actions("open"))
    finally:
        await clean(owner, router)


async def test_role_refresh_and_background_reads_cannot_block_pulses(hass, monkeypatch):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    monkeypatch.setattr(motor_control, "AUTH_REFRESH_SECONDS", 0.3)
    transport.role_delay = 0.65
    try:
        await owner.motor_control.async_move(0, 100)
        await wait_for(lambda: any(d[0] == "role" for _, _, d in transport.trace))
        with pytest.raises(NiceReadPreemptedError):
            await hass.async_add_executor_job(router.read_status)
        with pytest.raises(NiceParameterError):
            await hass.async_add_executor_job(router.send_action, "open")
        await wait_for(lambda: len(transport.actions("open")) >= 4)
        pulses = [t for t, _, _ in transport.actions("open")]
        assert max(b - a for a, b in zip(pulses, pulses[1:], strict=False)) < 0.6
        transport.role = "user"
        await finished(owner)
        assert owner.motor_control.last_reason == "authority_error"
        assert owner.motor_control.last_stop == "accepted"
    finally:
        await clean(owner, router)


async def test_session_change_fences_pulses_without_reconnect_or_route_fallback(
    hass, monkeypatch
):
    owner, router, client, transport = await real_owner(hass, monkeypatch)
    try:
        await owner.motor_control.async_move(0, 100)
        client.session_state.invalidate()
        pulse_count = len(transport.actions("open"))
        await finished(owner)
        assert len(transport.actions("open")) == pulse_count
        assert client.reconnect_count == 0
        assert router.active_route is NiceConnectionRoute.LOCAL
        assert owner.motor_control.unconfirmed_stops == {0}
        assert not router._motor_session
    finally:
        await clean(owner, router)


async def test_stop_dispatches_before_pending_read_and_ack_replies(hass, monkeypatch):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    transport.ack_delay = 1.05
    transport.read_delay = {0: 1.05, 1: 1.05}
    request = asyncio.create_task(owner.motor_control.async_move(0, 100))
    try:
        await wait_for(lambda: len(transport.actions("open")) == 2)
        asked = time.monotonic()
        stop = asyncio.create_task(owner.motor_control.async_stop(0))
        await wait_for(lambda: bool(transport.actions("stop")))
        stopped = transport.actions("stop")[0][0]
        assert stopped - asked < 0.25
        first_pulse = transport.actions("open")[0][0]
        prepared_ids = {
            i for t, i, d in transport.replies if d[0] == "get" and t < first_pulse
        }
        assert not any(
            d[0] in {"open", "get"} and i not in prepared_ids and t < stopped
            for t, i, d in transport.replies
        )
        await stop
        await asyncio.gather(request, return_exceptions=True)
        assert all(t < stopped for t, _, _ in transport.actions("open"))
        assert owner.motor_control.last_stop == "accepted"
        assert not router._local._dispatcher._pending
    finally:
        await clean(owner, router)
        await asyncio.gather(request, return_exceptions=True)


async def test_out_of_order_acknowledgements_are_correlated_without_waiting_for_first(
    hass, monkeypatch
):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    transport.ack_delay = lambda count: 1.05 if count == 1 else 0.01
    try:
        await owner.motor_control.async_move(0, 100)
        sent = transport.actions("open")
        acked = [(t, i, d) for t, i, d in transport.replies if d[0] == "open"]
        assert len(sent) >= 2
        assert acked[0][1] == sent[1][1]
        assert all(i != sent[0][1] for _, i, _ in acked)
        await owner.motor_control.async_stop(0)
        assert owner.motor_control.last_stop == "accepted"
        assert not router._local._dispatcher._pending
        assert owner.command_executor.state.last_command == "motor_m1_stop"
        assert owner.command_executor.last_result.command.key == "motor_m1_stop"
    finally:
        await clean(owner, router)


async def test_explicit_rejection_stops_instead_of_replaying_or_closing_before_stop(
    hass, monkeypatch
):
    owner, router, client, transport = await real_owner(hass, monkeypatch)
    transport.ack_delay = 0.65
    transport.ack_error = "5"
    generation = client.session_state.generation
    try:
        with pytest.raises(HomeAssistantError):
            await owner.motor_control.async_move(0, 100)
        first_rejection = next(t for t, _, d in transport.replies if d[0] == "open")
        assert all(t < first_rejection for t, _, _ in transport.actions("open"))
        assert len(transport.actions("open")) == 2
        assert owner.motor_control.last_stop == "accepted"
        assert client.session_state.generation == generation
        assert client.reconnect_count == 0
    finally:
        await clean(owner, router)


async def test_cancellation_drains_late_acknowledgements_before_another_move(
    hass, monkeypatch
):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    transport.ack_delay = 1.05
    request = asyncio.create_task(owner.motor_control.async_move(0, 100))
    try:
        await wait_for(lambda: len(transport.actions("open")) == 1)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        stopped = transport.actions("stop")[0][0]
        assert all(t < stopped for t, _, _ in transport.actions("open"))
        assert not owner.motor_control.busy
        assert not router._motor_session
        assert not router._local._dispatcher._pending
        transport.ack_delay = 0
        await owner.motor_control.async_move(0, 100)
        await owner.motor_control.async_stop(0)
        assert owner.motor_control.last_stop == "accepted"
    finally:
        await clean(owner, router)
        await asyncio.gather(request, return_exceptions=True)


async def test_shutdown_sends_stop_and_drains_channel_before_closing_transport(
    hass, monkeypatch
):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    transport.ack_delay = 1.05
    request = asyncio.create_task(owner.motor_control.async_move(0, 100))
    try:
        await wait_for(lambda: len(transport.actions("open")) == 1)
        await owner.async_shutdown()
        await asyncio.gather(request, return_exceptions=True)
        assert transport.actions("stop")
        assert all(
            t < transport.actions("stop")[0][0] for t, _, _ in transport.actions("open")
        )
        assert owner.motor_control.last_stop == "accepted"
        assert not transport.connected
        assert not router._motor_session
        assert not owner.motor_control.busy
    finally:
        await clean(owner, router)
        await asyncio.gather(request, return_exceptions=True)


async def test_stop_has_reserved_response_capacity_when_inspections_fill_slots(
    hass, monkeypatch
):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    transport.role_delay = 1.05
    session = router.open_motor_session(
        router.access_session_scope, before_dispatch=lambda: None
    )
    reads = [hass.async_add_executor_job(session.read_pairings) for _ in range(8)]
    try:
        await wait_for(
            lambda: len([d for _, _, d in transport.trace if d[0] == "role"]) == 8
        )
        with pytest.raises(NiceParameterError, match="capacity"):
            await hass.async_add_executor_job(session.read_pairings)
        assert not any(d[0] == "role" for _, _, d in transport.replies)
        await hass.async_add_executor_job(router.send_motor_action, 0, "stop")
        stopped = transport.actions("stop")[0][0]
        assert not any(d[0] == "role" and t < stopped for t, _, d in transport.replies)
        await asyncio.gather(*reads)
        assert session.report()["maximum_pending"] == 9
    finally:
        await asyncio.gather(*reads, return_exceptions=True)
        router.end_motor_session(session)
        await clean(owner, router)


async def test_queued_stop_precedes_and_fences_a_queued_repeat(hass, monkeypatch):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    session = router.open_motor_session(
        router.access_session_scope, before_dispatch=lambda: None
    )
    cancelled = threading.Event()
    session._dispatch.acquire()

    def guard():
        if cancelled.is_set():
            raise NiceParameterError("Movement was cancelled before transmission")

    pulse = hass.async_add_executor_job(
        lambda: session.send_motor_action(0, "open", before_dispatch=guard)
    )
    stop = hass.async_add_executor_job(lambda: session.send_motor_action(0, "stop"))
    released = False
    try:
        await wait_for(lambda: session._dispatch.diagnostics()["pending"] == 2)
        cancelled.set()
        session._dispatch.release()
        released = True
        await stop
        with pytest.raises(NiceParameterError, match="cancelled"):
            await pulse
        assert not transport.actions("open")
        assert transport.actions("stop")
    finally:
        if not released:
            session._dispatch.release()
        await asyncio.gather(pulse, stop, return_exceptions=True)
        router.end_motor_session(session)
        await clean(owner, router)


async def test_slow_menu_and_real_delayed_feedback_still_dispatch_first_pulse(
    hass, monkeypatch
):
    owner, router, _, transport = await real_owner(hass, monkeypatch)
    transport.positions[1] = 0
    transport.read_delay = {0: 0.73, 1: 0.73}
    refresh = owner.controller_menu.async_refresh

    async def slow_menu(**kwargs):
        await asyncio.sleep(2.2)  # Longer than the unchanged two-second feedback limit.
        return await refresh(**kwargs)

    monkeypatch.setattr(owner.controller_menu, "async_refresh", slow_menu)
    try:
        await owner.motor_control.async_move(1, 5)
        pulses = transport.actions("open")
        assert pulses and pulses[0][2] == ("open", 1)
        latest_selected = max(
            t for t, _, d in transport.replies if d == ("get", 1) and t < pulses[0][0]
        )
        assert pulses[0][0] - latest_selected < motor_control.FEEDBACK_MAX_AGE
        assert transport.positions[0] == 0
        await owner.motor_control.async_stop(1)
        assert owner.motor_control.last_stop == "accepted"
    finally:
        await clean(owner, router)
