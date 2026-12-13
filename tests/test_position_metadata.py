"""Main-cover coordinates follow controller metadata and reject false endpoints."""
from custom_components.nice_bidiwifi.protocol.t4.dmp import DmpResponse
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo
from custom_components.nice_bidiwifi.protocol.t4.status import status_from_dmp_registers


def registers(current, opened, closed=0, order="big"):
    return {key: DmpResponse(plain_hex="", value=value.to_bytes(2, order))
            for key, value in zip(("04/11", "04/18", "04/19"), (current, opened, closed), strict=True)}


def test_main_cover_uses_each_coordinate_scale():
    info = DmpInfo(2, 0, 4, 0x11, minimum=0, maximum=10000, scale=10)
    opening = DmpInfo(2, 0, 4, 0x11, minimum=0, maximum=10000, scale=20)
    result = status_from_dmp_registers(registers(1500, 6000), position_metadata={
        "04/11": info, "04/18": opening, "04/19": info})
    assert result.position == 50
    assert result.current_position == 1500
    from custom_components.nice_bidiwifi.position import NiceBidiPositionController
    assert NiceBidiPositionController._raw_for_percent(result, 50) == 1500
    assert NiceBidiPositionController._percent_for_raw(result, 1500) == 50


def test_main_cover_decodes_little_endian_positions():
    info = DmpInfo(2, 0, 4, 1, minimum=0, maximum=10000, byte_order="little")
    result = status_from_dmp_registers(registers(3000, 6000, order="little"),
        position_metadata=dict.fromkeys(("04/11", "04/18", "04/19"), info))
    assert result.position == 50


def test_above_endpoint_is_not_a_confirmed_hundred_percent():
    result = status_from_dmp_registers(registers(5000, 4694))
    assert result.position is None
    assert result.registers["Position/Invalid"] == "outside_reported_endpoints"


def test_incomplete_metadata_does_not_mix_coordinate_formats():
    info = DmpInfo(2, 0, 4, 1, minimum=0, maximum=10000)
    result = status_from_dmp_registers(registers(3000, 6000),
        position_metadata={"04/11": info})
    assert result.position is None
    assert result.registers["Position/Invalid"] == "coordinate_metadata_incompatible"


def test_percentage_alone_does_not_confirm_a_calibration_endpoint():
    from custom_components.nice_bidiwifi.calibration import (
        NiceBidiCalibrationController,
    )
    from tests.conftest import make_status
    status = make_status(state="stopped", position=100)
    assert not NiceBidiCalibrationController._is_at_endpoint(status, "open")


async def test_stop_state_hint_preserves_fresh_measured_position(hass):
    import time
    from dataclasses import replace

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.nice_bidiwifi.const import DOMAIN
    from custom_components.nice_bidiwifi.coordinator import (
        NiceBidiDataUpdateCoordinator,
    )
    from tests.conftest import FakeClient, config_entry_data, make_status

    entry = MockConfigEntry(domain=DOMAIN, data=config_entry_data())
    entry.add_to_hass(hass)
    owner = NiceBidiDataUpdateCoordinator(hass, entry)
    owner.client = FakeClient()
    owner.position_controller.control.recent_stop = time.monotonic()
    owner.position_controller.control.stop_started_moving = True
    owner.position_controller.estimator.last_known_position = 21
    status = replace(make_status(state="opening", position=14), fresh_registers=frozenset({"04/11", "04/18", "04/19"}))
    result = owner.position_controller._apply_recent_stop_status_hint(status)
    assert result.state == "stopped"
    assert result.position == 14
    assert owner.position_controller.estimator.last_known_position == 14
    await owner.async_shutdown()


def test_invalid_coordinate_and_converted_bounds_survive_poll_reduction():
    from custom_components.nice_bidiwifi.observations import ObservationStore

    store = ObservationStore()
    invalid = status_from_dmp_registers(registers(5000, 4694))
    result = store.apply_poll(invalid, store.begin_poll())
    assert result.position is None
    assert result.registers["Position/Invalid"] == "outside_reported_endpoints"
    valid = status_from_dmp_registers(registers(3000, 6000))
    result = store.apply_poll(valid, store.begin_poll())
    assert result.position == 50
    assert "Position/Invalid" not in result.registers


