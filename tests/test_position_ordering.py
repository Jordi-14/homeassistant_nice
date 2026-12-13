"""Position values and their provenance share one observation ordering boundary."""

from dataclasses import replace
from datetime import UTC, datetime

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.nice_bidiwifi.const import DOMAIN
from custom_components.nice_bidiwifi.coordinator import NiceBidiDataUpdateCoordinator
from custom_components.nice_bidiwifi.models.events import (
    NiceEvent,
    NiceEventCategory,
    NiceEventKind,
)
from custom_components.nice_bidiwifi.observations import ObservationStore
from tests.conftest import FakeClient, config_entry_data, make_status

GEOMETRY = {
    "Position/OpenInCurrentUnits": "5000",
    "Position/ClosedInCurrentUnits": "0",
}
LIVE = {
    "NHK/T4InstantPosition": "60",
    "NHK/T4InstantPositionRaw": "3000",
    "NHK/T4InstantPositionScale": "raw_0_7000",
}


def _position_poll(position, markers, *, captured=None, opened=5000):
    registers = {"04/11": "0b b8", "04/18": "13 88", "04/19": "00 00", **markers}
    return replace(
        make_status(state="opening", position=position, current_position=3000, open_position=opened, closed_position=0, opening_force=33),
        registers=registers,
        observed_fields=frozenset({"position", "opening_force", "current_position", "open_position", "closed_position"}),
        fresh_registers=frozenset(registers),
        observation_times={"position": captured} if captured is not None else None,
    )


def test_old_valid_poll_cannot_replace_newer_unavailable_position_or_provenance():
    store = ObservationStore(clock=lambda: 20)
    token = store.begin_poll(replace(make_status(position=20), registers=GEOMETRY))
    store.apply_update(
        {"position": None},
        {"Position/Invalid": "live_position_not_comparable", "NHK/T4InstantPositionRaw": "6000"},
        source="live",
    )
    result = store.apply_poll(_position_poll(40, {"Position/OpenInCurrentUnits": "4000"}, opened=4000), token)
    assert result.position is None
    assert result.registers["Position/Invalid"] == "live_position_not_comparable"
    assert result.registers["NHK/T4InstantPositionRaw"] == "6000"
    assert result.registers["Position/OpenInCurrentUnits"] == "4000"
    assert result.opening_force == 33
    assert "position" not in result.observed_fields


def test_old_invalid_poll_cannot_poison_newer_live_position():
    store = ObservationStore(clock=lambda: 20)
    token = store.begin_poll(replace(make_status(position=20), registers=GEOMETRY))
    store.apply_update({"position": 60}, LIVE, source="live")
    result = store.apply_poll(_position_poll(None, {
        "Position/Invalid": "outside_reported_endpoints",
        "Position/OpenInCurrentUnits": "4000",
    }, opened=4000), token)
    assert result.position == 60
    assert "Position/Invalid" not in result.registers
    assert result.registers["NHK/T4InstantPositionRaw"] == "3000"
    assert result.registers["Position/OpenInCurrentUnits"] == "4000"
    assert result.opening_force == 33


def test_older_capture_cannot_replace_position_provenance_after_poll_started():
    store = ObservationStore(clock=lambda: 20)
    store.apply_update({"position": 60}, LIVE, source="live")
    result = store.apply_poll(
        _position_poll(None, {"Position/Invalid": "outside_reported_endpoints"}, captured=10),
        store.begin_poll(),
    )
    assert result.position == 60
    assert "Position/Invalid" not in result.registers
    assert result.registers["NHK/T4InstantPosition"] == "60"


def test_fresh_polled_position_replaces_all_sample_provenance_and_geometry():
    store = ObservationStore()
    store.apply_update({"position": None}, {
        **GEOMETRY, **LIVE, "Position/Invalid": "old_error",
    }, source="live")
    result = store.apply_poll(_position_poll(50, {
        "Position/OpenInCurrentUnits": "6000",
        "Position/ClosedInCurrentUnits": "0",
    }, opened=6000), store.begin_poll())
    assert result.position == 50
    assert result.registers["Position/OpenInCurrentUnits"] == "6000"
    assert "Position/Invalid" not in result.registers
    assert "NHK/T4InstantPosition" not in result.registers
    assert "NHK/T4InstantPositionRaw" not in result.registers


def test_state_only_poll_cannot_install_position_warning():
    store = ObservationStore()
    store.apply_update({"position": 60}, LIVE, source="live")
    status = replace(
        _position_poll(None, {"Position/Invalid": "cached_warning"}),
        observed_fields=frozenset({"state"}),
    )
    result = store.apply_poll(status, store.begin_poll())
    assert result.position == 60
    assert "Position/Invalid" not in result.registers
    assert result.registers["NHK/T4InstantPosition"] == "60"


def _owner(hass, *, opened=5000, geometry=None):
    entry = MockConfigEntry(domain=DOMAIN, data=config_entry_data())
    entry.add_to_hass(hass)
    owner = NiceBidiDataUpdateCoordinator(hass, entry)
    owner.client = FakeClient()
    owner.async_set_updated_data(replace(
        make_status(state="opening", position=20, current_position=1000, open_position=opened, closed_position=0),
        registers=dict(geometry or GEOMETRY),
    ))
    owner.observations.seed(owner.data)
    owner.event_controller.ensure_registered()
    return owner


