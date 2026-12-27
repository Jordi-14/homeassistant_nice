"""Coordinator tests."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from itertools import count
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

from custom_components.nice_bidiwifi import calibration as calibration_module
from custom_components.nice_bidiwifi import coordinator as coordinator_module
from custom_components.nice_bidiwifi import position as position_module
from custom_components.nice_bidiwifi.client import (
    DEP_ACTION_COURTESY_LIGHT,
    DEP_ACTION_PARTIAL_OPEN_1,
    NiceBidiAuthError,
    NiceBidiConnectionError,
    NiceBidiServiceCapability,
)
from custom_components.nice_bidiwifi.const import DOMAIN
from custom_components.nice_bidiwifi.coordinator import NiceBidiDataUpdateCoordinator
from custom_components.nice_bidiwifi.errors import NiceReadPreemptedError
from custom_components.nice_bidiwifi.models.capabilities import NiceCapabilities
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo, decode_dmp_info
from custom_components.nice_bidiwifi.protocol.t4.limit_reference import (
    LIMIT_FORMAT_KEY,
    limit_format,
)
from tests.conftest import FakeClient, config_entry_data, make_device_info, make_status


class FakeStore:
    """Storage fake for calibration tests."""

    def __init__(self, value: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.value = value
        self.error = error
        self.saved: dict[str, Any] | None = None

    async def async_load(self) -> dict[str, Any] | None:
        """Return stored value or raise configured error."""
        if self.error is not None:
            raise self.error
        return self.value

    async def async_save(self, data: dict[str, Any]) -> None:
        """Record saved data."""
        self.saved = data


def _coordinator(
    hass: HomeAssistant,
    *,
    data: dict[str, Any] | None = None,
) -> NiceBidiDataUpdateCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data=data or config_entry_data(), entry_id="entry-1")
    entry.add_to_hass(hass)
    return NiceBidiDataUpdateCoordinator(hass, entry)


async def test_setting_info_is_read_once_per_setting(hass: HomeAssistant) -> None:
    """Test the INFO of each writable setting is stored by its key."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.dmp_info = {(0x04, 0x86): decode_dmp_info(bytes.fromhex("0100f561021011"))}
    instance.client = client

    await instance._async_load_setting_info()

    assert instance.setting_info == {"photo_close_mode": client.dmp_info[(0x04, 0x86)]}


async def test_setting_info_yields_to_a_command_and_resumes(hass: HomeAssistant) -> None:
    """Review of #58: INFO reads yield to a pending command and the next load reads only what is missing."""
    instance = _coordinator(hass)
    client = FakeClient()
    info = decode_dmp_info(bytes.fromhex("0100f561021011"))
    client.dmp_info = {(0x04, 0x86): info}
    client.dmp_info_preempt_at = (0x04, 0x86)
    instance.client = client
    instance._setting_info_task = object()

    await instance._async_load_setting_info()

    assert instance.setting_info == {}
    assert instance._setting_info_task is None  # the next successful poll restarts the load
    first = list(client.dmp_info_reads)
    assert all(preemptible for *_, preemptible in first)

    await instance._async_load_setting_info()

    assert instance.setting_info == {"photo_close_mode": info}
    second = client.dmp_info_reads[len(first):]
    done_before = {(g, p) for g, p, _ in first[:-1]}
    assert not done_before & {(g, p) for g, p, _ in second if (g, p) in client.dmp_info}
async def test_register_info_is_read_for_scaled_registers(hass: HomeAssistant) -> None:
    """Test the INFO of the scaled time registers is stored by register."""
    instance = _coordinator(hass)
    client = FakeClient()
    info = decode_dmp_info(bytes.fromhex("01001111016401000a"))
    client.dmp_info = {(0x04, 0x5A): info, (0x04, 0x91): info}
    instance.client = client

    await instance._async_load_setting_info()

    assert instance.register_info == {"04/5A": info, "04/91": info}


async def test_controller_configuration_read_like_the_app(hass: HomeAssistant) -> None:
    """04/03 INFO array size 3 -> elements at index 1 and 2, joined (ROBUSR10 replies)."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.dmp_info = {(0x04, 0x03): decode_dmp_info(bytes.fromhex("0903078103"))}
    values = {1: bytes.fromhex("01524241335231300000"), 2: bytes.fromhex("025242363030000000")}
    client.read_dmp_indexed = lambda group, parameter, index, preemptible=False: values.get(index)
    instance.client = client

    await instance._async_load_setting_info()

    assert instance.controller_configuration == "RBA3R10, RB600"


async def test_controller_configuration_is_not_stored_in_part(hass: HomeAssistant) -> None:
    """Review of #61: a missing element leaves the value unknown and the load is tried again."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.dmp_info = {(0x04, 0x03): decode_dmp_info(bytes.fromhex("0903078103"))}
    values = {1: bytes.fromhex("01524241335231300000")}
    client.read_dmp_indexed = lambda group, parameter, index, preemptible=False: values.get(index)
    instance.client = client
    instance._setting_info_task = object()

    await instance._async_load_setting_info()

    assert instance.controller_configuration is None
    assert instance._setting_info_task is None


async def test_configuration_retry_keeps_loaded_setting_and_time_metadata(hass: HomeAssistant) -> None:
    """Both metadata consumers survive a missing configuration element after rebasing."""
    instance = _coordinator(hass)
    hass.config_entries.async_update_entry(instance.config_entry, options={"pro_controls": True})
    client = FakeClient()
    plain = decode_dmp_info(bytes.fromhex("01000a01006401"))
    scaled = decode_dmp_info(bytes.fromhex("01001111016401000a"))
    client.dmp_info = {
        (setting.group, setting.parameter): plain
        for setting in coordinator_module.SETTINGS.values()
    }
    client.dmp_info.update(dict.fromkeys(coordinator_module.SCALED_REGISTERS, scaled))
    client.dmp_info.update(dict.fromkeys(coordinator_module.POSITION_INFO_REGISTERS, plain))
    diagnostic = decode_dmp_info(bytes.fromhex("010000400101"))
    client.dmp_info.update(dict.fromkeys(coordinator_module.DIAGNOSTIC_INFO_REGISTERS, diagnostic))
    client.dmp_info[(0x04, 0x03)] = decode_dmp_info(bytes.fromhex("0903078103"))
    values = {1: b"\x01RBA3R10"}
    client.read_dmp_indexed = lambda group, parameter, index, preemptible=False: values.get(index)
    instance.client = client
    instance._setting_info_task = object()

    await instance._async_load_setting_info()

    expected_legacy = {s.key for s in coordinator_module.SETTINGS.values() if not s.requires_menu_permission}
    expected_scaled = {coordinator_module.SETTINGS_BY_REGISTER[binding].key for binding in coordinator_module.SCALED_REGISTERS if binding in coordinator_module.SETTINGS_BY_REGISTER}
    expected_positions = {
        coordinator_module.SETTINGS_BY_REGISTER[binding].key
        for binding in coordinator_module.POSITION_INFO_REGISTERS
        if binding in coordinator_module.SETTINGS_BY_REGISTER
    }
    assert set(instance.setting_info) == expected_legacy | expected_scaled | expected_positions
    assert instance.register_info == {
        "04/5A": scaled, "04/5C": scaled, "04/91": scaled, "04/D1": diagnostic, "04/D2": diagnostic,
        "04/11": plain, "04/18": plain, "04/19": plain
    }
    assert instance.controller_configuration is None
    assert instance._setting_info_task is None
    first_reads = len(client.dmp_info_reads)
    values[2] = b"\x02RB600"
    completed_task = object()
    instance._setting_info_task = completed_task

    await instance._async_load_setting_info()

    assert instance.controller_configuration == "RBA3R10, RB600"
    assert client.dmp_info_reads[first_reads:] == [(0x04, 0x03, True)]
    assert len(instance.register_info) == 8
    assert instance._setting_info_task is completed_task


async def test_controller_configuration_count_is_capped(hass: HomeAssistant) -> None:
    """Review of #61: a bad INFO array size must not start hundreds of reads."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.dmp_info = {(0x04, 0x03): decode_dmp_info(bytes.fromhex("090307820300"))}
    reads = []

    def read(group, parameter, index, preemptible=False):
        reads.append(index)
        return index.to_bytes(2, "big") + b"X"

    client.read_dmp_indexed = read
    instance.client = client

    await instance._async_load_setting_info()

    assert reads == list(range(1, coordinator_module.MAX_CONFIGURATION_ENTRIES + 1))


async def test_setting_info_failure_keeps_static_limits(hass: HomeAssistant) -> None:
    """Test a route without INFO support leaves the INFO map empty."""
    instance = _coordinator(hass)
    client = FakeClient()

    def fail(group: int, parameter: int):
        raise AttributeError("cloud client has no DMP INFO")

    client.read_dmp_info = fail
    instance.client = client

    await instance._async_load_setting_info()

    assert instance.setting_info == {}


async def test_setting_info_error_is_retried_a_few_times(hass: HomeAssistant) -> None:
    """Review of #58: an error must not stop the INFO load for the whole session."""
    instance = _coordinator(hass)
    client = FakeClient()
    info = decode_dmp_info(bytes.fromhex("0100f561021011"))
    calls = []

    def flaky(group: int, parameter: int, *, preemptible: bool = False):
        calls.append((group, parameter))
        if len(calls) == 1:
            raise OSError("wifi drop")
        return info if (group, parameter) == (0x04, 0x86) else None

    client.read_dmp_info = flaky
    instance.client = client
    for _ in range(coordinator_module.SETTING_INFO_ATTEMPTS):
        instance._setting_info_task = object()
        await instance._async_load_setting_info()
        if instance._setting_info_task is not None:
            break

    assert instance.setting_info == {"photo_close_mode": info}
    # settings this controller has no INFO for stop being asked after the last attempt
    assert instance._setting_info_task is not None
    assert instance._setting_info_attempts == coordinator_module.SETTING_INFO_ATTEMPTS


async def test_update_data_reads_status_and_caches_device_info(
    hass: HomeAssistant,
) -> None:
    """Test successful coordinator updates."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client

    assert instance.active_connection_route == "none"
    assert instance.local_connection_state == "unknown"
    assert instance.cloud_connection_state == "not_configured"

    result = await instance._async_update_data()

    assert result == replace(
        client.read_status_result,
        last_maneuvers_stale=False,
        registers={**client.read_status_result.registers, "NHK/Obstruct": "true"},
    )
    assert instance.device_info is client.read_info_result
    assert instance.connection_state == coordinator_module.CONNECTION_STATE_CONNECTED
    assert instance.active_connection_route == "local"
    assert instance.local_connection_state == "connected"
    assert instance.cloud_connection_state == "not_configured"
    assert instance.last_error is None
    assert isinstance(instance.last_successful_update, datetime)
    assert client.info_reads == 1

    await instance._async_update_data()
    assert client.info_reads == 1
    assert client.read_status_include_extended == [True, False]


async def test_update_data_reuses_cached_extended_status_between_broad_reads(
    hass: HomeAssistant,
) -> None:
    """Test broad BusT4 diagnostics are cached between slower refreshes."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client

    first = await instance._async_update_data()
    assert first.opening_speed == 60

    client.read_status_result = make_status(
        state="open",
        position=100.0,
        current_position=1000,
        opening_speed=None,
        opening_force=None,
        auto_close=None,
        limit_open=None,
        oxi_detected=None,
        oxi_product=None,
    )

    second = await instance._async_update_data()

    assert client.read_status_include_extended == [True, False]
    assert second.position == 100.0
    assert second.opening_speed == 60
    assert second.auto_close is True
    assert second.limit_open is True
    assert second.oxi_product == "OXI"


async def test_update_data_ignores_device_info_read_errors(
    hass: HomeAssistant,
) -> None:
    """Test that INFO metadata failure does not fail status updates."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_info_error = NiceBidiConnectionError("info unavailable")
    instance.client = client

    result = await instance._async_update_data()

    assert result == replace(
        client.read_status_result,
        last_maneuvers_stale=False,
        registers={**client.read_status_result.registers, "NHK/Obstruct": "true"},
    )
    assert instance.device_info is None
    assert client.info_reads == 1


async def test_update_data_falls_back_to_command_only_when_dmp_status_is_unsupported(
    hass: HomeAssistant,
) -> None:
    """Test devices with writable DoorAction can set up without DMP status."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_error = NiceBidiConnectionError(
        '<Response type="T4_REQUEST"><Error><Code>14</Code></Error></Response>'
    )
    instance.client = client

    result = await instance._async_update_data()

    assert result.state is None
    assert result.position is None
    assert result.registers == {}
    assert instance.device_info is client.read_info_result
    assert instance.status_polling_supported is False
    assert instance.connection_state == coordinator_module.CONNECTION_STATE_CONNECTED
    assert instance.last_error is None

    await instance._async_update_data()
    assert client.info_reads == 1