def test_coordinates_with_different_units_are_not_combined():
    info = DmpInfo(2, 0, 4, 1, minimum=0, maximum=10000)
    meters = DmpInfo(2, 0, 20, 1, minimum=0, maximum=10000)
    result = status_from_dmp_registers(registers(3000, 6000), position_metadata={
        "04/11": info, "04/18": meters, "04/19": info})
    assert result.position is None
    assert result.registers["Position/Invalid"] == "coordinate_metadata_incompatible"


async def test_percentage_movement_stops_on_inconsistent_position(hass, monkeypatch):
    from unittest.mock import AsyncMock

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.nice_bidiwifi import position
    from custom_components.nice_bidiwifi.const import DOMAIN
    from custom_components.nice_bidiwifi.coordinator import (
        NiceBidiDataUpdateCoordinator,
    )
    from tests.conftest import FakeClient, config_entry_data

    entry = MockConfigEntry(domain=DOMAIN, data=config_entry_data())
    entry.add_to_hass(hass)
    owner = NiceBidiDataUpdateCoordinator(hass, entry)
    owner.client = FakeClient()
    status = status_from_dmp_registers(registers(5000, 4694))
    monkeypatch.setattr(position, "POSITION_TARGET_POLL_SECONDS", 0)
    owner.calibration_controller._async_read_motion_status = AsyncMock(return_value=status)
    owner._async_send_action = AsyncMock()
    await owner.position_controller._async_stop_at_position(50, "open")
    owner._async_send_action.assert_awaited_once_with("stop")
    await owner.async_shutdown()


async def test_calibration_stops_when_coordinates_become_inconsistent(hass, monkeypatch):
    from unittest.mock import AsyncMock

    import pytest
    from homeassistant.exceptions import HomeAssistantError
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.nice_bidiwifi.const import DOMAIN
    from custom_components.nice_bidiwifi.coordinator import (
        NiceBidiDataUpdateCoordinator,
    )
    from tests.conftest import FakeClient, config_entry_data

    entry = MockConfigEntry(domain=DOMAIN, data=config_entry_data())
    entry.add_to_hass(hass)
    owner = NiceBidiDataUpdateCoordinator(hass, entry)
    owner.client = FakeClient()
    status = status_from_dmp_registers(registers(5000, 4694))
    owner.calibration_controller.calibration_state = "running"
    monkeypatch.setattr(owner.calibration_controller, "_read_motion_status", lambda: status)
    owner._async_send_action = AsyncMock()
    with pytest.raises(HomeAssistantError, match="inconsistent"):
        await owner.calibration_controller._async_read_motion_status()
    owner._async_send_action.assert_awaited_once_with("stop", refresh=False, simulate=False)
    await owner.async_shutdown()


def test_fractional_bounds_keep_raw_thresholds_representable():
    from dataclasses import replace

    from custom_components.nice_bidiwifi.position import NiceBidiPositionController
    from tests.conftest import make_status

    status = replace(make_status(), registers={
        "Position/ClosedInCurrentUnits": "3/2",
        "Position/OpenInCurrentUnits": "15/2",
    })
    assert NiceBidiPositionController._clamp_raw(status, -1) == 2
    assert NiceBidiPositionController._clamp_raw(status, 100) == 7
    assert NiceBidiPositionController._raw_for_percent(status, 100) == 7


def test_equal_raw_endpoints_with_different_units_can_support_encoder_calibration():
    from custom_components.nice_bidiwifi.calibration import (
        NiceBidiCalibrationController,
    )
    from custom_components.nice_bidiwifi.position import NiceBidiPositionController

    meters = DmpInfo(2, 0, 20, 0x11, minimum=0, maximum=10000, scale=1000)
    closed_meters = DmpInfo(2, 0, 20, 0x11, minimum=0, maximum=10000, scale=500)
    status = status_from_dmp_registers(registers(1500, 1000, 1000), position_metadata={
        "04/11": meters, "04/18": meters, "04/19": closed_meters})
    assert status.position == 50
    assert status.open_position == status.closed_position == 1000
    assert NiceBidiCalibrationController._has_encoder_calibration_data(status)
    assert NiceBidiPositionController._raw_for_percent(status, 75) == 1250
