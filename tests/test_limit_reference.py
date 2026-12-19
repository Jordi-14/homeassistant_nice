"""Opening-limit monitoring never compares different or unverified decoders."""

from dataclasses import replace

import pytest

from custom_components.nice_bidiwifi.protocol.t4.dmp import DmpResponse
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo
from custom_components.nice_bidiwifi.protocol.t4.limit_reference import (
    LIMIT_FORMAT_KEY,
    limit_format,
)
from custom_components.nice_bidiwifi.protocol.t4.status import status_from_dmp_registers
from tests.conftest import FakeClient
from tests.test_coordinator import LIMITS_KEY, _coordinator, _issue


def info(order="little", **changes):
    return replace(
        DmpInfo(2, 0, 0x13, 1, minimum=0, maximum=65535, step=1, byte_order=order),
        **changes,
    )


def decoded(value, *, metadata=None, order="little"):
    registers = {
        "04/18": DmpResponse("", 4, 0x18, 0x19, value=value.to_bytes(2, order))
    }
    return status_from_dmp_registers(
        registers, position_metadata={"04/18": metadata} if metadata else None
    )


async def poll(owner, status):
    owner.client.read_status_result = status
    owner.async_set_updated_data(await owner._async_update_data())


def stored(hass_storage, value, decoder=None):
    data = {"open_position": value}
    if decoder is not None:
        data["format"] = decoder
    hass_storage[LIMITS_KEY] = {
        "version": 1,
        "minor_version": 1,
        "key": LIMITS_KEY,
        "data": data,
    }


@pytest.mark.parametrize("value,swapped", [(6005, 29975), (6174, 7704)])
@pytest.mark.parametrize("restart", [False, True])
async def test_little_endian_startup_waits_for_typed_poll(
    hass, hass_storage, value, swapped, restart
):
    typed = info()
    if restart:
        stored(hass_storage, value, limit_format(typed))
    owner = _coordinator(hass)
    owner.client = FakeClient()
    await owner.async_load_limits_baseline()
    try:
        early = decoded(value)
        assert early.open_position == swapped
        assert early.registers[LIMIT_FORMAT_KEY] == ""
        # INFO arrives after the read: its presence cannot bless the old sample.
        owner.parameters.record_info(owner.parameters.address(4, 0x18), typed)
        await poll(owner, early)
        assert owner._last_open_position == (value if restart else None)
        assert _issue(hass) is None
        await poll(owner, decoded(value, metadata=typed))
        assert owner._last_open_position == value
        assert _issue(hass) is None
        await poll(owner, decoded(4694, metadata=typed))
        assert _issue(hass) is not None  # genuine >15% drop still detected
    finally:
        await owner.async_shutdown()


async def test_legacy_baseline_is_replaced_without_a_false_repair(hass, hass_storage):
    stored(hass_storage, 29975)
    owner = _coordinator(hass)
    owner.client = FakeClient()
    await owner.async_load_limits_baseline()
    typed = info()
    owner.parameters.record_info(owner.parameters.address(4, 0x18), typed)
    try:
        assert owner._last_open_position is None
        await poll(owner, decoded(6005, metadata=typed))
        await hass.async_block_till_done()
        assert _issue(hass) is None
        assert hass_storage[LIMITS_KEY]["data"] == {
            "open_position": 6005,
            "format": limit_format(typed),
        }
    finally:
        await owner.async_shutdown()


async def test_decoder_change_clears_old_warning_and_saves_new_format(
    hass, hass_storage
):
    owner = _coordinator(hass)
    owner.client = FakeClient()
    big = info("big")
    little = info()
    try:
        owner.parameters.record_info(owner.parameters.address(4, 0x18), big)
        await poll(owner, decoded(6005, metadata=big, order="big"))
        await poll(owner, decoded(4694, metadata=big, order="big"))
        assert _issue(hass) is not None
        owner.parameters.record_info(owner.parameters.address(4, 0x18), little)
        await poll(owner, decoded(4694, metadata=little))
        await hass.async_block_till_done()
        assert _issue(hass) is None
        assert owner._last_limits_format == limit_format(little)
        assert hass_storage[LIMITS_KEY]["data"]["format"] == limit_format(little)
    finally:
        await owner.async_shutdown()


async def test_untyped_repair_acceptance_is_rejected(hass):
    owner = _coordinator(hass)
    owner.client = FakeClient()
    try:
        owner.async_set_updated_data(decoded(6005))
        assert not owner.async_accept_controller_limits()
        assert owner._last_open_position is None
    finally:
        await owner.async_shutdown()


@pytest.mark.parametrize(
    "change",
    [
        dict(byte_order="big"),
        dict(size=4),
        dict(function=5),
        dict(scale=10, flags=0x11),
    ],
)
def test_decoder_identity_tracks_representation_changes(change):
    assert limit_format(info()) != limit_format(info(**change))


def test_multi_motor_array_is_not_a_scalar_reference():
    assert limit_format(info(flags=0x81, array_size=2)) is None
    assert limit_format(info(flags=0x81, array_size=1)) == limit_format(info())


def test_virtual_positions_need_a_verified_transformation_ratio():
    virtual = info(data_format=37, function=20)
    assert limit_format(virtual) is None
    assert limit_format(virtual, 1000)
    assert limit_format(virtual, 1000) != limit_format(virtual, 2000)


def test_baseline_format_follows_accepted_open_observation_not_live_percentage():
    from custom_components.nice_bidiwifi.observations import ObservationStore

    store = ObservationStore(clock=lambda: 20)
    initial = decoded(6005, metadata=info())
    store.apply_poll(initial, store.begin_poll())
    token = store.begin_poll()
    store.apply_update({"position": 50}, {}, source="live")
    result = store.apply_poll(decoded(6174, metadata=info()), token)
    assert result.open_position == 6174
    assert result.registers[LIMIT_FORMAT_KEY] == limit_format(info())
    # A newer untyped endpoint must remove its old decoder stamp. A late typed
    # poll cannot attach a decoder to an endpoint value it did not supply.
    token = store.begin_poll()
    store.apply_update({"open_position": 29975}, {}, source="test")
    result = store.apply_poll(initial, token)
    assert result.open_position == 29975
    assert LIMIT_FORMAT_KEY not in result.registers


def test_accepted_untyped_poll_clears_previous_decoder_stamp():
    from custom_components.nice_bidiwifi.observations import ObservationStore

    store = ObservationStore(clock=lambda: 20)
    store.apply_poll(decoded(6005, metadata=info()), store.begin_poll())
    result = store.apply_poll(decoded(6174), store.begin_poll())
    assert result.registers[LIMIT_FORMAT_KEY] == ""


async def test_diagnostic_cache_cannot_supply_a_stale_limit_decoder(hass):
    from tests.conftest import make_status
    owner = _coordinator(hass)
    try:
        owner._extended_status_cache = decoded(6005, metadata=info())
        fresh = replace(make_status(open_position=6174), registers={'04/18': '1e 18'})
        merged = owner._merge_cached_extended_status(fresh)
        assert merged.open_position == 6174
        assert LIMIT_FORMAT_KEY not in merged.registers
    finally:
        await owner.async_shutdown()