@pytest.mark.parametrize("error_code", ["5", "14"])
async def test_update_data_uses_nhk_status_when_dmp_status_is_unsupported(
    hass: HomeAssistant,
    error_code: str,
) -> None:
    """Test NHK DoorStatus is used for known DMP status compatibility errors."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_error = NiceBidiConnectionError(
        f'<Response type="T4_REQUEST"><Error><Code>{error_code}</Code></Error></Response>'
    )
    client.read_info_result = make_device_info(nhk_status=True)
    client.read_nhk_status_result = replace(
        make_status(
            state="closing",
            position=None,
            current_position=None,
            closed_position=None,
            open_position=None,
        ),
        registers={"NHK/DoorStatus": "closing", "NHK/InterfaceLastEvent": "225"},
    )
    instance.client = client

    result = await instance._async_update_data()

    assert result.state == "closing"
    # the first poll after the DMP fallback fills the STATUS sensors too
    assert instance.nhk_status_fields["NHK/InterfaceLastEvent"] == "225"
    assert result.position is None
    assert instance.device_info is client.read_info_result
    assert instance.status_polling_supported is True
    assert instance.connection_state == coordinator_module.CONNECTION_STATE_CONNECTED
    assert client.info_reads == 1
    assert client.nhk_status_reads == 1

    await instance._async_update_data()
    assert client.nhk_status_reads == 2
    assert client.info_reads == 1


async def test_update_data_keeps_cuwifi_unknown_door_status_available(
    hass: HomeAssistant,
) -> None:
    """Test transient CU_WIFI unknown DoorStatus is not treated as update failure."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_nhk_status_result = make_status(
        state=None,
        position=None,
        current_position=None,
        closed_position=None,
        open_position=None,
    )
    instance.client = client
    instance._use_nhk_status = True

    result = await instance._async_update_data()

    assert result.state is None
    assert result.position is None
    assert instance.connection_state == coordinator_module.CONNECTION_STATE_CONNECTED
    assert instance.last_error is None
    assert instance.last_update_success is True


async def test_motion_status_uses_nhk_status_after_fallback(
    hass: HomeAssistant,
) -> None:
    """Test NHK motion reads retain cached broad BusT4 diagnostics."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_nhk_status_result = make_status(
        state="opening",
        position=42.0,
        current_position=None,
        closed_position=None,
        open_position=None,
        opening_speed=None,
        maintenance_count=None,
        diagnostics_parameters=None,
    )
    instance.client = client
    instance._use_nhk_status = True
    instance._extended_status_cache = make_status()

    result = await instance._async_read_motion_status()

    assert result.state == "opening"
    assert result.position == 42.0
    assert result.opening_speed == 60
    assert result.maintenance_count == 12
    assert result.motor_temperature == 42
    assert result.service_voltage == 32
    assert client.nhk_status_reads == 1


async def test_motion_status_reuses_cached_extended_diagnostics(
    hass: HomeAssistant,
) -> None:
    """Test fast DMP calibration reads do not blank diagnostic entities."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_result = make_status(
        state="closing",
        position=55.0,
        current_position=550,
        opening_speed=None,
        maintenance_count=None,
        diagnostics_parameters=None,
    )
    instance.client = client
    instance._extended_status_cache = make_status()

    result = await instance._async_read_motion_status()

    assert result.state == "closing"
    assert result.position == 55.0
    assert result.current_position == 550
    assert result.opening_speed == 60
    assert result.maintenance_count == 12
    assert result.motor_temperature == 42
    assert result.service_voltage == 32
    assert client.read_status_include_extended == [False]


async def test_calibration_stop_accepts_code_5_when_fresh_status_is_stationary(
    hass: HomeAssistant,
) -> None:
    """Test an already-stopped controller can reject redundant Stop safely."""
    instance = _coordinator(hass)
    commands: list[str] = []

    async def fake_send_action(action: str, **_kwargs: Any) -> None:
        commands.append(action)
        raise HomeAssistantError(
            "Nice command failed: <Error><Code>5</Code></Error>"
        )

    async def fake_read_motion_status() -> Any:
        return make_status(state="stopped", position=81.0, current_position=810)

    instance._async_send_action = fake_send_action
    instance._async_read_motion_status = fake_read_motion_status

    await instance._async_send_calibration_stop(
        action="open",
        target=80,
        attempt=5,
    )

    assert commands == ["stop"]
    assert "fresh status confirmed stationary" in instance._calibration_events[-1]["message"]
    assert instance._calibration_events[-1]["details"]["error_code"] == "5"


async def test_calibration_stop_retries_code_5_once_while_still_moving(
    hass: HomeAssistant,
) -> None:
    """Test an explicit invalid-command Stop rejection gets one bounded retry."""
    instance = _coordinator(hass)
    commands: list[str] = []

    async def fake_send_action(action: str, **_kwargs: Any) -> None:
        commands.append(action)
        if len(commands) == 1:
            raise HomeAssistantError(
                "Nice command failed: <Error><Code>5</Code></Error>"
            )

    async def fake_read_motion_status() -> Any:
        return make_status(state="opening", position=79.0, current_position=790)

    instance._async_send_action = fake_send_action
    instance._async_read_motion_status = fake_read_motion_status

    await instance._async_send_calibration_stop(
        action="open",
        target=80,
        attempt=5,
    )

    assert commands == ["stop", "stop"]
    assert "accepted on bounded retry" in instance._calibration_events[-1]["message"]


async def test_calibration_stop_fails_after_two_code_5_rejections_while_moving(
    hass: HomeAssistant,
) -> None:
    """Test calibration never assumes that a repeatedly rejected Stop worked."""
    instance = _coordinator(hass)
    commands: list[str] = []

    async def fake_send_action(action: str, **_kwargs: Any) -> None:
        commands.append(action)
        raise HomeAssistantError(
            "Nice command failed: <Error><Code>5</Code></Error>"
        )

    async def fake_read_motion_status() -> Any:
        return make_status(state="opening", position=82.0, current_position=820)

    instance._async_send_action = fake_send_action
    instance._async_read_motion_status = fake_read_motion_status

    with pytest.raises(
        calibration_module.NiceCalibrationError,
        match="twice while status still reports opening",
    ):
        await instance._async_send_calibration_stop(
            action="open",
            target=80,
            attempt=5,
        )

    assert commands == ["stop", "stop"]
    assert instance._calibration_events[-1]["details"]["rejection_count"] == 2


async def test_update_data_does_not_fallback_to_command_only_for_other_status_errors(
    hass: HomeAssistant,
) -> None:
    """Test non-Code 14 status errors still fail setup/update."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_error = NiceBidiConnectionError(
        '<Response type="T4_REQUEST"><Error><Code>4</Code></Error></Response>'
    )
    instance.client = client

    with pytest.raises(UpdateFailed):
        await instance._async_update_data()

    assert instance.status_polling_supported is True
    assert instance.connection_state == coordinator_module.CONNECTION_STATE_FAILED


async def test_update_data_does_not_use_command_only_mode_for_code_5(
    hass: HomeAssistant,
) -> None:
    """Code 5 still fails when INFO does not provide readable NHK status."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_error = NiceBidiConnectionError(
        '<Response type="T4_REQUEST"><Error><Code>5</Code></Error></Response>'
    )
    instance.client = client

    with pytest.raises(UpdateFailed):
        await instance._async_update_data()

    assert instance.status_polling_supported is True


async def test_update_data_maps_auth_failure(hass: HomeAssistant) -> None:
    """Test auth error handling."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_error = NiceBidiAuthError("denied")
    instance.client = client

    with pytest.raises(ConfigEntryAuthFailed):
        await instance._async_update_data()

    assert instance.connection_state == coordinator_module.CONNECTION_STATE_AUTH_FAILED
    assert instance.active_connection_route == "none"
    assert instance.local_connection_state == "disconnected"
    assert instance.last_error == "denied"
    assert client.closed is True


async def test_preempted_poll_keeps_last_status(hass: HomeAssistant) -> None:
    """A poll that yields to a command must not make entities unavailable."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(await instance._async_update_data())
    previous = instance.data

    client.read_status_error = NiceReadPreemptedError("yielded")
    result = await instance._async_update_data()

    assert result is previous
    assert client.read_status_preemptible[-1] is True
    assert instance.connection_state == coordinator_module.CONNECTION_STATE_CONNECTED
    assert instance.last_error is None
    assert client.closed is False


async def test_preempted_first_poll_is_an_update_failure(hass: HomeAssistant) -> None:
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_error = NiceReadPreemptedError("yielded")
    instance.client = client

    with pytest.raises(UpdateFailed):
        await instance._async_update_data()


async def test_command_returns_before_post_command_refresh_finishes(
    hass: HomeAssistant,
) -> None:
    """The service call completes as soon as the interface acknowledges."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    release_refresh = asyncio.Event()
    refresh_started = False

    async def slow_refresh() -> None:
        nonlocal refresh_started
        refresh_started = True
        await release_refresh.wait()

    instance.async_request_refresh = slow_refresh

    await asyncio.wait_for(instance.async_send_action("open"), timeout=1.0)

    assert client.actions == ["open"]
    # The owned refresh starts on the next loop turn, after handle storage.
    await asyncio.sleep(0)
    assert refresh_started is True
    release_refresh.set()
    await hass.async_block_till_done()
    await instance._async_cancel_position_simulation()
    await instance._async_cancel_post_command_refresh()


async def test_brief_read_failure_keeps_the_last_status(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A short outage keeps the last status instead of making entities unavailable."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    now = [1000.0]
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: now[0])
    instance.async_set_updated_data(await instance._async_update_data())
    previous = instance.data

    client.read_status_error = NiceBidiConnectionError("device did not respond")
    now[0] += 30
    assert await instance._async_update_data() is previous
    assert instance.connection_state == coordinator_module.CONNECTION_STATE_FAILED
    assert instance.update_interval == coordinator_module.UPDATE_FAILURE_RETRY_INTERVAL

    now[0] += coordinator_module.UPDATE_FAILURE_GRACE_SECONDS
    with pytest.raises(UpdateFailed):
        await instance._async_update_data()
    assert instance.update_interval == coordinator_module.ERROR_UPDATE_INTERVAL


async def test_read_failure_without_a_recent_success_is_still_an_update_failure(
    hass: HomeAssistant,
) -> None:
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_error = NiceBidiConnectionError("offline")
    instance.client = client

    with pytest.raises(UpdateFailed):
        await instance._async_update_data()


async def test_update_data_maps_connection_failure(hass: HomeAssistant) -> None:
    """Test connection error handling."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_error = NiceBidiConnectionError("offline")
    instance.client = client

    with pytest.raises(UpdateFailed):
        await instance._async_update_data()

    assert instance.connection_state == coordinator_module.CONNECTION_STATE_FAILED
    assert instance.active_connection_route == "none"
    assert instance.local_connection_state == "disconnected"
    assert instance.last_error == "offline"
    assert instance.update_interval == coordinator_module.ERROR_UPDATE_INTERVAL
    assert client.closed is True


async def test_send_action_records_command_metadata(hass: HomeAssistant) -> None:
    """Test command success handling."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(make_status(state="closed", position=0.0, current_position=0))

    await instance._async_send_action("open", refresh=False)

    assert client.actions == ["open"]
    assert instance.connection_state == coordinator_module.CONNECTION_STATE_CONNECTED
    assert instance.last_command == "open"
    assert isinstance(instance.last_command_latency_ms, int)
    assert instance.update_interval == coordinator_module.MOVING_UPDATE_INTERVAL
    assert instance.display_position_estimated is True

    await instance._async_cancel_position_simulation()


async def test_stop_preserves_in_flight_estimated_position(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test Stop freezes the optimistic position instead of snapping to an endpoint."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    clock = 0.0
    monkeypatch.setattr(position_module.time, "monotonic", lambda: clock)
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock)
    instance.async_set_updated_data(make_status(state="closed", position=0.0, current_position=0))

    await instance._async_send_action("open", refresh=False)
    moving = make_status(state="opening", position=10.0, current_position=100)
    instance.async_set_updated_data(moving)
    instance._sync_position_simulation_from_status(moving)
    clock = 1.0
    held = instance.display_position
    assert held == pytest.approx(11.0)

    await instance._async_send_action("stop", refresh=False)

    assert client.actions == ["open", "stop"]
    assert instance._last_known_position == held
    assert instance.position_simulation_action is None


async def test_recent_stop_command_masks_stale_open_status(hass: HomeAssistant) -> None:
    """Test stale CU_WIFI endpoint status is held as stopped after a local stop."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(make_status(state="closing", position=55.0, current_position=None))
    instance._last_known_position = 55.0

    await instance._async_send_action("stop", refresh=False)

    client.read_status_result = make_status(state="open", position=100.0, current_position=None)
    result = await instance._async_update_data()
    instance.async_set_updated_data(result)

    assert result.state == "stopped"
    assert result.position is None
    assert instance.display_position == 55.0
    assert instance.display_position_estimated is True
    assert result.registers["NHK/RecentStopOverride"] == "open"


