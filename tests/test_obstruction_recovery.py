"""Obstruction baselines survive missing fields and recover without false events."""

from unittest.mock import AsyncMock

import pytest

from custom_components.nice_bidiwifi.errors import NiceBidiConnectionError
from custom_components.nice_bidiwifi.models.events import NiceEventCategory
from custom_components.nice_bidiwifi.protocol.nhk.codec import frame_xml
from custom_components.nice_bidiwifi.protocol.nhk.status import parse_nhk_status_frames
from custom_components.nice_bidiwifi.protocol.t4.dmp import DmpResponse
from custom_components.nice_bidiwifi.protocol.t4.status import status_from_dmp_registers
from tests.conftest import FakeClient, make_device_info
from tests.test_coordinator import _coordinator
from tests.test_events import _obstruction_event


def _nhk(value):
    field = "" if value is None else f"<Obstruct>{str(value).lower()}</Obstruct>"
    return parse_nhk_status_frames([
        frame_xml('<Response type="STATUS"><Devices><Device id="1"><Properties>'
                  '<DoorStatus>closed</DoorStatus>' + field +
                  '</Properties></Device></Devices></Response>')
    ])


def _owner(hass):
    owner = _coordinator(hass)
    client = FakeClient()
    client.reconnect_count = 0
    client.read_status_result = status_from_dmp_registers({
        key: DmpResponse(plain_hex="", value=bytes.fromhex(value)) for key, value in {
            "04/01": "01", "04/11": "00 fa", "04/18": "03 e8", "04/19": "00 00",
        }.items()
    })
    client.read_nhk_status_result = _nhk(False)
    owner.client = client
    owner._store_device_info(make_device_info(nhk_status=True))
    return owner, client


async def _poll(owner):
    status = await owner._async_update_data()
    owner.async_set_updated_data(status)
    return status


@pytest.mark.parametrize("recovered", [False, True])
async def test_reader_recovery_reseeds_obstruction_without_replaying_event(
    hass, monkeypatch, recovered
):
    owner, client = _owner(hass)
    try:
        assert (await _poll(owner)).obstacle is False
        owner.event_controller._handle_raw_frame(_obstruction_event(True))
        assert owner.latest_event.category is NiceEventCategory.OBSTRUCTION
        monkeypatch.setattr(owner, "async_request_refresh", AsyncMock())
        owner.event_controller._handle_reader_failure("NiceBidiConnectionError")
        assert owner.data.obstacle is None
        reads = client.nhk_status_reads
        client.read_nhk_status_result = _nhk(recovered)

        assert (await _poll(owner)).obstacle is recovered
        assert client.nhk_status_reads == reads + 1
        assert client.reconnect_count == 0
        owner.event_controller._handle_raw_frame(_obstruction_event(recovered))
        assert owner.latest_event.category is NiceEventCategory.STATE_CHANGE
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize("value", [False, True])
async def test_periodic_nhk_refresh_updates_obstruction_but_keeps_dmp_state(hass, value):
    owner, client = _owner(hass)
    try:
        owner.diagnostic_state.obstacle_probed = True
        client.read_nhk_status_result = _nhk(value)
        status = await _poll(owner)
        assert status.obstacle is value
        assert "obstacle" in status.observed_fields
        assert status.state == "stopped"
        assert status.current_position == 250
        assert owner.event_controller.latest_event is None
        owner.event_controller._handle_raw_frame(_obstruction_event(value))
        assert owner.latest_event.category is NiceEventCategory.STATE_CHANGE
    finally:
        await owner.async_shutdown()


async def test_missing_periodic_obstruction_keeps_previous_observation(hass):
    owner, client = _owner(hass)
    try:
        assert (await _poll(owner)).obstacle is False
        observation = owner.observations.observation("obstacle")
        client.read_nhk_status_result = _nhk(None)
        owner._extended_status_next_refresh_monotonic = 0
        assert (await _poll(owner)).obstacle is False
        assert owner.observations.observation("obstacle") == observation
    finally:
        await owner.async_shutdown()


async def test_late_poll_cannot_rewind_newer_obstruction_event_baseline(hass, monkeypatch):
    owner, client = _owner(hass)
    try:
        assert (await _poll(owner)).obstacle is False
        owner._extended_status_next_refresh_monotonic = 0
        read_status = owner._read_status_and_maybe_info

        async def read_then_receive_event(job, *args):
            assert job == read_status
            status = job(*args)
            owner.event_controller._handle_raw_frame(_obstruction_event(True))
            return status

        with monkeypatch.context() as patch:
            patch.setattr(hass, "async_add_executor_job", read_then_receive_event)
            assert (await _poll(owner)).obstacle is True
        owner.event_controller._handle_raw_frame(_obstruction_event(True))
        assert owner.latest_event.category is NiceEventCategory.STATE_CHANGE
    finally:
        await owner.async_shutdown()


async def test_failed_seed_can_recover_on_next_periodic_status(hass):
    owner, client = _owner(hass)
    try:
        client.read_nhk_status_error = NiceBidiConnectionError("temporary failure")
        assert (await _poll(owner)).obstacle is None
        reads = client.nhk_status_reads
        assert (await _poll(owner)).obstacle is None
        assert client.nhk_status_reads == reads  # no retry loop on each DMP poll
        client.read_nhk_status_error = None
        owner._extended_status_next_refresh_monotonic = 0
        assert (await _poll(owner)).obstacle is False
    finally:
        await owner.async_shutdown()


async def test_reconnect_seen_before_poll_accepts_new_baseline_immediately(hass):
    owner, client = _owner(hass)
    try:
        assert (await _poll(owner)).obstacle is False
        client.reconnect_count += 1
        client.read_nhk_status_result = _nhk(True)
        assert (await _poll(owner)).obstacle is True
        owner.event_controller._handle_raw_frame(_obstruction_event(True))
        assert owner.latest_event.category is NiceEventCategory.STATE_CHANGE
    finally:
        await owner.async_shutdown()
