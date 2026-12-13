"""Only confirmed dynamic capabilities produce optional entities."""

from dataclasses import replace

import pytest

from custom_components.nice_bidiwifi.cover import NiceBidiCover
from custom_components.nice_bidiwifi.entities.configuration import (
    configuration_controls,
    setup_configuration_sensors,
)
from custom_components.nice_bidiwifi.entities.motor_cover import setup_motor_covers
from custom_components.nice_bidiwifi.parameters import SupportState
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo
from tests.conftest import make_device_info
from tests.native_menu_fixtures import install_menu_fixture
from tests.test_controller_menu import instance
from tests.test_motor_covers import INFO, finished, fixture_owner


@pytest.mark.parametrize(
    "case",
    [
        "single",
        "scalar",
        "missing",
        "three_motors",
        "mismatched_counts",
        "oversized_numeric",
        "choice",
        "invalid_index_layout",
        "different_units",
        "readonly",
        "rejected_get",
    ],
)
async def test_irrelevant_individual_cover_entities_are_not_created(
    hass, monkeypatch, case
):
    owner = await fixture_owner(hass, monkeypatch)
    if case in ["single", "scalar", "three_motors"]:
        count = 1 if case == "single" else 3
        for parameter in (0x11, 0x18, 0x19):
            info = (
                replace(INFO, array_size=count)
                if case != "scalar"
                else replace(INFO, flags=1, array_size=None)
            )
            owner.parameters.record_info(owner.parameters.address(4, parameter), info)
    elif case == "missing":
        owner.parameters.record_info(owner.parameters.address(4, 0x19), None)
    elif case == "mismatched_counts":
        owner.parameters.record_info(
            owner.parameters.address(4, 0x19), replace(INFO, array_size=1)
        )
    elif case == "oversized_numeric":
        owner.parameters.record_info(
            owner.parameters.address(4, 0x18), replace(INFO, size=9)
        )
    elif case == "choice":
        for parameter in (0x11, 0x18, 0x19):
            owner.parameters.record_info(
                owner.parameters.address(4, parameter),
                DmpInfo(1, 0, 1, 0x81, minimum=0, maximum=1, step=1, array_size=2),
            )
    elif case == "invalid_index_layout":
        owner.parameters.record_info(
            owner.parameters.address(4, 0x11), replace(INFO, flags=0x80)
        )
    elif case == "different_units":
        owner.parameters.record_info(
            owner.parameters.address(4, 0x19),
            DmpInfo(2, 0, 0x17, 0x81, minimum=0, maximum=1000, step=1, array_size=2),
        )
    elif case == "readonly":
        install_menu_fixture(owner, bytes.fromhex("40 11 40 18 40 19"))
        await owner.controller_menu.async_refresh()
    else:
        owner.parameters.record_support(
            owner.parameters.address(4, 0x11, index=1), "get", SupportState.UNSUPPORTED
        )
    entities = []
    remove = setup_motor_covers(owner, owner.config_entry, entities.extend)
    try:
        assert entities == []
        assert not owner.client.motor_calls
        assert NiceBidiCover(owner, owner.config_entry).unique_id.endswith("_cover")
    finally:
        remove()
        await owner.async_shutdown()


