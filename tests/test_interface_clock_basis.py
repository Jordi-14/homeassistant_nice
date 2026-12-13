"""Clock diagnostics compare explicit instants, never an assumed HA timezone."""

import json
from dataclasses import asdict
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.nice_bidiwifi.protocol.nhk.info import parse_info_xml
from custom_components.nice_bidiwifi.sensor import (
    _interface_clock_attributes,
    _interface_clock_offset,
)


def _owner(info=None, *, status=None, read_at=None):
    return SimpleNamespace(
        device_info=info,
        nhk_status_fields={"NHK/InterfaceDate": status} if status is not None else {},
        nhk_status_read_at=read_at,
    )


def _info(date="2026-07-24T12:00:00Z", *, captured=None):
    return parse_info_xml(
        f'<Response><Interface><Date>{date}</Date><Zone>+01:00</Zone><DST>+01:00</DST></Interface></Response>',
        observed_at=captured or datetime(2026, 7, 24, 12, 0, 10, tzinfo=UTC),
    )


def test_info_sample_records_its_own_json_safe_capture_time():
    info = _info()
    assert info.interface_date_observed_at == "2026-07-24T12:00:10+00:00"
    assert "2026-07-24T12:00:10+00:00" in json.dumps(asdict(info))
    absent = parse_info_xml('<Response><Interface/></Response>')
    assert absent.interface_date_observed_at is None


async def test_info_utc_offset_is_independent_of_ha_and_module_zone(hass):
    await hass.config.async_set_time_zone("Europe/Madrid")
    owner = _owner(_info())
    assert _interface_clock_offset(owner) == -10
    await hass.config.async_set_time_zone("Pacific/Honolulu")
    assert _interface_clock_offset(owner) == -10
    assert _interface_clock_attributes(owner) == {
        "interface_clock": "2026-07-24T12:00:00Z",
        "read_at": "2026-07-24T12:00:10+00:00",
        "source": "INFO/Interface/Date",
        "timestamp_basis": "explicit_timezone",
    }


@pytest.mark.parametrize("raw", ["2026-11-15T21:37:10", "2026-10-25T02:30:00", "garbage"])
def test_unverified_status_timezone_does_not_produce_clock_drift(raw):
    owner = _owner(status=raw, read_at=datetime(2026, 11, 15, 20, 37, 20, tzinfo=UTC))
    assert _interface_clock_offset(owner) is None
    assert _interface_clock_attributes(owner) == {"timestamp_basis": "unverified", "source": "none"}


def test_explicit_zoned_status_is_compared_as_an_instant():
    owner = _owner(status="2026-07-24T14:00:00+02:00", read_at=datetime(2026, 7, 24, 12, 0, 10, tzinfo=UTC))
    assert _interface_clock_offset(owner) == -10
    assert _interface_clock_attributes(owner)["source"] == "STATUS/Interface/Date"


def test_new_naive_status_does_not_relabel_old_info_capture_as_fresh():
    owner = _owner(_info(), status="2026-07-24T13:00:00", read_at=datetime(2026, 7, 24, 13, 0, tzinfo=UTC))
    assert _interface_clock_offset(owner) == -10
    assert _interface_clock_attributes(owner)["read_at"] == "2026-07-24T12:00:10+00:00"
    assert _interface_clock_attributes(owner)["source"] == "INFO/Interface/Date"


def test_most_recent_verified_clock_source_wins():
    owner = _owner(_info(), status="2026-07-24T13:00:00Z", read_at=datetime(2026, 7, 24, 13, 0, 5, tzinfo=UTC))
    assert _interface_clock_offset(owner) == -5
    assert _interface_clock_attributes(owner)["source"] == "STATUS/Interface/Date"


@pytest.mark.parametrize("info", [
    SimpleNamespace(interface_date="2026-07-24T12:00:00Z", interface_date_observed_at=None),
    SimpleNamespace(interface_date="2026-07-24T12:00:00", interface_date_observed_at="2026-07-24T12:00:10Z"),
    SimpleNamespace(interface_date="2026-07-24T12:00:00Z", interface_date_observed_at="2026-07-24T12:00:10"),
    SimpleNamespace(interface_date="garbage", interface_date_observed_at="2026-07-24T12:00:10Z"),
])
def test_incomplete_or_unverified_info_clock_stays_unknown(info):
    assert _interface_clock_offset(_owner(info)) is None
