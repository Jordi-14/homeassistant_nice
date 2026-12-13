"""Comparable position coordinates use the same contract for polls and live data."""

from dataclasses import replace
from fractions import Fraction

import pytest

from custom_components.nice_bidiwifi.protocol.t4.coordinates import (
    interpret_coordinates,
    live_values_supported,
)
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo

INFO = DmpInfo(2, 0, 4, 1, minimum=0, maximum=10000)
KEYS = ("04/11", "04/18", "04/19")


def metadata(info=INFO):
    return dict.fromkeys(KEYS, info)


@pytest.mark.parametrize(
    ("raw", "percent", "opened", "closed"),
    [((3000, 5000, 1000), 50, 5000, 1000),
     ((3000, 1000, 5000), 50, 1000, 5000),
     ((6000, 5000, 0), 120, 5000, 0)],
)
def test_legacy_coordinates_keep_offsets_reverse_and_unclamped_measurement(raw, percent, opened, closed):
    result = interpret_coordinates(raw, None)
    assert result is not None
    assert result.percent == percent
    assert result.open_in_current_units == opened
    assert result.closed_in_current_units == closed


def test_different_scales_share_one_exact_current_coordinate_system():
    current_info = replace(INFO, flags=0x11, scale=10)
    opening_info = replace(INFO, flags=0x11, scale=20)
    result = interpret_coordinates((1500, 6000, 0), {
        "04/11": current_info, "04/18": opening_info, "04/19": current_info,
    })
    assert result is not None
    assert result.percent == 50
    assert result.open_in_current_units == Fraction(3000)
    assert result.closed_in_current_units == Fraction(0)
    assert result.current == Fraction(150)


def test_fractional_current_unit_endpoint_is_not_rounded_early():
    result = interpret_coordinates((1, 10, 0), {
        "04/11": replace(INFO, flags=0x21, scale=3),
        "04/18": INFO, "04/19": INFO,
    })
    assert result is not None
    assert result.percent == 30
    assert result.open_in_current_units == Fraction(10, 3)


def test_unit_mismatch_cannot_form_a_gate_percentage():
    values = metadata()
    values["04/18"] = replace(INFO, function=20)  # metres, rather than a unitless position
    assert interpret_coordinates((3000, 6000, 0), values) is None


@pytest.mark.parametrize("missing", KEYS)
def test_incomplete_metadata_never_falls_back_to_untyped_numbers(missing):
    values = metadata()
    del values[missing]
    assert interpret_coordinates((3000, 6000, 0), values) is None


@pytest.mark.parametrize("raw", [(None, 1000, 0), (False, 1000, 0), (50.0, 1000, 0), (1, 10, 10)])
def test_missing_non_integer_or_equal_endpoint_values_are_unusable(raw):
    assert interpret_coordinates(raw, None) is None
    assert interpret_coordinates(raw, metadata()) is None


def test_observed_positions_do_not_have_to_match_the_setting_increment():
    info = replace(INFO, step=24)
    result = interpret_coordinates((1001, 2000, 0), metadata(info))
    assert result is not None
    assert result.percent == pytest.approx(50.05)


def test_current_info_limit_is_checked_even_inside_the_travel_endpoints():
    values = metadata()
    values["04/11"] = replace(INFO, maximum=1000)
    # Within 0..2000 travel, but outside the current-position register's own INFO.
    assert interpret_coordinates((1500, 2000, 0), values) is None


@pytest.mark.parametrize("raw", [(-1, 100, 0), (256, 100, 0), (255, 100, 0)])
def test_unsigned_width_and_unavailable_value_are_enforced(raw):
    assert interpret_coordinates(raw, metadata(replace(INFO, size=1, maximum=255))) is None


def test_signed_minus_one_is_a_position_rather_than_the_unsigned_sentinel():
    signed = replace(INFO, size=1, function=5, minimum=-128, maximum=127)
    result = interpret_coordinates((-1, 10, -10), metadata(signed))
    assert result is not None
    assert result.percent == 45
    assert interpret_coordinates((128, 10, -10), metadata(signed)) is None


def test_all_one_hex_value_follows_the_existing_codec_exception():
    info = replace(INFO, size=1, function=3, maximum=255)
    result = interpret_coordinates((128, 255, 0), metadata(info))
    assert result is not None
    assert result.open_in_current_units == 255


@pytest.mark.parametrize("info", [
    replace(INFO, flags=0x81, array_size=2),
    replace(INFO, options=(0, 1)),
    replace(INFO, flags=2),
    replace(INFO, size=16),
    replace(INFO, byte_order="unknown"),
    replace(INFO, minimum=1000, maximum=0),
    replace(INFO, flags=0x11, scale=None),
    replace(INFO, flags=0x31, scale=10),
    replace(INFO, flags=0x21, scale=-1),
])
def test_only_known_scalar_numeric_coordinate_formats_are_interpreted(info):
    assert interpret_coordinates((50, 100, 0), metadata(info)) is None


@pytest.mark.parametrize("ratio", [None, 0, -1, True])
def test_virtual_positions_require_an_available_positive_ratio(ratio):
    virtual = replace(INFO, data_format=37)
    assert interpret_coordinates((3000, 6000, 0), metadata(virtual), ratio) is None


def test_virtual_position_ratio_is_applied_without_changing_raw_target_units():
    virtual = replace(INFO, data_format=37)
    result = interpret_coordinates((3000, 6000, 0), metadata(virtual), 1000)
    assert result is not None
    assert result.percent == 50
    assert result.open_in_current_units == 6000
    assert result.current == 3


def test_decoded_integer_interpretation_is_independent_of_register_byte_order():
    big = interpret_coordinates((3000, 6000, 0), metadata())
    little = interpret_coordinates((3000, 6000, 0), metadata(replace(INFO, byte_order="little")))
    assert big == little


def test_unsigned_live_value_requires_compatible_current_position_representation():
    assert live_values_supported(metadata())
    assert not live_values_supported(None)
    assert not live_values_supported({"04/11": INFO})
    assert not live_values_supported(metadata(replace(INFO, size=4)))
    assert not live_values_supported(metadata(replace(INFO, function=5, minimum=-32768)))
    mixed_width = metadata()
    mixed_width["04/18"] = replace(INFO, size=4)
    assert live_values_supported(mixed_width)
