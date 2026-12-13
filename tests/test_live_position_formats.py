"""Recipient addresses do not turn controller quantities into percentages."""


import pytest

from custom_components.nice_bidiwifi.protocol.nhk.codec import frame_xml
from custom_components.nice_bidiwifi.protocol.nhk.events import parse_nhk_event_frame
from custom_components.nice_bidiwifi.protocol.nhk.status import parse_nhk_status_frames
from custom_components.nice_bidiwifi.protocol.t4.codec import dmp_checksum
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo
from tests.test_client import _encrypted_t4_event
from tests.test_events import _t4_event
from tests.test_live_position_bounds import _coordinator


def quantity_frame(raw, target=(0, 255)):
    header = [*target, 0, 3, 1, 6]
    message = [4, 0x40, 2, *raw.to_bytes(2, "big")]
    body = [*header, dmp_checksum(*header), *message, dmp_checksum(*message)]
    return _encrypted_t4_event(bytes([0x55, len(body), *body, len(body)]))


@pytest.mark.parametrize("target", [(0, 255), (255, 1)])
@pytest.mark.parametrize("indexed", [False, True])
async def test_same_quantity_has_same_validated_percent_for_both_recipients(hass, target, indexed):
    owner = _coordinator(hass, opened=5000)
    info = DmpInfo(2, 0, 4, 0x81 if indexed else 1,
        minimum=0, maximum=5000, step=1, array_size=1 if indexed else None)
    for p in (0x11, 0x18, 0x19):
        owner.parameters.record_info(owner.parameters.address(4, p), info)
    owner.event_controller._handle_raw_frame(quantity_frame(100, target))
    assert owner.data.position == 2
    assert owner.latest_event.position == 2
    assert owner.latest_event.t4_raw_position == 100
    await owner.async_shutdown()


async def test_unverified_recipient_quantity_is_retained_without_claiming_percent(hass):
    owner = _coordinator(hass, opened=None, closed=None)
    owner.event_controller._handle_raw_frame(quantity_frame(100))
    assert owner.latest_event.position is None
    assert owner.latest_event.position_ignored_reason == "unverified_live_coordinate_format"
    assert owner.data.position == 0  # Prior reading, not a fresh 100%.
    assert owner.data.registers["NHK/T4UnverifiedPositionRaw"] == "100"
    assert "NHK/T4InstantPosition" not in owner.data.registers
    source = owner.calibration_controller._calibration_position_source_for_status(owner.data)
    assert source.mode == "live_scalar"
    await owner.async_shutdown()


async def test_explicit_scalar_calibration_normalizes_unverified_live_quantity(hass):
    owner = _coordinator(hass, opened=None, closed=None, profile={
        "mode": "live_scalar", "bounds": {"live_scalar_closed_raw": 0, "live_scalar_open_raw": 5000}})
    owner.event_controller._handle_raw_frame(quantity_frame(100))
    assert owner.data.position == 2
    assert owner.latest_event.position_ignored_reason is None
    await owner.async_shutdown()


def test_polled_adapter_retains_raw_quantity_without_legacy_percent_claim():
    response = frame_xml('<Response type="STATUS"><Devices><Device id="1"><Properties><DoorStatus>opening</DoorStatus></Properties></Device></Devices></Response>')
    status = parse_nhk_status_frames([response, quantity_frame(100)])
    assert status.position is None
    assert "position" not in status.observed_fields
    assert status.registers["NHK/T4InstantPositionRaw"] == "100"
    assert status.registers["NHK/T4InstantPositionScale"] == "raw_unverified"


def test_parser_preserves_full_unsigned_quantity_for_unknown_frame_state():
    event = parse_nhk_event_frame(quantity_frame(60000))[0]
    assert event.position is None
    assert event.t4_raw_position == 60000


async def test_unverified_quantity_cannot_start_percentage_movement(hass):
    from unittest.mock import AsyncMock

    from homeassistant.exceptions import HomeAssistantError

    owner = _coordinator(hass, opened=None, closed=None)
    owner.event_controller._handle_raw_frame(quantity_frame(100))
    owner._async_send_action = AsyncMock()
    with pytest.raises(HomeAssistantError, match="verified limits"):
        await owner.position_controller.async_set_position(50)
    owner._async_send_action.assert_not_awaited()
    await owner.async_shutdown()


@pytest.mark.parametrize("quantity_first", [False, True])
def test_quantity_and_state_in_one_event_keep_independent_sources(quantity_first):
    messages = ["04 40 00 00 64", "04 02 04 00"]
    if not quantity_first:
        messages.reverse()
    event = parse_nhk_event_frame(_t4_event(*messages))[0]
    assert event.position is None
    assert event.t4_raw_position == 100
    assert event.t4_position_scale == "raw_unverified"
    assert event.state == "open"
    assert event.t4_state_payload_kind == "04/02"


async def test_learning_uses_new_unverified_quantity_not_old_verified_sample(hass):
    owner = _coordinator(hass, opened=None, closed=None)
    owner.event_controller._handle_raw_frame(quantity_frame(200, (255, 1)))
    assert owner.data.registers["NHK/T4InstantPositionRaw"] == "200"
    verified = owner.data.position
    owner.event_controller._handle_raw_frame(quantity_frame(300))
    assert owner.data.position == verified
    raw, scale = owner.calibration_controller._live_position_sample(owner.data)
    assert (raw, scale) == (300, "raw_unverified")
    await owner.async_shutdown()


def test_later_state_only_change_does_not_drop_the_batchs_latest_quantity():
    status_frame = frame_xml('<Response type="STATUS"><Devices><Device id="1"><Properties><DoorStatus>opening</DoorStatus></Properties></Device></Devices></Response>')
    change = frame_xml('<Event type="CHANGE"><Devices><Device id="1"><Properties><DoorStatus>open</DoorStatus></Properties></Device></Devices></Event>')
    status = parse_nhk_status_frames([status_frame, quantity_frame(300), change])
    assert status.state == "open"
    assert status.position is None
    assert status.registers["NHK/T4LatestPositionRaw"] == "300"
    assert status.registers["NHK/T4LatestPositionScale"] == "raw_unverified"