async def test_other_gate_model_uses_the_same_confirmed_app_capabilities(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.device_info = make_device_info(
        device_product="OTHER_GATE", device_description="Two-motor controller"
    )
    await owner.controller_menu.async_refresh()
    entities = []
    remove = setup_motor_covers(owner, owner.config_entry, entities.extend)
    try:
        assert owner.motor_control.profile_supported()
        assert len(entities) == 2
        await owner.motor_control.async_move(0, 50)
        await finished(owner)
        assert owner.client.motor_calls[-1] == (0, "stop")
    finally:
        remove()
        await owner.async_shutdown()


async def test_unknown_capabilities_are_deferred_and_added_once_when_confirmed(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    owner.parameters.record_info(owner.parameters.address(4, 0x19), None)
    entities = []
    remove = setup_motor_covers(owner, owner.config_entry, entities.extend)
    try:
        assert not entities
        owner.parameters.record_info(owner.parameters.address(4, 0x19), INFO)
        owner.async_update_listeners()
        assert len(entities) == 2
        before = [e.unique_id for e in entities]
        owner.last_update_success = False
        owner.parameters.observe(owner.parameters.address(4, 0x11, index=1), None)
        owner.async_update_listeners()
        assert [e.unique_id for e in entities] == before
        assert entities[1].supported_features.name == "STOP"
        assert not owner.client.motor_calls
    finally:
        remove()
        await owner.async_shutdown()


async def test_single_motor_can_keep_its_primary_cover_without_a_duplicate_motor_cover(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    for parameter in (0x11, 0x18, 0x19):
        owner.parameters.record_info(
            owner.parameters.address(4, parameter), replace(INFO, array_size=1)
        )
    entities = []
    remove = setup_motor_covers(owner, owner.config_entry, entities.extend)
    try:
        assert (
            owner.motor_control.motor_count == 1
            and owner.motor_control.profile_supported()
        )
        assert not entities
        assert NiceBidiCover(owner, owner.config_entry).available
    finally:
        remove()
        await owner.async_shutdown()


async def test_parameter_sensor_catalog_does_not_create_unknown_or_unreadable_placeholders(
    hass,
):
    owner = await instance(hass)
    created = []
    remove = setup_configuration_sensors(owner, owner.config_entry, created.extend)
    try:
        assert not created
        parameter = 0x5A
        address = owner.parameters.address(4, parameter)
        info = DmpInfo(1, 0, 0x11, 1, minimum=0, maximum=100, step=1)
        owner.parameters.record_info(address, info)
        owner.async_update_listeners()
        assert len(created) == 1 and created[0].definition.binding == (4, parameter)
        owner.async_update_listeners()
        assert len(created) == 1
        secret = DmpInfo(1, 0x0F, 0x08, 1, minimum=0, maximum=255, step=1)
        owner.parameters.record_info(owner.parameters.address(4, 0x5C), secret)
        owner.async_update_listeners()
        assert len(created) == 1
    finally:
        remove()
        await owner.async_shutdown()


@pytest.mark.parametrize("count", [1, 2, 3, 5])
async def test_readable_indexed_sensors_follow_n_elements_without_an_unusable_scalar_parent(
    hass, monkeypatch, count
):
    owner = await fixture_owner(hass, monkeypatch)
    for parameter in (0x11, 0x18, 0x19):
        owner.parameters.record_info(
            owner.parameters.address(4, parameter), replace(INFO, array_size=count)
        )
    created = []
    remove = setup_configuration_sensors(owner, owner.config_entry, created.extend)
    try:
        assert len(created) == 3 * count
        assert all(entity.index is not None for entity in created)
        current = [e for e in created if e.definition.key == "ctrl_position_current"]
        assert [e.index for e in current] == list(range(count))
        owner.async_update_listeners()
        assert len(created) == 3 * count
        assert not owner.client.motor_calls
    finally:
        remove()
        await owner.async_shutdown()


async def test_confirmed_unsupported_index_is_not_created(hass, monkeypatch):
    owner = await fixture_owner(hass, monkeypatch)
    owner.parameters.record_support(
        owner.parameters.address(4, 0x11, index=1), "get", SupportState.UNSUPPORTED
    )
    created = []
    remove = setup_configuration_sensors(owner, owner.config_entry, created.extend)
    try:
        assert not any(
            e.definition.key == "ctrl_position_current" and e.index == 1
            for e in created
        )
        assert any(
            e.definition.key == "ctrl_position_current" and e.index == 0
            for e in created
        )
    finally:
        remove()
        await owner.async_shutdown()


async def test_unknown_scalar_aliases_and_wrong_control_types_are_not_created(hass):
    owner = await instance(hass)
    try:
        assert not configuration_controls(owner, owner.config_entry, "number")
        assert not configuration_controls(owner, owner.config_entry, "select")
        # A readable/writable scalar field adds its actual numeric control only.
        info = DmpInfo(1, 0, 0x11, 1, minimum=0, maximum=250, step=1)
        owner.parameters.record_info(owner.parameters.address(4, 0x81), info)
        owner.parameters.observe(owner.parameters.address(4, 0x81), b"\x1e")
        numbers = configuration_controls(owner, owner.config_entry, "number")
        assert len(numbers) == 1 and numbers[0].definition.binding == (4, 0x81)
        assert not configuration_controls(owner, owner.config_entry, "select")
    finally:
        await owner.async_shutdown()


async def test_indexed_parameters_do_not_also_create_wrong_scalar_control_aliases(
    hass, monkeypatch
):
    owner = await fixture_owner(hass, monkeypatch)
    try:
        controls = configuration_controls(owner, owner.config_entry, "number")
        positional = [
            e for e in controls if e.definition.binding in {(4, 0x18), (4, 0x19)}
        ]
        assert len(positional) == 4 and all(e.index in [0, 1] for e in positional)
        assert not owner.client.motor_calls
    finally:
        await owner.async_shutdown()


async def test_motor_progress_timer_starts_on_transmission_not_during_queued_preparation(
    hass, monkeypatch
):
    import asyncio
    import threading

    from custom_components.nice_bidiwifi import motor_control

    owner = await fixture_owner(hass, monkeypatch)
    monkeypatch.setattr(motor_control, "PROGRESS_TIMEOUT", 0.12)
    # The test isolates the progress timer, not command-queue expiration.
    monkeypatch.setattr(motor_control, "HEARTBEAT_SECONDS", 0.5)
    monkeypatch.setattr(motor_control, "FEEDBACK_MAX_AGE", 5.0)
    entered = threading.Event()
    release = threading.Event()

    def queued(motor, direction):
        if direction != "stop" and not entered.is_set():
            entered.set()
            assert release.wait(2)

    owner.client.before_send = queued
    request = asyncio.create_task(owner.motor_control.async_move(0, 50))
    try:
        async with asyncio.timeout(2):
            while not entered.is_set():
                await asyncio.sleep(0.001)
        await asyncio.sleep(0.15)
        assert owner.motor_control.current is not None
        assert not owner.motor_control.current.cancelled.is_set()
        assert not owner.client.motor_calls
        # This assertion exercises preparation only. Restore the normal test
        # budget before motion so CPU scheduling does not become a stall test.
        monkeypatch.setattr(motor_control, "PROGRESS_TIMEOUT", 3.0)
        release.set()
        await request
        await finished(owner)
        assert owner.motor_control.last_reason == "target_reached"
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        await owner.async_shutdown()


@pytest.mark.parametrize("width", [1, 2, 3])
async def test_supported_indexed_feedback_layouts_are_capabilities_not_model_restrictions(
    hass, monkeypatch, width
):
    from custom_components.nice_bidiwifi import motor_control

    owner = await fixture_owner(hass, monkeypatch)
    # This exercises indexed decoding, not short watchdog deadlines. Reach the
    # target in one pulse and leave scheduling headroom on instrumented hosts.
    owner.client.step = 500
    monkeypatch.setattr(motor_control, "HEARTBEAT_SECONDS", 10.0)
    monkeypatch.setattr(motor_control, "FEEDBACK_MAX_AGE", 60.0)
    monkeypatch.setattr(motor_control, "PROGRESS_TIMEOUT", 60.0)
    monkeypatch.setattr(motor_control, "MAX_TRAVEL_SECONDS", 60.0)
    original = owner.client.read_dmp_indexed

    def read(group, parameter, index, **kwargs):
        data = original(group, parameter, index, **kwargs)
        return index.to_bytes(width, "big") + data[1:]

    owner.client.read_dmp_indexed = read
    for parameter in (0x11, 0x18, 0x19):
        info = replace(INFO, flags=0x80 | width)
        owner.client.dmp_info[(4, parameter)] = info
        owner.parameters.record_info(owner.parameters.address(4, parameter), info)
        for motor in range(2):
            owner.parameters.observe(
                owner.parameters.address(4, parameter, index=motor),
                read(4, parameter, motor),
            )
    entities = []
    remove = setup_motor_covers(owner, owner.config_entry, entities.extend)
    try:
        assert len(entities) == 2
        assert (
            entities[0].current_cover_position == 0
            and entities[1].current_cover_position == 100
        )
        await owner.motor_control.async_move(0, 50)
        await finished(owner)
        assert owner.motor_control.position(0).percent == 50
        assert owner.client.motor_calls[-1] == (0, "stop")
    finally:
        remove()
        await owner.async_shutdown()
