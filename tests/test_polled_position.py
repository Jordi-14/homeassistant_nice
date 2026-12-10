"""NHK polled coordinates are validated before entering the observation store."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.nice_bidiwifi.const import DOMAIN
from custom_components.nice_bidiwifi.coordinator import NiceBidiDataUpdateCoordinator
from custom_components.nice_bidiwifi.models.events import (
    NiceEvent,
    NiceEventCategory,
    NiceEventKind,
)
from custom_components.nice_bidiwifi.protocol.nhk.status import merge_cuwifi_live_status
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo
from custom_components.nice_bidiwifi.protocol.t4.live import CuwifiLiveStatus
from tests.conftest import FakeClient, config_entry_data, make_status

GEOMETRY = {
    "Position/OpenInCurrentUnits": "5000",
    "Position/ClosedInCurrentUnits": "0",
}


def _owner(hass, monkeypatch, *, info=None):
    entry = MockConfigEntry(domain=DOMAIN, data=config_entry_data())
    entry.add_to_hass(hass)
    owner = NiceBidiDataUpdateCoordinator(hass, entry)
    owner.client = FakeClient()
    owner.async_set_updated_data(replace(
        make_status(state="opening", position=20, current_position=1000,
                    open_position=5000, closed_position=0),
        registers=dict(GEOMETRY),
    ))
    owner.observations.seed(owner.data)
    owner.event_controller.ensure_registered()
    if info is not None:
        for parameter in (0x11, 0x18, 0x19):
            owner.parameters.record_info(owner.parameters.address(4, parameter), info)
    # Metadata discovery and periodic diagnostics are outside this ingestion test.
    owner._setting_info_task = asyncio.get_running_loop().create_future()
    owner._setting_info_task.set_result(None)
    for component, method in (
        (owner.configuration, "schedule_refresh"),
        (owner.controller_menu, "schedule"),
        (owner.diagnostic_runtime, "schedule"),
        (owner.access, "schedule"),
    ):
        monkeypatch.setattr(component, method, lambda: None)
    return owner


def _raw_poll(raw):
    # This is the actual NHK adapter merge used when STATUS includes a T4 frame.
    return merge_cuwifi_live_status(None, CuwifiLiveStatus(
        state="opening", position=round(raw / 7000 * 100, 1),
        payload_hex=f"04 40 02 {raw:04x}", payload_kind="04/40",
        raw_position=raw, position_scale="raw_0_7000",
    ))


async def _ingest(owner, monkeypatch, status):
    monkeypatch.setattr(owner, "_read_status_and_maybe_info", lambda: status)
    result = await owner._async_update_data()
    owner.async_set_updated_data(result)
    return result


def _state_only_event():
    return NiceEvent(
        kind=NiceEventKind.CHANGE, category=NiceEventCategory.STATE_CHANGE,
        received_at=datetime.now(UTC), state="stopped", raw_state="stopped",
    )


@pytest.mark.parametrize("info", [
    DmpInfo(4, 0, 4, 1, minimum=0, maximum=10000),
    DmpInfo(2, 0, 5, 1, minimum=-32768, maximum=32767),
])
async def test_unverified_polled_raw_format_cannot_revive_guessed_percentage(hass, monkeypatch, info):
    owner = _owner(hass, monkeypatch, info=info)
    try:
        result = await _ingest(owner, monkeypatch, _raw_poll(3500))
        assert result.position == 20  # The accepted DMP reading, not raw / 7000 = 50.
        assert owner.observations.observation("position").value == 20
        assert "position" not in result.observed_fields
        assert "NHK/T4InstantPositionRaw" not in result.registers
        assert result.registers["Position/OpenInCurrentUnits"] == "5000"
        owner.event_controller._apply_event(_state_only_event())
        assert owner.data.position == 20
        assert owner.observations.observation("position").value == 20
        assert "NHK/T4InstantPositionRaw" not in owner.data.registers
    finally:
        await owner.async_shutdown()


async def test_invalid_polled_raw_value_stays_unavailable_after_state_only_event(hass, monkeypatch):
    info = DmpInfo(2, 0, 4, 1, minimum=0, maximum=10000)
    owner = _owner(hass, monkeypatch, info=info)
    try:
        result = await _ingest(owner, monkeypatch, _raw_poll(6000))
        assert result.position is None  # The legacy adapter's 85.7% is not accepted.
        assert owner.observations.observation("position").value is None
        assert "position" in result.observed_fields
        assert result.registers["Position/Invalid"] == "live_position_not_comparable"
        owner.event_controller._apply_event(_state_only_event())
        assert owner.data.position is None
        assert owner.observations.observation("position").value is None
        assert owner.data.registers["Position/Invalid"] == "live_position_not_comparable"
    finally:
        await owner.async_shutdown()


async def test_valid_polled_raw_value_is_normalized_and_geometry_is_not_refreshed(hass, monkeypatch):
    info = DmpInfo(2, 0, 4, 1, minimum=0, maximum=10000)
    owner = _owner(hass, monkeypatch, info=info)
    try:
        result = await _ingest(owner, monkeypatch, _raw_poll(3000))
        assert result.position == 60  # Uses the accepted 0..5000 travel reference.
        assert owner.observations.observation("position").value == 60
        assert result.registers["NHK/T4InstantPositionRaw"] == "3000"
        assert result.registers["Position/OpenInCurrentUnits"] == "5000"
        assert "Position/OpenInCurrentUnits" not in result.fresh_registers
        assert "04/18" not in result.fresh_registers
        assert "04/19" not in result.fresh_registers
        assert not owner.calibration_controller._has_encoder_calibration_data(result)
        owner.event_controller._apply_event(_state_only_event())
        assert owner.data.position == 60
        assert owner.observations.observation("position").value == 60
    finally:
        await owner.async_shutdown()