async def test_recent_stop_command_masks_stale_closed_status(hass: HomeAssistant) -> None:
    """Test a stale CU_WIFI closed endpoint is held as stopped after a local stop."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(make_status(state="closing", position=35.0, current_position=None))
    instance._last_known_position = 35.0

    await instance._async_send_action("stop", refresh=False)

    client.read_status_result = make_status(state="closed", position=0.0, current_position=None)
    result = await instance._async_update_data()
    instance.async_set_updated_data(result)

    assert result.state == "stopped"
    assert result.position is None
    assert instance.display_position == 35.0
    assert instance.display_position_estimated is True
    assert result.registers["NHK/RecentStopOverride"] == "closed"


async def test_movement_command_clears_recent_stop_hint(hass: HomeAssistant) -> None:
    """Test movement commands clear the local stop-state override."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(make_status(state="closing", position=55.0, current_position=None))

    await instance._async_send_action("stop", refresh=False)
    await instance._async_send_action("open", refresh=False)

    client.read_status_result = make_status(state="opening", position=60.0, current_position=None)
    result = await instance._async_update_data()
    instance.async_set_updated_data(result)

    assert result.state == "opening"
    assert "NHK/RecentStopOverride" not in result.registers

    await instance._async_cancel_position_simulation()


async def test_display_position_uses_last_known_sparse_position(hass: HomeAssistant) -> None:
    """Test sparse CU_WIFI position updates keep the last displayed position."""
    instance = _coordinator(hass)
    instance._store_successful_status(make_status(state="stopped", position=42.0))
    instance.async_set_updated_data(make_status(state="closing", position=None, current_position=None))

    assert instance.display_position == 42.0
    assert instance.display_position_estimated is True


async def test_stopped_status_uses_last_known_position(hass: HomeAssistant) -> None:
    """Test stopped CU_WIFI status without position behaves like a mid-travel stop."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_result = make_status(state="stopped", position=None, current_position=None)
    instance.client = client
    instance._last_known_position = 44.0

    result = await instance._async_update_data()
    instance.async_set_updated_data(result)

    assert result.state == "stopped"
    assert result.position is None
    assert instance.display_position == 44.0
    assert instance.display_position_estimated is True
    assert result.registers["NHK/LastKnownPositionFallback"] == "44.0"


@pytest.mark.parametrize(
    ("action", "terminal_state", "seed_position", "expected_position"),
    [
        ("open", "open", 20.0, 100.0),
        ("close", "closed", 80.0, 0.0),
    ],
)
async def test_matching_terminal_status_stops_simulation_and_confirms_endpoint(
    hass: HomeAssistant,
    action: str,
    terminal_state: str,
    seed_position: float,
    expected_position: float,
) -> None:
    """Test a terminal BiDi state immediately ends matching display movement."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    client.read_status_result = make_status(
        state="stopped",
        position=seed_position,
        current_position=None,
    )
    seed = await instance._async_update_data()
    instance.async_set_updated_data(seed)
    instance._start_position_simulation(action)

    client.read_status_result = make_status(
        state=terminal_state,
        position=None,
        current_position=None,
        closed_position=None,
        open_position=None,
    )
    result = await instance._async_update_data()
    instance.async_set_updated_data(result)

    assert result.position == expected_position
    assert result.registers["NHK/ConfirmedEndpointPosition"] == terminal_state
    assert instance.display_position == expected_position
    assert instance.display_position_estimated is False
    assert instance.position_simulation_action is None
    assert instance.position_source == "confirmed_endpoint"


@pytest.mark.parametrize("terminal_state", ["open", "closed"])
async def test_state_only_terminal_status_never_creates_position(
    hass: HomeAssistant,
    terminal_state: str,
) -> None:
    """Test endpoint state alone does not create position support."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    client.read_status_result = make_status(
        state=terminal_state,
        position=None,
        current_position=None,
        closed_position=None,
        open_position=None,
    )

    result = await instance._async_update_data()
    instance.async_set_updated_data(result)

    assert result.position is None
    assert instance.position_reporting_observed is False
    assert instance.display_position is None
    assert instance.position_source is None
    assert "NHK/ConfirmedEndpointPosition" not in result.registers


@pytest.mark.parametrize("terminal_state", ["stopped", "partially_open"])
async def test_unobserved_external_movement_invalidates_stale_position(
    hass: HomeAssistant,
    terminal_state: str,
) -> None:
    """Test a movement missed between idle polls does not retain its old endpoint."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    client.read_status_result = make_status(
        state="closed",
        position=0.0,
        current_position=None,
    )
    seed = await instance._async_update_data()
    instance.async_set_updated_data(seed)

    client.read_status_result = make_status(
        state=terminal_state,
        position=None,
        current_position=None,
        closed_position=None,
        open_position=None,
    )
    result = await instance._async_update_data()
    instance.async_set_updated_data(result)

    assert result.position is None
    assert result.registers["NHK/LastKnownPositionInvalidated"] == (
        "unobserved_external_movement"
    )
    assert instance.position_reporting_observed is True
    assert instance.display_position is None
    assert instance.display_position_estimated is False
    assert instance.position_source is None


async def test_set_position_uses_display_position_when_status_position_is_sparse(
    hass: HomeAssistant,
) -> None:
    """Test set-position commands can start from cached CU_WIFI display position."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(make_status(state="stopped", position=None, current_position=None))
    instance._last_known_position = 55.0
    instance._position_reporting_observed = True
    refreshes = 0

    async def fake_request_refresh() -> None:
        nonlocal refreshes
        refreshes += 1

    instance.async_request_refresh = fake_request_refresh

    await instance.async_set_position(100)

    assert client.actions == ["open"]
    await asyncio.sleep(0)
    assert refreshes == 1
    assert instance.position_simulation_action == "open"

    await instance._async_cancel_position_simulation()
    await instance._async_cancel_post_command_refresh()


async def test_cancel_post_command_delay_does_not_cancel_started_refresh(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling a delay cannot turn a successful in-flight read unavailable."""
    instance = _coordinator(hass)
    monkeypatch.setattr(position_module, "POST_COMMAND_REFRESH_DELAY_SECONDS", 0)
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    refresh_finished = asyncio.Event()
    refresh_cancelled = False

    async def fake_request_refresh() -> None:
        nonlocal refresh_cancelled
        refresh_started.set()
        try:
            await release_refresh.wait()
        except asyncio.CancelledError:
            refresh_cancelled = True
            raise
        finally:
            refresh_finished.set()

    instance.async_request_refresh = fake_request_refresh
    instance._schedule_post_command_refresh()
    await refresh_started.wait()

    await instance._async_cancel_post_command_refresh()

    assert refresh_cancelled is False
    release_refresh.set()
    await refresh_finished.wait()


async def test_position_simulation_uses_calibrated_travel_speed(
    hass: HomeAssistant,
) -> None:
    """Test display animation uses measured full-travel calibration speed."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(make_status(state="closed", position=0.0, current_position=0))
    instance.calibration_profile = {
        "travel_speed": {
            "open": {
                "speed_percent_per_second": 5.0,
            }
        }
    }

    await instance._async_send_action("open", refresh=False)

    assert instance.position_simulation_action == "open"
    assert instance.position_simulation_speed_percent_per_second == 4.5

    await instance._async_cancel_position_simulation()


async def test_position_simulation_falls_back_without_calibration(
    hass: HomeAssistant,
) -> None:
    """Test display animation falls back to 1% per second."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(make_status(state="open", position=100.0, current_position=1000))

    await instance._async_send_action("close", refresh=False)

    assert instance.position_simulation_action == "close"
    assert instance.position_simulation_speed_percent_per_second == 1.0

    await instance._async_cancel_position_simulation()


async def test_position_simulation_learns_speed_from_sparse_live_samples(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sparse T4 positions set the interpolation speed instead of causing jumps."""
    instance = _coordinator(hass)
    now = [100.0]
    monkeypatch.setattr(position_module.time, "monotonic", lambda: now[0])

    instance._sync_position_simulation_from_status(
        make_status(state="opening", position=20.0, current_position=200)
    )
    now[0] = 105.0
    instance._sync_position_simulation_from_status(
        make_status(state="opening", position=40.0, current_position=400)
    )

    assert instance.observed_position_speed_percent_per_second == {"open": 4.0}
    assert instance.position_simulation_speed_percent_per_second == 3.6
    now[0] = 107.0
    assert instance._current_simulated_position() == pytest.approx(47.2)

    await instance._async_cancel_position_simulation()


async def test_send_action_wraps_connection_errors(hass: HomeAssistant) -> None:
    """Test command connection error handling."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.send_action_error = NiceBidiConnectionError("offline")
    instance.client = client

    with pytest.raises(HomeAssistantError, match="command failed"):
        await instance._async_send_action("stop", refresh=False)

    assert instance.connection_state == coordinator_module.CONNECTION_STATE_FAILED
    assert instance.active_connection_route == "none"
    assert instance.local_connection_state == "disconnected"
    assert instance.last_error == "offline"
    assert client.closed is True


async def test_send_dep_action_records_command_metadata(hass: HomeAssistant) -> None:
    """Test DEP command success handling."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(make_status(state="closed", position=0.0, current_position=0))

    await instance._async_send_dep_action(DEP_ACTION_PARTIAL_OPEN_1, refresh=False)

    assert client.dep_actions == [DEP_ACTION_PARTIAL_OPEN_1]
    assert instance.connection_state == coordinator_module.CONNECTION_STATE_CONNECTED
    assert instance.last_command == DEP_ACTION_PARTIAL_OPEN_1
    assert isinstance(instance.last_command_latency_ms, int)
    assert instance.update_interval == coordinator_module.MOVING_UPDATE_INTERVAL
    assert instance.display_position_estimated is True
    assert instance.position_simulation_action == "open"

    await instance._async_cancel_position_simulation()


async def test_partial_open_without_reported_position_never_simulates(
    hass: HomeAssistant,
) -> None:
    """Test a state-only gate never exposes an invented partial-open position."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(
        make_status(
            state="closed",
            position=None,
            current_position=None,
            closed_position=None,
            open_position=None,
        )
    )

    await instance._async_send_dep_action(DEP_ACTION_PARTIAL_OPEN_1, refresh=False)

    assert client.dep_actions == [DEP_ACTION_PARTIAL_OPEN_1]
    assert instance.position_reporting_observed is False
    assert instance.display_position is None
    assert instance.display_position_estimated is False
    assert instance.position_simulation_action is None


async def test_send_dep_action_uses_fast_poll_for_non_movement_actions(hass: HomeAssistant) -> None:
    """Test non-movement DEP actions still trigger post-command fast polling."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client

    await instance._async_send_dep_action(DEP_ACTION_COURTESY_LIGHT, refresh=False)

    assert client.dep_actions == [DEP_ACTION_COURTESY_LIGHT]
    assert instance.update_interval == coordinator_module.MOVING_UPDATE_INTERVAL


async def test_post_command_fast_poll_window_keeps_idle_status_fast(hass: HomeAssistant) -> None:
    """Test idle status continues fast polling shortly after a command."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client

    await instance._async_send_action("stop", refresh=False)

    client.read_status_result = make_status(state="open", position=100.0)
    await instance._async_update_data()

    assert instance.update_interval == coordinator_module.MOVING_UPDATE_INTERVAL


async def test_expired_post_command_fast_poll_window_returns_to_idle(hass: HomeAssistant) -> None:
    """Test idle status returns to idle polling after the command window."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance._post_command_fast_poll_until_monotonic = 0.0

    client.read_status_result = make_status(state="open", position=100.0)
    await instance._async_update_data()

    assert instance.update_interval == coordinator_module.IDLE_UPDATE_INTERVAL
    assert instance._post_command_fast_poll_until_monotonic is None


async def test_moving_status_stays_fast_after_command_window_expires(hass: HomeAssistant) -> None:
    """Test motion keeps fast polling after the command window expires."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance._post_command_fast_poll_until_monotonic = 0.0

    client.read_status_result = make_status(state="opening", position=None)
    await instance._async_update_data()

    assert instance.update_interval == coordinator_module.MOVING_UPDATE_INTERVAL
    assert instance._post_command_fast_poll_until_monotonic is None