def _event(raw):
    return NiceEvent(
        kind=NiceEventKind.LIVE_STATUS, category=NiceEventCategory.STATE_CHANGE,
        received_at=datetime.now(UTC), state="opening", t4_state="opening",
        t4_payload_kind="04/40", t4_payload_hex=f"04 40 83 {raw:04x}",
        t4_raw_position=raw, t4_position_scale="raw_0_7000",
    )


async def test_invalid_live_event_is_a_fresh_unavailable_measurement(hass):
    owner = _owner(hass)
    token = owner.observations.begin_poll(owner.data)
    try:
        owner.event_controller._apply_event(_event(6000))
        assert owner.data.position is None
        assert owner.observations.observation("position").value is None
        assert owner.data.registers["Position/Invalid"] == "live_position_not_comparable"
        result = owner.observations.apply_poll(_position_poll(40, GEOMETRY), token)
        result = owner.position_controller._normalize_status_for_display(result)
        assert result.position is None
        assert result.registers["NHK/T4InstantPositionRaw"] == "6000"
        assert "position" not in result.observed_fields
    finally:
        await owner.async_shutdown()


async def test_newer_live_value_is_not_renormalized_using_stale_poll_bounds(hass):
    owner = _owner(hass)
    token = owner.observations.begin_poll(owner.data)
    try:
        owner.event_controller._apply_event(_event(3000))
        assert owner.data.position == 60
        result = owner.observations.apply_poll(_position_poll(None, {
            "Position/Invalid": "outside_reported_endpoints",
            "Position/OpenInCurrentUnits": "4000",
        }, opened=4000), token)
        result = owner.position_controller._normalize_status_for_display(result)
        assert result.position == 60
        assert "Position/Invalid" not in result.registers
        assert result.registers["Position/OpenInCurrentUnits"] == "4000"
    finally:
        await owner.async_shutdown()


async def test_ignored_live_coordinate_format_retains_polled_value_and_geometry(hass, monkeypatch):
    owner = _owner(hass)
    event = replace(_event(3000), position_ignored_reason="unverified_live_coordinate_format")
    monkeypatch.setattr(owner.position_controller, "_normalize_live_position_event", lambda event: event)
    try:
        owner.event_controller._apply_event(event)
        assert owner.data.position == 20
        assert owner.data.registers["Position/OpenInCurrentUnits"] == "5000"
        assert "NHK/T4InstantPositionRaw" not in owner.data.registers
        assert "NHK/T4InstantPositionScale" not in owner.data.registers
        assert "Position/Invalid" not in owner.data.registers
    finally:
        await owner.async_shutdown()


async def test_live_percentage_and_polled_scaled_geometry_keep_their_own_order(hass):
    from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo

    owner = _owner(hass, opened=6000, geometry={
        "Position/OpenInCurrentUnits": "3000", "Position/ClosedInCurrentUnits": "0",
    })
    current_info = DmpInfo(2, 0, 4, 0x11, minimum=0, maximum=10000, scale=10)
    open_info = replace(current_info, scale=20)
    for parameter, info in ((0x11, current_info), (0x18, open_info), (0x19, current_info)):
        owner.parameters.record_info(owner.parameters.address(4, parameter), info)
    token = owner.observations.begin_poll(owner.data)
    try:
        owner.event_controller._apply_event(_event(1500))
        assert owner.data.position == 50
        polled = replace(_position_poll(40, {
            "Position/OpenInCurrentUnits": "4000", "Position/ClosedInCurrentUnits": "0",
        }, opened=8000), current_position=1600)
        result = owner.observations.apply_poll(polled, token)
        result = owner.position_controller._normalize_status_for_display(result)
        assert result.position == 50
        assert result.open_position == 8000
        assert result.registers["Position/OpenInCurrentUnits"] == "4000"
        assert owner.position_controller._raw_for_percent(result, 50) == 2000
    finally:
        await owner.async_shutdown()


def test_changed_endpoint_without_coherent_coordinates_drops_stale_geometry():
    store = ObservationStore()
    store.seed(replace(make_status(open_position=5000), registers=GEOMETRY))
    result = store.apply_poll(replace(
        make_status(open_position=6000), observed_fields=frozenset({"open_position"}),
        registers={"04/18": "17 70"}, fresh_registers=frozenset({"04/18"}),
    ), store.begin_poll())
    assert result.open_position == 6000
    assert "Position/OpenInCurrentUnits" not in result.registers
    assert "Position/ClosedInCurrentUnits" not in result.registers



def test_endpoint_readback_without_coherent_coordinates_drops_stale_geometry():
    store = ObservationStore()
    store.seed(replace(make_status(open_position=5000), registers=GEOMETRY))
    result = store.apply_update({"open_position": 6000}, {}, source="readback")
    assert result.open_position == 6000
    assert "Position/OpenInCurrentUnits" not in result.registers
    assert "Position/ClosedInCurrentUnits" not in result.registers