async def test_send_dep_action_wraps_connection_errors(hass: HomeAssistant) -> None:
    """Test DEP command connection error handling."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.send_dep_action_error = NiceBidiConnectionError("offline")
    instance.client = client

    with pytest.raises(HomeAssistantError, match="command failed"):
        await instance._async_send_dep_action(DEP_ACTION_PARTIAL_OPEN_1, refresh=False)

    assert instance.connection_state == coordinator_module.CONNECTION_STATE_FAILED
    assert instance.last_error == "offline"
    assert client.closed is True


async def test_code_5_disables_only_the_rejected_dep_action(
    hass: HomeAssistant,
) -> None:
    """A rejected DEP action is hidden for the session without disabling peers."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.send_dep_action_error = NiceBidiConnectionError(
        '<Response><Error><Code>5</Code></Error></Response>'
    )
    instance.client = client

    with pytest.raises(HomeAssistantError, match="command failed"):
        await instance._async_send_dep_action(
            DEP_ACTION_PARTIAL_OPEN_1,
            refresh=False,
        )

    assert instance.rejected_t4_actions == (DEP_ACTION_PARTIAL_OPEN_1,)
    assert instance.t4_action_supported(DEP_ACTION_PARTIAL_OPEN_1) is False
    assert instance.t4_action_supported(DEP_ACTION_COURTESY_LIGHT) is True


async def test_t4_actions_use_the_nhk_service_when_t4_requests_are_unsupported(
    hass: HomeAssistant,
) -> None:
    """IT4WIFI: DMP status fell back to NHK (Code 5) and T4_allowed is advertised, so no DEP frame is sent."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.capabilities = SimpleNamespace(
        t4_allowed=SimpleNamespace(advertised=True),
        t4_action_service=True,
        supports_t4_action=lambda code: True,
    )

    await instance._async_send_dep_action(DEP_ACTION_PARTIAL_OPEN_1, refresh=False)
    assert client.dep_actions == [DEP_ACTION_PARTIAL_OPEN_1]  # DMP status works: DEP as before

    instance._use_nhk_status = True
    await instance._async_send_dep_action(DEP_ACTION_PARTIAL_OPEN_1, refresh=False)
    assert client.t4_actions == [DEP_ACTION_PARTIAL_OPEN_1]
    assert client.dep_actions == [DEP_ACTION_PARTIAL_OPEN_1]
    await instance._async_cancel_position_simulation()


def _t4_capabilities(owner_id: str | None, permission: str | None) -> NiceCapabilities:
    """Real capabilities with T4_allowed and, optionally, a T4Action service."""
    info = make_device_info()
    services = ()
    if owner_id is not None:
        services = (
            NiceBidiServiceCapability(
                owner="Device",
                owner_id=owner_id,
                name="T4Action",
                path=f'Response/Devices/Device[@id="{owner_id}"]/Services/T4Action',
                value_type="string",
                permission=permission,
                values_raw=None,
                values=(),
            ),
        )
    t4_allowed = NiceBidiServiceCapability(
        owner="Device",
        owner_id="1",
        name="T4_allowed",
        path='Response/Devices/Device[@id="1"]/Properties/T4_allowed',
        value_type="string",
        permission="r",
        values_raw="1FFFF8FE",
        values=(),
    )
    info = replace(info, services=(*info.services, *services), properties=(*info.properties, t4_allowed))
    return NiceCapabilities.from_device_info(info, 1)


@pytest.mark.parametrize(
    ("owner_id", "permission", "via_nhk"),
    [("1", "w", True), (None, None, False), ("1", "r", False), ("2", "w", False)],
)
async def test_t4_action_route_needs_a_writable_t4action_service(
    hass: HomeAssistant, owner_id: str | None, permission: str | None, via_nhk: bool
) -> None:
    """The NHK route needs a writable T4Action on the selected device; otherwise DEP stays."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.capabilities = _t4_capabilities(owner_id, permission)
    assert instance.capabilities.t4_allowed.advertised
    instance._use_nhk_status = True

    await instance._async_send_dep_action(DEP_ACTION_PARTIAL_OPEN_1, refresh=False)

    assert client.t4_actions == ([DEP_ACTION_PARTIAL_OPEN_1] if via_nhk else [])
    assert client.dep_actions == ([] if via_nhk else [DEP_ACTION_PARTIAL_OPEN_1])
    await instance._async_cancel_position_simulation()


async def test_write_dmp_register_records_command_metadata(hass: HomeAssistant) -> None:
    """Test DMP register write success handling."""
    instance = _coordinator(hass)
    instance.data = make_status(state="closed")
    client = FakeClient()
    instance.client = client
    instance._extended_status_next_refresh_monotonic = 999999.0

    await instance._async_write_dmp_register(0x04, 0x80, 1, refresh=False)

    assert client.dmp_writes == [(0x04, 0x80, 1, 1)]
    assert instance.connection_state == coordinator_module.CONNECTION_STATE_CONNECTED
    assert instance.last_command == "dmp_04_80_set"
    assert isinstance(instance.last_command_latency_ms, int)
    assert instance.update_interval == coordinator_module.IDLE_UPDATE_INTERVAL
    assert instance._extended_status_next_refresh_monotonic == 999999.0
    assert client.value_reads == [(0x04, 0x80)]
    assert instance.last_command_result.verification == "verified"


async def test_scan_request_during_a_scan_is_kept(hass: HomeAssistant) -> None:
    """A scan request that came while a scan ran must survive the scan end, even when that scan was requested too."""
    instance = _coordinator(hass)
    # the scan was itself requested (due 0.0); one more request came while it ran
    started = instance._extended_scan_requests
    instance._extended_scan_requests += 1
    instance._extended_status_next_refresh_monotonic = 0.0
    instance._cache_extended_status(make_status(), scan_due=started)
    assert instance._extended_status_next_refresh_monotonic == 0.0

    # no request during the scan: schedule the next one
    instance._cache_extended_status(make_status(), scan_due=instance._extended_scan_requests)
    assert instance._extended_status_next_refresh_monotonic > 0.0


async def test_write_dmp_register_blocks_while_gate_is_moving(hass: HomeAssistant) -> None:
    """Test BusT4 config writes are blocked during motion."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.async_set_updated_data(make_status(state="opening"))

    with pytest.raises(HomeAssistantError, match="blocked while the gate is moving"):
        await instance.async_write_dmp_register(0x04, 0x80, 1)

    assert client.dmp_writes == []


async def test_write_dmp_register_blocks_aria_clbox_speed_at_backend(
    hass: HomeAssistant,
) -> None:
    """Test the coordinator enforces the CLBOX safety rule independently of entities."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    instance.device_info = make_device_info(
        device_product="CLBOX",
        device_description="Control unit",
    )
    instance.async_set_updated_data(make_status(state="open"))

    with pytest.raises(HomeAssistantError, match="ARIA200S / CLBOX"):
        await instance.async_write_dmp_register(0x04, 0x42, 75)

    assert client.dmp_writes == []


async def test_write_dmp_register_wraps_connection_errors(hass: HomeAssistant) -> None:
    """Test DMP register write connection error handling."""
    instance = _coordinator(hass)
    instance.data = make_status(state="closed")
    client = FakeClient()
    client.write_dmp_register_error = NiceBidiConnectionError("offline")
    instance.client = client

    with pytest.raises(HomeAssistantError, match="DMP write failed"):
        await instance._async_write_dmp_register(0x04, 0x80, 1, refresh=False)

    assert instance.connection_state == coordinator_module.CONNECTION_STATE_FAILED
    assert instance.last_error == "offline"
    assert client.closed is True


def test_encoder_position_helpers_support_forward_and_reverse_bounds(
    hass: HomeAssistant,
) -> None:
    """Test raw/percent conversion helpers."""
    forward = make_status(position=50.0, current_position=500, closed_position=0, open_position=1000)
    reverse = make_status(position=50.0, current_position=500, closed_position=1000, open_position=0)

    assert NiceBidiDataUpdateCoordinator._raw_for_percent(forward, 25) == 250
    assert NiceBidiDataUpdateCoordinator._percent_for_raw(forward, 750) == 75.0
    assert NiceBidiDataUpdateCoordinator._raw_reached("open", forward, 600, 500)
    assert NiceBidiDataUpdateCoordinator._raw_reached("close", forward, 400, 500)

    assert NiceBidiDataUpdateCoordinator._raw_for_percent(reverse, 25) == 750
    assert NiceBidiDataUpdateCoordinator._percent_for_raw(reverse, 250) == 75.0
    assert NiceBidiDataUpdateCoordinator._raw_reached("open", reverse, 400, 500)
    assert NiceBidiDataUpdateCoordinator._raw_reached("close", reverse, 600, 500)


def test_position_bounds_validation_and_endpoint_helpers() -> None:
    """Test position validation, clamping, and endpoint detection."""
    open_status = make_status(state="open", position=100.0, current_position=1000)
    closed_status = make_status(state="closed", position=0.0, current_position=0)

    NiceBidiDataUpdateCoordinator._validate_position_bounds(open_status)
    assert NiceBidiDataUpdateCoordinator._clamp_raw(open_status, -50) == 0
    assert NiceBidiDataUpdateCoordinator._clamp_raw(open_status, 1200) == 1000
    assert NiceBidiDataUpdateCoordinator._is_at_endpoint(open_status, "open")
    assert NiceBidiDataUpdateCoordinator._is_at_endpoint(closed_status, "close")

    with pytest.raises(HomeAssistantError, match="identical"):
        NiceBidiDataUpdateCoordinator._validate_position_bounds(
            make_status(closed_position=10, open_position=10)
        )

    assert NiceBidiDataUpdateCoordinator._has_encoder_calibration_data(open_status)
    assert not NiceBidiDataUpdateCoordinator._has_encoder_calibration_data(
        make_status(position=100.0, current_position=None, closed_position=None, open_position=None)
    )


def test_calibration_source_detection_handles_live_percent_and_scalar(
    hass: HomeAssistant,
) -> None:
    """Test non-encoder live position source detection."""
    instance = _coordinator(hass)
    percent_status = replace(
        make_status(
            state="opening",
            position=76.0,
            current_position=None,
            closed_position=None,
            open_position=None,
        ),
        registers={
            "NHK/T4InstantPosition": "76",
            "NHK/T4InstantPositionRaw": "76",
            "NHK/T4InstantPositionScale": "percent",
        },
    )

    percent_source = instance._calibration_position_source_for_status(percent_status)

    assert percent_source.mode == "live_percent"
    assert instance._calibration_percent_for_status(percent_status, percent_source) == 76.0

    scalar_status = replace(
        make_status(
            state="opening",
            position=50.0,
            current_position=None,
            closed_position=None,
            open_position=None,
        ),
        registers={
            "NHK/T4InstantPosition": "50",
            "NHK/T4InstantPositionRaw": "3500",
            "NHK/T4InstantPositionScale": "raw_0_7000",
        },
    )

    scalar_source = instance._calibration_position_source_for_status(scalar_status)
    scalar_source.scalar_closed_raw = 0
    scalar_source.scalar_open_raw = 7000

    assert scalar_source.mode == "live_scalar"
    assert instance._calibration_percent_for_status(scalar_status, scalar_source) == 50.0
    assert instance._raw_for_percent_from_source(scalar_source, 25.0) == 1750

    reverse_source = instance._calibration_position_source_for_status(scalar_status)
    instance._learn_live_scalar_bounds_from_travel(reverse_source, "open", 5000, 1000)
    assert reverse_source.scalar_closed_raw == 5000
    assert reverse_source.scalar_open_raw == 1000
    reverse_midpoint = replace(
        scalar_status,
        registers={
            "NHK/T4InstantPosition": "50",
            "NHK/T4InstantPositionRaw": "3000",
            "NHK/T4InstantPositionScale": "raw_0_7000",
        },
    )
    assert instance._calibration_percent_for_status(reverse_midpoint, reverse_source) == 50.0


def test_live_position_calibration_requires_dense_monotonic_coverage(
    hass: HomeAssistant,
) -> None:
    """Test coarse position events cannot be mistaken for target-grade feedback."""
    instance = _coordinator(hass)
    seed = make_status(
        state="opening",
        position=0.0,
        current_position=None,
        closed_position=None,
        open_position=None,
    )
    seed = replace(
        seed,
        registers={
            **seed.registers,
            "NHK/T4InstantPositionScale": "percent",
        },
    )
    source = instance._calibration_position_source_for_status(seed)
    source.observed_values = {0.0, 25.0, 50.0, 75.0, 100.0}
    source.monotonic_transitions = 4

    assert instance._calibration_source_can_measure_targets(source) is False
    assert instance._calibration_source_quality(source)["max_gap_percent"] == 25.0

    source.observed_values = {float(value) for value in range(0, 101, 10)}
    source.monotonic_transitions = 10

    assert instance._calibration_source_can_measure_targets(source) is True


def test_live_scalar_status_uses_calibration_bounds_for_display(
    hass: HomeAssistant,
) -> None:
    """Test calibrated live-scalar bounds replace the static 0..7000 display scale."""
    instance = _coordinator(hass)
    instance.calibration_profile = {
        "mode": "live_scalar",
        "bounds": {
            "live_scalar_closed_raw": 1000,
            "live_scalar_open_raw": 5000,
        },
    }
    status = replace(
        make_status(
            state="opening",
            position=28.6,
            current_position=None,
            closed_position=None,
            open_position=None,
        ),
        registers={
            "NHK/T4InstantPosition": "29",
            "NHK/T4InstantPositionRaw": "3000",
            "NHK/T4InstantPositionScale": "raw_0_7000",
        },
    )

    normalized = instance._normalize_status_for_display(status)

    assert normalized.position == 50.0
    assert normalized.registers["NHK/T4CalibratedPosition"] == "50.0"


def test_calibrated_stop_raw_interpolates_valid_samples(
    hass: HomeAssistant,
) -> None:
    """Test calibrated stop interpolation."""
    instance = _coordinator(hass)
    instance.calibration_profile = {
        "samples": {
            "open": [
                {
                    "valid": True,
                    "target_percent": 50,
                    "corrected_stop_percent": 45,
                    "selected_abs_error_percent": 0.5,
                }
            ]
        }
    }

    stop_raw = instance._calibrated_stop_raw(
        25,
        "open",
        make_status(position=25.0, current_position=250, closed_position=0, open_position=1000),
    )

    assert stop_raw == 225


def test_calibrated_stop_delay_uses_full_travel_speed(hass: HomeAssistant) -> None:
    """Test any calibrated profile can calculate set-position stop delays."""
    instance = _coordinator(hass)
    instance.calibration_profile = {
        "mode": "time",
        "travel_speed": {
            "open": {
                "speed_percent_per_second": 5.0,
            },
            "close": {
                "speed_percent_per_second": 4.0,
            },
        },
    }

    assert instance._calibrated_stop_delay_seconds(20.0, 70.0, "open") == 10.0
    assert instance._calibrated_stop_delay_seconds(70.0, 20.0, "close") == 12.5

    instance.calibration_profile = {
        "travel_speed": {
            "open": {
                "speed_percent_per_second": 5.0,
            }
        }
    }
    assert instance._calibrated_stop_delay_seconds(20.0, 70.0, "open") == 10.0


async def test_time_based_calibration_builds_full_travel_profile(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test calibration can fall back to timing when encoder data is missing."""
    instance = _coordinator(hass)
    actions: list[str] = []
    status_samples = [
        make_status(state="closed", position=0.0, current_position=None, closed_position=None, open_position=None),
    ]
    for _attempt in range(3):
        status_samples.extend(
            [
                make_status(state="closed", position=0.0, current_position=None, closed_position=None, open_position=None),
                make_status(state="opening", position=None, current_position=None, closed_position=None, open_position=None),
                make_status(state="open", position=100.0, current_position=None, closed_position=None, open_position=None),
                make_status(state="open", position=100.0, current_position=None, closed_position=None, open_position=None),
                make_status(state="closing", position=None, current_position=None, closed_position=None, open_position=None),
                make_status(state="closed", position=0.0, current_position=None, closed_position=None, open_position=None),
            ]
        )
    statuses = iter(status_samples)
    clock = count(0)

    async def fake_sleep(_delay: float) -> None:
        return None

    async def fake_read_motion_status() -> Any:
        return next(statuses)

    async def fake_send_action(action: str, **_kwargs: Any) -> None:
        actions.append(action)

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: next(clock))
    instance._async_read_motion_status = fake_read_motion_status
    instance._async_send_action = fake_send_action

    profile = await instance._async_build_time_position_calibration(
        datetime.now(coordinator_module.UTC),
        make_status(state="closed", position=0.0, current_position=None, closed_position=None, open_position=None),
    )

    assert profile["mode"] == "time"
    assert profile["version"] == 7
    assert actions == ["open", "close", "open", "close", "open", "close"]
    assert profile["travel_speed"]["open"]["mode"] == "time"
    assert profile["travel_speed"]["open"]["selection_strategy"] == "median_duration"
    assert profile["travel_speed"]["open"]["measurement_count"] == 3
    assert len(profile["travel_speed"]["open"]["samples"]) == 3
    assert profile["travel_speed"]["open"]["speed_percent_per_second"] > 0
    assert profile["travel_speed"]["close"]["selection_strategy"] == "median_duration"
    assert profile["travel_speed"]["close"]["measurement_count"] == 3
    assert len(profile["travel_speed"]["close"]["samples"]) == 3
    assert profile["travel_speed"]["close"]["speed_percent_per_second"] > 0


def test_time_calibration_selects_median_duration_sample(hass: HomeAssistant) -> None:
    """Test time calibration selects the median full-travel duration."""
    instance = _coordinator(hass)
    selected = instance._select_time_travel_sample(
        "open",
        [
            {"attempt": 1, "duration_ms": 20000, "speed_percent_per_second": 5.0},
            {"attempt": 2, "duration_ms": 17000, "speed_percent_per_second": 5.88},
            {"attempt": 3, "duration_ms": 23000, "speed_percent_per_second": 4.35},
        ],
    )

    assert selected["attempt"] == 1
    assert selected["duration_ms"] == 20000
    assert selected["selected_attempt"] == 1
    assert selected["measurement_count"] == 3
    assert selected["duration_samples_ms"] == [20000, 17000, 23000]


async def test_time_full_travel_accepts_plausible_stopped_endpoint(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test time calibration can accept CU_WIFI stopped-at-endpoint reports."""
    instance = _coordinator(hass)
    actions: list[str] = []
    now = 0.0
    reads = 0

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        now += delay

    def fake_monotonic() -> float:
        return now

    async def fake_read_motion_status() -> Any:
        nonlocal reads
        reads += 1
        if reads == 1:
            return make_status(
                state="open",
                position=100.0,
                current_position=None,
                closed_position=None,
                open_position=None,
            )
        if now < 20.0:
            return make_status(
                state="closing",
                position=None,
                current_position=None,
                closed_position=None,
                open_position=None,
            )
        return make_status(
            state="stopped",
            position=None,
            current_position=None,
            closed_position=None,
            open_position=None,
        )

    async def fake_send_action(action: str, **_kwargs: Any) -> None:
        actions.append(action)

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(coordinator_module.time, "monotonic", fake_monotonic)
    instance._async_read_motion_status = fake_read_motion_status
    instance._async_send_action = fake_send_action

    result = await instance._async_measure_full_travel_time("close", expected_duration_ms=20000)

    assert actions == ["close"]
    assert result["end_state"] == "stopped"
    assert result["endpoint_inferred_from_stopped"] is True
    assert result["stopped_duration_ratio"] >= coordinator_module.CALIBRATION_STOPPED_ENDPOINT_MIN_DURATION_RATIO


async def test_time_full_travel_rejects_early_stopped_endpoint(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test time calibration still rejects early stopped reports."""
    instance = _coordinator(hass)
    now = 0.0
    reads = 0

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        now += delay

    def fake_monotonic() -> float:
        return now

    async def fake_read_motion_status() -> Any:
        nonlocal reads
        reads += 1
        if reads == 1:
            return make_status(
                state="open",
                position=100.0,
                current_position=None,
                closed_position=None,
                open_position=None,
            )
        if now < 5.0:
            return make_status(
                state="closing",
                position=None,
                current_position=None,
                closed_position=None,
                open_position=None,
            )
        return make_status(
            state="stopped",
            position=None,
            current_position=None,
            closed_position=None,
            open_position=None,
        )

    async def fake_send_action(_action: str, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(coordinator_module.time, "monotonic", fake_monotonic)
    instance._async_read_motion_status = fake_read_motion_status
    instance._async_send_action = fake_send_action

    with pytest.raises(HomeAssistantError, match="Position calibration stopped during full close"):
        await instance._async_measure_full_travel_time("close", expected_duration_ms=20000)


async def test_encoder_move_to_end_accepts_endpoint_after_stopped_confirmation(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test encoder endpoint movement tolerates a delayed endpoint report."""
    instance = _coordinator(hass)
    actions: list[str] = []
    now = 0.0
    reads = 0

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        now += delay

    def fake_monotonic() -> float:
        return now

    async def fake_read_motion_status() -> Any:
        nonlocal reads
        reads += 1
        if reads == 1:
            return make_status(
                state="stopped",
                position=53.9,
                current_position=2163,
                closed_position=0,
                open_position=4016,
            )
        if reads == 2:
            return make_status(
                state="opening",
                position=60.0,
                current_position=2410,
                closed_position=0,
                open_position=4016,
            )
        if reads == 3:
            return make_status(
                state="stopped",
                position=80.0,
                current_position=3213,
                closed_position=0,
                open_position=4016,
            )
        return make_status(
            state="open",
            position=100.0,
            current_position=4016,
            closed_position=0,
            open_position=4016,
        )

    async def fake_send_action(action: str, **_kwargs: Any) -> None:
        actions.append(action)

    monkeypatch.setattr(calibration_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(calibration_module.time, "monotonic", fake_monotonic)
    instance._async_read_motion_status = fake_read_motion_status
    instance._async_send_action = fake_send_action

    result = await instance._async_move_to_end("open")

    assert actions == ["open"]
    assert result.state == "open"
    assert [event["message"] for event in instance._calibration_events] == [
        "Moving to open endpoint",
        "open endpoint reported stopped before endpoint confirmation",
        "Reached open endpoint after stopped confirmation",
    ]
    assert instance._calibration_events[1]["details"]["current_raw"] == 3213


async def test_encoder_move_to_end_rejects_stopped_before_endpoint(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test encoder endpoint movement still rejects real mid-travel stops."""
    instance = _coordinator(hass)
    now = 0.0
    reads = 0

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        now += delay

    def fake_monotonic() -> float:
        return now

    async def fake_read_motion_status() -> Any:
        nonlocal reads
        reads += 1
        if reads == 1:
            return make_status(
                state="stopped",
                position=53.9,
                current_position=2163,
                closed_position=0,
                open_position=4016,
            )
        if reads == 2:
            return make_status(
                state="opening",
                position=60.0,
                current_position=2410,
                closed_position=0,
                open_position=4016,
            )
        return make_status(
            state="stopped",
            position=70.0,
            current_position=2811,
            closed_position=0,
            open_position=4016,
        )

    async def fake_send_action(_action: str, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(calibration_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(calibration_module.time, "monotonic", fake_monotonic)
    instance._async_read_motion_status = fake_read_motion_status
    instance._async_send_action = fake_send_action

    with pytest.raises(
        HomeAssistantError,
        match="Position calibration stopped before reaching open endpoint",
    ):
        await instance._async_move_to_end("open")

    assert [event["message"] for event in instance._calibration_events] == [
        "Moving to open endpoint",
        "open endpoint reported stopped before endpoint confirmation",
    ]
    assert instance._calibration_events[1]["details"]["current_percent"] == 70.0


async def test_timed_set_position_ignores_stale_position_until_delay(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test time-calibrated set-position does not stop on stale endpoint position."""
    instance = _coordinator(hass)
    actions: list[str] = []
    reads = 0
    clock = count(0)

    async def fake_sleep(_delay: float) -> None:
        return None

    async def fake_read_motion_status() -> Any:
        nonlocal reads
        reads += 1
        return make_status(
            state="opening",
            position=100.0,
            current_position=None,
            closed_position=None,
            open_position=None,
        )

    async def fake_send_action(action: str, **_kwargs: Any) -> None:
        actions.append(action)

    monkeypatch.setattr(coordinator_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: next(clock))
    instance._async_read_motion_status = fake_read_motion_status
    instance._async_send_action = fake_send_action

    await instance._async_stop_at_position(50, "open", stop_delay_seconds=2.0)

    assert actions == ["stop"]
    assert reads == 1


@pytest.mark.parametrize("reported_state", ["stopped", "open", "closed", None])
async def test_timed_set_position_stops_even_if_status_is_stale(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    reported_state: str | None,
) -> None:
    """Test the hard stop timer is not cancelled by a stale terminal state."""
    instance = _coordinator(hass)
    actions: list[str] = []
    clock = 0.0

    async def fake_sleep(delay: float) -> None:
        nonlocal clock
        clock += delay

    async def fake_read_motion_status() -> Any:
        return make_status(
            state=reported_state,
            position=None,
            current_position=None,
            closed_position=None,
            open_position=None,
        )

    async def fake_send_action(action: str, **_kwargs: Any) -> None:
        actions.append(action)

    monkeypatch.setattr(position_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(position_module.time, "monotonic", lambda: clock)
    instance._async_read_motion_status = fake_read_motion_status
    instance._async_send_action = fake_send_action

    await instance._async_stop_at_position(50, "open", stop_delay_seconds=2.0)

    assert actions == ["stop"]
    assert clock == pytest.approx(2.0)


async def test_timed_set_position_rebases_deadline_from_live_position(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test calibrated timing is corrected by plausible live position updates."""
    instance = _coordinator(hass)
    actions: list[str] = []
    clock = 0.0
    reads = 0
    instance.calibration_profile = {
        "travel_speed": {
            "open": {
                "speed_percent_per_second": 10.0,
            }
        }
    }

    async def fake_sleep(delay: float) -> None:
        nonlocal clock
        clock += delay

    async def fake_read_motion_status() -> Any:
        nonlocal reads
        reads += 1
        return make_status(
            state="opening",
            position=10.0,
            current_position=None,
            closed_position=None,
            open_position=None,
        )

    async def fake_send_action(action: str, **_kwargs: Any) -> None:
        actions.append(action)

    monkeypatch.setattr(position_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(position_module.time, "monotonic", lambda: clock)
    instance._async_read_motion_status = fake_read_motion_status
    instance._async_send_action = fake_send_action

    await instance._async_stop_at_position(
        80,
        "open",
        stop_delay_seconds=8.0,
        start_position=0.0,
        stop_position=80.0,
    )

    assert actions == ["stop"]
    assert reads == 15
    assert clock == pytest.approx(7.5)


async def test_position_calibration_falls_back_to_time_profile_without_encoder(
    hass: HomeAssistant,
) -> None:
    """Test the main calibration builder uses the non-encoder standardized path."""
    instance = _coordinator(hass)

    async def fake_read_motion_status() -> Any:
        return make_status(
            state="closed",
            position=0.0,
            current_position=None,
            closed_position=None,
            open_position=None,
        )

    async def fake_non_encoder_calibration(
        _started_at: datetime,
        status: Any,
        source: Any,
    ) -> dict[str, Any]:
        assert status.current_position is None
        assert source.mode == "time"
        return {"mode": "time", "travel_speed": {}}

    instance._async_read_motion_status = fake_read_motion_status
    instance._async_build_non_encoder_position_calibration = fake_non_encoder_calibration

    profile = await instance._async_build_position_calibration()

    assert profile["mode"] == "time"


async def test_standardized_calibration_promotes_live_percent_to_target_sequence(
    hass: HomeAssistant,
) -> None:
    """Test live-percent devices get the same target calibration sequence."""
    instance = _coordinator(hass)
    start_status = make_status(
        state="closed",
        position=0.0,
        current_position=None,
        closed_position=None,
        open_position=None,
    )
    source = instance._calibration_position_source_for_status(start_status)
    measured_actions: list[str] = []
    calibrated_targets: list[tuple[str, int]] = []

    async def fake_move(action: str, _source: Any) -> Any:
        return make_status(
            state="open" if action == "open" else "closed",
            position=100.0 if action == "open" else 0.0,
            current_position=None,
            closed_position=None,
            open_position=None,
        )

    async def fake_measure(action: str, source_arg: Any, **_kwargs: Any) -> dict[str, Any]:
        source_arg.mode = "live_percent"
        source_arg.observed_values.update({0.0, 10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0})
        source_arg.monotonic_transitions = 10
        measured_actions.append(action)
        return {
            "action": action,
            "mode": source_arg.mode,
            "start_percent": 0.0 if action == "open" else 100.0,
            "end_percent": 100.0 if action == "open" else 0.0,
            "duration_ms": 20000,
            "distance_percent": 100.0,
            "speed_percent_per_second": 5.0,
        }

    async def fake_calibrate(target: int, action: str, _endpoint_action: str, source_arg: Any) -> dict[str, Any]:
        calibrated_targets.append((action, target))
        return {
            "action": action,
            "mode": source_arg.mode,
            "valid": True,
            "failure_reason": None,
            "target_percent": target,
            "corrected_stop_percent": float(target),
            "final_percent": float(target),
            "error_percent": 0.0,
            "stop_command_latency_ms": 20,
            "move_duration_ms": 1000,
            "successful": True,
            "successful_attempts": 2,
            "stability_attempts": 2,
            "attempts_used": 2,
            "selection_strategy": "stable_window",
            "selected_attempt": 2,
            "selected_attempts": [1, 2],
            "selected_window_avg_abs_error_percent": 0.0,
            "selected_abs_error_percent": 0.0,
            "ignored_outlier_attempts": [],
            "ignored_invalid_attempts": [],
            "outlier_error_percent": 15.0,
            "attempts": [],
        }

    instance._async_move_to_end_with_position_source = fake_move
    instance._async_measure_full_travel_with_position_source = fake_measure
    instance._async_calibrate_target_from_endpoint_with_position_source = fake_calibrate

    profile = await instance._async_build_non_encoder_position_calibration(
        datetime.now(coordinator_module.UTC),
        start_status,
        source,
    )

    assert profile["mode"] == "live_percent"
    assert measured_actions == ["open", "close"]
    assert calibrated_targets == [
        ("open", 20),
        ("open", 40),
        ("open", 60),
        ("open", 80),
        ("close", 80),
        ("close", 60),
        ("close", 40),
        ("close", 20),
    ]
    assert profile["targets"] == [20, 40, 60, 80]
    assert len(profile["samples"]["open"]) == 4
    assert len(profile["samples"]["close"]) == 4


async def test_load_calibration_handles_empty_stored_profile(
    hass: HomeAssistant,
) -> None:
    """Test loading with no stored calibration."""
    instance = _coordinator(hass)
    instance._calibration_store = FakeStore()

    await instance.async_load_calibration()

    assert instance.calibration_profile is None
    assert instance.calibration_report is None
    assert instance.calibration_state == coordinator_module.CALIBRATION_STATE_NOT_CALIBRATED
    assert instance.calibration_last_error is None


async def test_calibration_cancellation_records_reason_and_final_outcome(
    hass: HomeAssistant,
) -> None:
    """Test cancellation produces a useful report instead of a generic error."""
    instance = _coordinator(hass)
    started = calibration_module.asyncio.Event()
    never_finishes = calibration_module.asyncio.Event()
    logged: list[tuple[dict[str, Any], str]] = []

    async def fake_build_position_calibration() -> dict[str, Any]:
        started.set()
        await never_finishes.wait()
        raise AssertionError("unreachable")

    instance._async_build_position_calibration = fake_build_position_calibration
    instance._log_calibration_report = lambda report, reason: logged.append((report, reason))

    await instance.async_start_position_calibration()
    await started.wait()
    await instance._async_cancel_calibration(reason="reconnect", stop=False)

    assert instance.calibration_state == calibration_module.CALIBRATION_STATE_CANCELLED
    assert instance.calibration_last_error == "cancelled: reconnect"
    assert instance.calibration_cancel_reason == "reconnect"
    assert instance.calibration_cancel_stop_requested is False
    assert instance.calibration_cancel_stop_sent is False
    assert instance.calibration_report["events"][-1]["details"] == {
        "cancellation_reason": "reconnect",
        "stop_requested": False,
        "stop_sent": False,
        "stop_error": None,
    }
    assert logged[-1][1] == "cancelled (reconnect)"


async def test_load_calibration_builds_report_from_stored_profile(
    hass: HomeAssistant,
) -> None:
    """Test loading a stored calibration profile."""
    profile = _calibration_profile()
    instance = _coordinator(hass)
    instance._calibration_store = FakeStore(profile)

    await instance.async_load_calibration()

    assert instance.calibration_profile is not profile
    assert instance.calibration_profile["mode"] == "encoder"
    assert instance._calibration_store.saved == instance.calibration_profile
    assert instance.calibration_state == coordinator_module.CALIBRATION_STATE_CALIBRATED
    assert instance.calibration_report["point_count"] == 2
    assert instance.calibration_updated_at.isoformat() == profile["updated_at"]


async def test_load_calibration_keeps_version_seven_time_profile(
    hass: HomeAssistant,
) -> None:
    """A live-source fallback profile remains usable after a restart."""
    profile = {
        "version": 7,
        "mode": "time",
        "updated_at": "2026-09-28T10:00:00+00:00",
        "targets": [],
        "bounds": {"mode": "time", "full_travel_attempts": 3},
        "travel_speed": {
            "open": {"mode": "time", "speed_percent_per_second": 2.0},
            "close": {"mode": "time", "speed_percent_per_second": 2.0},
        },
        "samples": {"open": [], "close": []},
        "events": [],
    }
    instance = _coordinator(hass)
    instance._calibration_store = FakeStore(profile)

    await instance.async_load_calibration()

    assert instance.calibration_state == coordinator_module.CALIBRATION_STATE_CALIBRATED
    assert instance.calibration_profile is profile
    assert instance.calibration_last_error is None
    assert instance._calibration_store.saved is None


async def test_load_calibration_records_storage_error(
    hass: HomeAssistant,
) -> None:
    """Test stored calibration load error handling."""
    instance = _coordinator(hass)
    instance._calibration_store = FakeStore(error=ValueError("bad json"))

    await instance.async_load_calibration()

    assert instance.calibration_profile is None
    assert instance.calibration_state == coordinator_module.CALIBRATION_STATE_NOT_CALIBRATED
    assert "bad json" in instance.calibration_last_error


def _sample(
    *,
    target_percent: int,
    error_percent: float,
    successful: bool = True,
    valid: bool = True,
) -> dict[str, Any]:
    """Build one calibration sample."""
    return {
        "action": "open",
        "endpoint_action": "close",
        "valid": valid,
        "failure_reason": None if valid else "settle_timeout",
        "attempt": 2,
        "target_percent": target_percent,
        "start_raw": 0,
        "start_percent": 0.0,
        "target_raw": target_percent * 10,
        "requested_stop_raw": target_percent * 10,
        "requested_stop_percent": float(target_percent),
        "stop_command_raw": target_percent * 10,
        "stop_command_percent": float(target_percent),
        "corrected_stop_raw": target_percent * 10 - 5,
        "corrected_stop_percent": float(target_percent) - 0.5,
        "final_raw": target_percent * 10 + round(error_percent * 10),
        "final_percent": target_percent + error_percent,
        "error_raw": round(error_percent * 10),
        "error_percent": error_percent,
        "move_duration_ms": 1200,
        "speed_raw_per_second": 100.0,
        "stop_command_latency_ms": 20,
        "successful": successful,
        "successful_attempts": 2 if successful else 0,
        "stability_attempts": 2,
        "attempts_used": 3,
        "selection_strategy": "stable_window" if successful else "best_attempt",
        "selected_attempt": 2,
        "selected_attempts": [1, 2],
        "selected_window_avg_abs_error_percent": abs(error_percent),
        "selected_abs_error_percent": abs(error_percent),
        "ignored_outlier_attempts": [],
        "ignored_invalid_attempts": [] if valid else [1],
        "outlier_error_percent": 15.0,
        "attempts": [
            {
                "attempt": 1,
                "valid": valid,
                "failure_reason": None if valid else "settle_timeout",
                "requested_stop_percent": float(target_percent),
                "stop_command_percent": float(target_percent),
                "final_percent": target_percent + error_percent,
                "error_percent": error_percent,
                "move_duration_ms": 1200,
                "stop_command_latency_ms": 20,
                "speed_raw_per_second": 100.0,
            }
        ],
    }


def _calibration_profile() -> dict[str, Any]:
    """Build a stored calibration profile."""
    return {
        "version": 5,
        "created_at": "2026-05-28T10:00:00+00:00",
        "updated_at": "2026-05-28T10:05:00+00:00",
        "poll_seconds": 0.5,
        "settle_seconds": 2.0,
        "command_pause_seconds": 0.5,
        "max_attempts": 5,
        "stability_attempts": 2,
        "target_tolerance_percent": 2.0,
        "targets": [20, 40],
        "bounds": {"initial_closed_raw": 0, "initial_open_raw": 1000},
        "travel_speed": {
            "open": {
                "action": "open",
                "start_percent": 0.0,
                "end_percent": 100.0,
                "duration_ms": 25000,
                "speed_percent_per_second": 4.0,
            },
            "close": {
                "action": "close",
                "start_percent": 100.0,
                "end_percent": 0.0,
                "duration_ms": 20000,
                "speed_percent_per_second": 5.0,
            },
        },
        "samples": {
            "open": [_sample(target_percent=20, error_percent=0.4)],
            "close": [_sample(target_percent=40, error_percent=-0.8)],
        },
        "events": [
            {
                "index": 1,
                "timestamp": "2026-05-28T10:00:00+00:00",
                "stage": "run",
                "message": "started",
                "details": {"target": 20},
            }
        ],
    }


def test_calibration_report_summary_attributes_and_formatting(
    hass: HomeAssistant,
) -> None:
    """Test calibration report generation."""
    instance = _coordinator(hass)
    instance.calibration_state = coordinator_module.CALIBRATION_STATE_CALIBRATED

    report = instance._build_calibration_report(_calibration_profile())
    instance.calibration_report = report

    assert report["quality"] == "good"
    assert report["point_count"] == 2
    assert report["successful_points"] == 2
    assert report["max_abs_error_percent"] == 0.8
    assert instance.calibration_quality == "good"
    assert instance.calibration_report_summary.startswith("good: 2/2")

    attrs = instance.calibration_report_attributes
    assert attrs["quality"] == "good"
    assert attrs["point_count"] == 2
    assert attrs["event_count"] == 1
    assert attrs["travel_speed"]["open"]["speed_percent_per_second"] == 4.0
    assert attrs["points"][0]["target_percent"] == 20

    formatted = instance._format_calibration_report(report)
    assert "Nice position calibration report" in formatted
    assert "Full-travel speed:" in formatted
    assert "Calibration points:" in formatted
    assert "Event log:" in formatted


def test_time_calibration_report_summary_attributes_and_formatting(
    hass: HomeAssistant,
) -> None:
    """Test report generation for time-based calibration profiles."""
    instance = _coordinator(hass)
    instance.calibration_state = coordinator_module.CALIBRATION_STATE_CALIBRATED
    profile = {
        "version": 6,
        "mode": "time",
        "updated_at": "2026-07-08T10:05:00+00:00",
        "poll_seconds": 0.5,
        "settle_seconds": 2.0,
        "command_pause_seconds": 0.5,
        "max_attempts": 1,
        "stability_attempts": 1,
        "target_tolerance_percent": 2.0,
        "bounds": {"mode": "time"},
        "travel_speed": {
            "open": {
                "mode": "time",
                "speed_percent_per_second": 4.0,
                "duration_ms": 25000,
                "start_percent": 0.0,
                "end_percent": 100.0,
                "measurement_count": 3,
                "selected_attempt": 2,
                "duration_samples_ms": [26000, 25000, 27000],
            },
            "close": {
                "mode": "time",
                "speed_percent_per_second": 5.0,
                "duration_ms": 20000,
                "start_percent": 100.0,
                "end_percent": 0.0,
                "measurement_count": 3,
                "selected_attempt": 1,
                "duration_samples_ms": [20000, 21000, 19000],
            },
        },
        "samples": {"open": [], "close": []},
        "events": [],
    }

    report = instance._build_calibration_report(profile)
    instance.calibration_report = report

    assert report["quality"] == "time_based"
    assert report["profile_mode"] == "time"
    assert report["point_count"] == 0
    assert instance.calibration_report_summary.startswith("time_based:")
    assert "samples open=3 close=3" in instance.calibration_report_summary

    attrs = instance.calibration_report_attributes
    assert attrs["profile_mode"] == "time"
    assert attrs["travel_speed"]["close"]["speed_percent_per_second"] == 5.0
    assert attrs["travel_speed"]["close"]["measurement_count"] == 3

    formatted = instance._format_calibration_report(report)
    assert "Profile mode: time" in formatted
    assert "Full-travel speed:" in formatted
    assert "measurements=3 selected_attempt=2 duration_samples=[26000, 25000, 27000]" in formatted


def test_live_calibration_report_and_event_recording(
    hass: HomeAssistant,
) -> None:
    """Test live calibration event handling."""
    instance = _coordinator(hass)
    instance.calibration_state = coordinator_module.CALIBRATION_STATE_RUNNING

    instance._add_calibration_event("run", "Calibration started", target=20)

    assert len(instance._calibration_events) == 1
    assert instance.calibration_report["state"] == coordinator_module.CALIBRATION_STATE_RUNNING
    assert instance.calibration_report["summary"] == "Calibration started"
    assert instance.calibration_report_attributes["last_events"][0]["message"] == "Calibration started"


def test_select_calibration_sample_prefers_stable_window() -> None:
    """Test calibration sample selection."""
    attempts = [
        {"attempt": 1, "valid": True, "error_percent": 6.0},
        {"attempt": 2, "valid": True, "error_percent": 0.8},
        {"attempt": 3, "valid": True, "error_percent": -0.4},
        {"attempt": 4, "valid": False, "error_percent": 0.0},
    ]

    selected = NiceBidiDataUpdateCoordinator._select_calibration_sample(attempts)

    assert selected["strategy"] == "stable_window"
    assert selected["selected_attempt"] == 3
    assert selected["selected_attempts"] == [2, 3]
    assert selected["ignored_invalid_attempts"] == [4]


async def test_failed_poll_closes_client_off_the_event_loop(
    hass: HomeAssistant,
) -> None:
    """Closing waits for the session lock, so it must not block the loop."""
    import threading

    instance = _coordinator(hass)
    client = FakeClient()
    client.read_status_error = NiceBidiConnectionError("offline")
    close_threads: list[threading.Thread] = []
    client.close = lambda: close_threads.append(threading.current_thread())
    instance.client = client

    with pytest.raises(UpdateFailed):
        await instance._async_update_data()

    assert close_threads
    assert close_threads[0] is not threading.main_thread()


async def _stale_flags(instance, totals, **status_values) -> list[bool | None]:
    flags = []
    for total in totals:
        instance.client.read_status_result = make_status(
            total_maneuver_count=total, **status_values
        )
        instance._extended_status_next_refresh_monotonic = 0.0
        flags.append((await instance._async_update_data()).last_maneuvers_stale)
    return flags


async def test_healthy_all_ok_maneuver_log_is_not_stale(hass: HomeAssistant) -> None:
    """A healthy gate keeps an ok x8 log while 04/B3 grows (10 -> 11 -> 12)."""
    instance = _coordinator(hass)
    instance.client = FakeClient()
    assert await _stale_flags(instance, (10, 11, 12)) == [False, False, False]


async def test_all_ok_maneuver_log_is_stale_after_abnormal_event(hass: HomeAssistant) -> None:
    instance = _coordinator(hass)
    instance.client = FakeClient()
    assert await _stale_flags(instance, (10,)) == [False]
    instance.abnormal_stop_count += 1
    assert await _stale_flags(instance, (11, 12)) == [False, True]


async def test_stale_maneuver_log_is_flagged_from_total_count(hass: HomeAssistant) -> None:
    """A 04/DA log with a failure that stays unchanged while 04/B3 grows is stale."""
    instance = _coordinator(hass)
    client = FakeClient()
    instance.client = client
    bad = ("ok",) * 7 + ("obstacle_detected",)
    assert await _stale_flags(instance, (7, 8, 9, 10), last_maneuvers=bad) == [
        False,
        False,
        True,
        True,
    ]

    # a changed log starts a new baseline
    other = ("ok",) * 6 + ("obstacle_detected",) + ("ok",)
    assert await _stale_flags(instance, (11, 12), last_maneuvers=other) == [False, False]

    # core polls reuse the cached flag
    client.read_status_result = make_status(
        last_maneuvers=None, total_maneuver_count=None
    )
    assert (await instance._async_update_data()).last_maneuvers_stale is False


async def test_startup_obstacle_is_seeded_by_one_nhk_status_read(hass: HomeAssistant) -> None:
    """A DMP-polled device gets an obstacle value without waiting for an event."""
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_info_result = make_device_info(nhk_status=True)
    client.read_status_result = make_status(obstacle=None)
    client.read_nhk_status_result = make_status(obstacle=False)
    instance.client = client

    first = await instance._async_update_data()
    assert first.obstacle is False
    assert first.registers["NHK/Obstruct"] == "false"
    assert (await instance._async_update_data()).obstacle is False
    assert client.nhk_status_reads == 1


async def _seed_coordinator(hass: HomeAssistant, **client_values):
    instance = _coordinator(hass)
    client = FakeClient()
    client.read_info_result = make_device_info(nhk_status=True)
    client.read_status_result = make_status(obstacle=None)
    client.read_nhk_status_result = make_status(obstacle=False)
    for name, value in client_values.items():
        setattr(client, name, value)
    instance.client = client
    return instance, client


async def test_preempted_obstacle_seed_is_retried_on_the_next_poll(
    hass: HomeAssistant,
) -> None:
    instance, client = await _seed_coordinator(
        hass, read_nhk_status_error=NiceReadPreemptedError("command pending")
    )
    assert (await instance._async_update_data()).obstacle is None
    assert instance.nhk_obstacle_seed == "preempted"
    client.read_nhk_status_error = None
    assert (await instance._async_update_data()).obstacle is False
    assert instance.nhk_obstacle_seed == "seeded_false"
    assert client.nhk_status_reads == 2


async def test_obstacle_seed_outcome_is_recorded(hass: HomeAssistant) -> None:
    instance, _ = await _seed_coordinator(
        hass, read_nhk_status_result=make_status(obstacle=None)
    )
    await instance._async_update_data()
    assert instance.nhk_obstacle_seed == "no_value"

    instance, client = await _seed_coordinator(
        hass, read_nhk_status_error=NiceBidiConnectionError("offline")
    )
    await instance._async_update_data()
    assert instance.nhk_obstacle_seed == "error:NiceBidiConnectionError"
    await instance._async_update_data()
    assert client.nhk_status_reads == 1  # errors consume the attempt

    instance, _ = await _seed_coordinator(
        hass, read_nhk_status_result=make_status(obstacle=True)
    )
    await instance._async_update_data()
    assert instance.nhk_obstacle_seed == "seeded_true"


async def test_obstacle_seed_not_advertised(hass: HomeAssistant) -> None:
    instance, _ = await _seed_coordinator(hass)
    await instance._async_update_data()
    instance.capabilities = replace(instance.capabilities, obstruction=False)
    instance._nhk_obstacle_probed = False
    instance.nhk_obstacle_seed = None
    await instance._async_update_data()
    assert instance.nhk_obstacle_seed == "not_advertised"


LIMIT_TEST_INFO = DmpInfo(4, 0, 0x13, 1, minimum=0, maximum=0xFFFFFFFF, step=1)
LIMIT_TEST_FORMAT = limit_format(LIMIT_TEST_INFO)


def _install_limit_format(instance):
    instance.parameters.record_info(instance.parameters.address(4, 0x18), LIMIT_TEST_INFO)


def _verified_limit_status(**kwargs):
    status = make_status(**kwargs)
    return replace(status, registers=dict(status.registers) | {LIMIT_FORMAT_KEY: LIMIT_TEST_FORMAT})


def _baseline(value):
    return {"open_position": value, "format": LIMIT_TEST_FORMAT}


async def test_controller_limit_drop_raises_and_clears_repair_issue(
    hass: HomeAssistant,
) -> None:
    """A sharp open-position drop is flagged; position is not touched."""
    from homeassistant.helpers import issue_registry as ir

    instance = _coordinator(hass)
    _install_limit_format(instance)
    client = FakeClient()
    instance.client = client
    issue_id = f"controller_limits_changed_{instance.config_entry.entry_id}"
    registry = ir.async_get(hass)

    async def poll(open_position: int, current: int = 5000):
        client.read_status_result = _verified_limit_status(
            open_position=open_position, current_position=current, position=77.0
        )
        return await instance._async_update_data()

    await poll(5263)
    assert instance.controller_limits_changed is None

    result = await poll(66, current=66)
    assert result.open_position == 66
    assert result.position == 77.0  # this code does not rewrite the position
    assert instance.controller_limits_changed == {
        "previous_open_position": 5263,
        "open_position": 66,
    }
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"previous": "5263", "current": "66"}

    await poll(66)  # still flagged, baseline kept
    assert instance.controller_limits_changed is not None

    await poll(5247)
    assert instance.controller_limits_changed is None
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    # 2026-11-14: 5239 -> 3018 (-42 %) must be flagged; normal drift (-5 %) must not
    await poll(5024)
    assert instance.controller_limits_changed is None
    await poll(3018)
    assert instance.controller_limits_changed == {
        "previous_open_position": 5024,
        "open_position": 3018,
    }

    # 2026-12-10 (#87): 6162 -> 4694 (-24 %) while the gate kept opening must be flagged
    await poll(6162)
    assert instance.controller_limits_changed is None
    await poll(4694)
    assert instance.controller_limits_changed == {
        "previous_open_position": 6162,
        "open_position": 4694,
    }
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_placeholders == {"previous": "6162", "current": "4694"}


async def test_controller_limit_drop_is_one_abnormal_event_with_a_scan(
    hass: HomeAssistant,
) -> None:
    """Cycle 4: 04/18 5114 -> 39 fires one bus event and one scan request."""
    events = async_capture_events(hass, "nice_bidiwifi_abnormal_stop")
    instance = _coordinator(hass)
    _install_limit_format(instance)
    client = FakeClient()
    instance.client = client

    async def poll(open_position: int) -> None:
        client.read_status_result = _verified_limit_status(state="open", open_position=open_position)
        instance.async_set_updated_data(await instance._async_update_data())

    scans = []

    async def fake_refresh() -> None:
        scans.append(True)

    instance.async_refresh = fake_refresh
    await poll(5114)
    assert events == []
    instance._extended_status_next_refresh_monotonic = 1e9
    await poll(39)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [e.data["reason"] for e in events] == ["controller_limits_changed"]
    assert events[0].data["previous_open_position"] == 5114
    assert events[0].data["open_position"] == 39
    assert instance.abnormal_stop_count == 1
    assert scans == [True]
    assert instance._extended_status_next_refresh_monotonic == 0.0

    await poll(39)
    await hass.async_block_till_done()
    assert len(events) == 1
    assert instance.abnormal_stop_count == 1
    await instance.async_shutdown()


async def test_small_open_position_change_is_not_flagged(hass: HomeAssistant) -> None:
    instance = _coordinator(hass)
    _install_limit_format(instance)
    client = FakeClient()
    instance.client = client
    # 6217 -> 6005 (-3.4 %) is the largest normal step seen on a NewRobus
    for open_position in (5247, 5263, 6217, 6005):
        client.read_status_result = _verified_limit_status(open_position=open_position)
        await instance._async_update_data()
        assert instance.controller_limits_changed is None


LIMITS_KEY = f"{DOMAIN}.controller_limits.entry-1"
LIMITS_ISSUE = "controller_limits_changed_entry-1"


def _stored_limits(hass_storage, value: int) -> None:
    hass_storage[LIMITS_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": LIMITS_KEY,
        "data": _baseline(value),
    }


async def _limits_coordinator(hass: HomeAssistant) -> NiceBidiDataUpdateCoordinator:
    """Build a coordinator the way setup does: baseline loaded before the first poll."""
    instance = _coordinator(hass)
    _install_limit_format(instance)
    instance.client = FakeClient()
    instance.async_refresh = AsyncMock()
    await instance.async_load_limits_baseline()
    return instance


async def _limits_poll(instance, open_position: int) -> None:
    instance.client.read_status_result = _verified_limit_status(
        state="open", open_position=open_position
    )
    # the real refresh stores the result; a drop with data present is a live one
    instance.async_set_updated_data(await instance._async_update_data())


def _issue(hass: HomeAssistant):
    from homeassistant.helpers import issue_registry as ir

    return ir.async_get(hass).async_get_issue(DOMAIN, LIMITS_ISSUE)


async def test_restart_with_known_drop_creates_repair_without_a_new_event(
    hass: HomeAssistant, hass_storage
) -> None:
    events = async_capture_events(hass, "nice_bidiwifi_abnormal_stop")
    _stored_limits(hass_storage, 5114)
    instance = await _limits_coordinator(hass)
    await _limits_poll(instance, 39)
    await hass.async_block_till_done()
    assert instance.controller_limits_changed == {
        "previous_open_position": 5114,
        "open_position": 39,
    }
    assert _issue(hass) is not None
    assert events == []
    assert instance.abnormal_stop_count == 0
    await instance.async_shutdown()


async def test_drop_during_normal_running_creates_repair_and_one_event(
    hass: HomeAssistant, hass_storage
) -> None:
    events = async_capture_events(hass, "nice_bidiwifi_abnormal_stop")
    instance = await _limits_coordinator(hass)
    await _limits_poll(instance, 5114)
    await _limits_poll(instance, 39)
    await _limits_poll(instance, 39)
    await hass.async_block_till_done()
    assert _issue(hass) is not None
    assert [e.data["reason"] for e in events] == ["controller_limits_changed"]
    await instance.async_shutdown()


async def test_reload_after_recovery_leaves_no_repair(
    hass: HomeAssistant, hass_storage
) -> None:
    _stored_limits(hass_storage, 5114)
    instance = await _limits_coordinator(hass)
    await _limits_poll(instance, 39)
    assert _issue(hass) is not None
    await instance.async_shutdown()
    assert _issue(hass) is None

    instance = await _limits_coordinator(hass)
    await _limits_poll(instance, 5100)
    assert _issue(hass) is None
    assert instance.controller_limits_changed is None
    await instance.async_shutdown()


async def test_baseline_is_saved_only_when_it_changes(
    hass: HomeAssistant, hass_storage
) -> None:
    _stored_limits(hass_storage, 5114)
    instance = await _limits_coordinator(hass)
    instance._limits_store.async_save = AsyncMock()
    await _limits_poll(instance, 5114)  # same as stored: no save
    await _limits_poll(instance, 5024)
    await _limits_poll(instance, 5024)
    await hass.async_block_till_done()
    instance._limits_store.async_save.assert_awaited_once_with(_baseline(5024))
    assert instance._last_open_position == 5024
    await instance.async_shutdown()


async def test_first_value_without_stored_data_is_saved(
    hass: HomeAssistant, hass_storage
) -> None:
    instance = await _limits_coordinator(hass)
    await _limits_poll(instance, 39)
    await hass.async_block_till_done()
    assert instance.controller_limits_changed is None
    assert hass_storage[LIMITS_KEY]["data"] == _baseline(39)
    await instance.async_shutdown()


async def test_fix_flow_accepts_the_new_limits(
    hass: HomeAssistant, hass_storage
) -> None:
    from homeassistant.components.repairs import ConfirmRepairFlow  # noqa: F401
    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.nice_bidiwifi.repairs import async_create_fix_flow

    _stored_limits(hass_storage, 5114)
    instance = await _limits_coordinator(hass)
    instance.config_entry.runtime_data = instance
    await _limits_poll(instance, 39)
    assert _issue(hass).is_fixable is True

    flow = await async_create_fix_flow(hass, LIMITS_ISSUE, _issue(hass).data)
    flow.hass = hass
    flow.handler = DOMAIN
    flow.issue_id = LIMITS_ISSUE
    form = await flow.async_step_confirm(None)
    assert form["type"] is FlowResultType.FORM
    # the fix flow text carries the explanation, so it needs the issue placeholders
    assert form["description_placeholders"] == {"previous": "5114", "current": "39"}
    result = await flow.async_step_confirm({})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert instance._last_open_position == 39
    assert instance.controller_limits_changed is None
    assert _issue(hass) is None
    assert hass_storage[LIMITS_KEY]["data"] == _baseline(39)
    await instance.async_shutdown()


async def test_fix_flow_aborts_when_the_entry_is_not_loaded(hass: HomeAssistant) -> None:
    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.nice_bidiwifi.repairs import async_create_fix_flow

    flow = await async_create_fix_flow(hass, LIMITS_ISSUE, {"entry_id": "missing"})
    flow.hass = hass
    result = await flow.async_step_confirm({})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_loaded"


async def test_remove_entry_deletes_the_issue_and_stored_baseline(
    hass: HomeAssistant, hass_storage
) -> None:
    from custom_components.nice_bidiwifi import async_remove_entry

    _stored_limits(hass_storage, 5114)
    instance = await _limits_coordinator(hass)
    await _limits_poll(instance, 39)
    assert _issue(hass) is not None

    await async_remove_entry(hass, instance.config_entry)
    assert _issue(hass) is None
    assert LIMITS_KEY not in hass_storage
    await instance.async_shutdown()


STATUS_XML = """<Response id="257" type="STATUS">
<Interface><Date>2026-11-15T21:37:10</Date><Settings><Name>x</Name></Settings>
<Events><LastEvent>225</LastEvent></Events></Interface>
<Devices><Device id="1"><Properties><DoorStatus>open</DoorStatus><Obstruct>0</Obstruct></Properties>
<Events><LastEvent>406</LastEvent></Events><Scheduled></Scheduled></Device></Devices></Response>"""


def test_nhk_status_keeps_the_module_clock_and_event_counters() -> None:
    """Fields seen on a BiDi-WiFi 2.6.4 STATUS reply (name and location removed)."""
    from custom_components.nice_bidiwifi.protocol.nhk.status import parse_nhk_status_xml

    status = parse_nhk_status_xml(STATUS_XML)

    assert status.state == "open"
    assert status.registers["NHK/InterfaceDate"] == "2026-11-15T21:37:10"
    assert status.registers["NHK/InterfaceLastEvent"] == "225"
    assert status.registers["NHK/DeviceLastEvent"] == "406"


def test_nhk_status_fields_survive_a_change_frame_in_the_same_reply() -> None:
    """STATUS then CHANGE: the movement state is the latest, clock and counters stay."""
    from custom_components.nice_bidiwifi.protocol.nhk.codec import frame_xml
    from custom_components.nice_bidiwifi.protocol.nhk.status import (
        parse_nhk_status_frames,
    )

    change = frame_xml(
        '<Event type="CHANGE"><Devices><Device id="1"><Properties>'
        "<DoorStatus>closing</DoorStatus><Obstruct>0</Obstruct></Properties></Device></Devices></Event>"
    )

    status = parse_nhk_status_frames([frame_xml(STATUS_XML), change])

    assert status.state == "closing"
    assert status.registers["NHK/DoorStatus"] == "closing"
    assert status.registers["NHK/InterfaceDate"] == "2026-11-15T21:37:10"
    assert status.registers["NHK/InterfaceLastEvent"] == "225"
    assert status.registers["NHK/DeviceLastEvent"] == "406"


async def test_extended_scan_reads_nhk_status_fields_once(hass: HomeAssistant) -> None:
    """One NHK STATUS per extended scan; the start-up obstacle seed read is reused."""
    from custom_components.nice_bidiwifi.protocol.nhk.status import parse_nhk_status_xml

    instance, client = await _seed_coordinator(
        hass,
        read_nhk_status_result=parse_nhk_status_xml(STATUS_XML),
        read_status_result=make_status(obstacle=None, state="open"),
    )
    await instance._async_update_data()
    assert client.nhk_status_reads == 1
    assert instance.nhk_status_fields["NHK/DeviceLastEvent"] == "406"
    assert instance.nhk_status_read_at is not None

    await instance._async_update_data()  # normal poll: no STATUS
    assert client.nhk_status_reads == 1
    instance._extended_status_next_refresh_monotonic = 0.0  # extended scan due again
    await instance._async_update_data()  # extended again: one STATUS
    assert client.nhk_status_reads == 2


async def test_interface_clock_offset_does_not_guess_the_home_assistant_time_zone(hass: HomeAssistant) -> None:
    """An unzoned STATUS date is not a verified cross-model instant."""
    from datetime import UTC, datetime

    from custom_components.nice_bidiwifi.sensor import _interface_clock_offset

    await hass.config.async_set_time_zone("Europe/Warsaw")
    instance = _coordinator(hass)
    instance.nhk_status_fields = {"NHK/InterfaceDate": "2026-11-15T21:37:10"}
    instance.nhk_status_read_at = datetime(2026, 11, 15, 20, 37, 20, tzinfo=UTC)
    assert _interface_clock_offset(instance) is None

    instance.nhk_status_fields = {"NHK/InterfaceDate": "2026-11-15T20:37:10Z"}
    assert _interface_clock_offset(instance) == -10


async def test_position_metadata_loads_without_pro_controls(hass: HomeAssistant) -> None:
    instance = _coordinator(hass)
    client = FakeClient()
    info = decode_dmp_info(bytes.fromhex("022514010000ffff0018"))
    client.dmp_info = dict.fromkeys(coordinator_module.POSITION_INFO_REGISTERS, info)
    instance.client = client
    await instance._async_load_setting_info()
    await instance._async_load_setting_info()
    for group, parameter in coordinator_module.POSITION_INFO_REGISTERS:
        assert instance.parameters.info_for(instance.parameters.address(group, parameter)) == info
        assert client.dmp_info_reads.count((group, parameter, True)) == 1


async def test_cached_position_warning_does_not_override_fresh_coordinates(hass: HomeAssistant) -> None:
    instance = _coordinator(hass)
    instance._extended_status_cache = replace(make_status(), registers={
        "Position/Invalid": "outside_reported_endpoints",
        "Position/OpenInCurrentUnits": "4694",
    })
    fresh = replace(make_status(position=50), registers={"04/11": "0b b8"})
    result = instance._merge_cached_extended_status(fresh)
    assert result.position == 50
    assert "Position/Invalid" not in result.registers
    assert "Position/OpenInCurrentUnits" not in result.registers


async def test_indexed_motor_limits_clear_a_false_scalar_repair(hass, hass_storage):
    from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo
    _stored_limits(hass_storage, 16735679)
    instance = await _limits_coordinator(hass)
    await _limits_poll(instance, 68652)
    assert _issue(hass) is not None
    instance.parameters.record_info(instance.parameters.address(4, 0x18),
        DmpInfo(2, 0, 0x13, 0x81, minimum=0, maximum=65535, step=1, array_size=2))
    await _limits_poll(instance, 68652)
    await hass.async_block_till_done()
    assert instance.controller_limits_changed is None
    assert instance._last_open_position is None
    assert _issue(hass) is None
    assert hass_storage[LIMITS_KEY]["data"] == {}
    await instance.async_shutdown()
