"""Partial targets and raw compatibility bounds use their own coordinate units."""

from dataclasses import replace

import pytest

from custom_components.nice_bidiwifi.coordinator import NiceBidiDataUpdateCoordinator
from custom_components.nice_bidiwifi.errors import NiceParameterError
from custom_components.nice_bidiwifi.number import NUMBERS, NiceBidiNumber
from custom_components.nice_bidiwifi.parameters import ParameterRepository
from custom_components.nice_bidiwifi.protocol.t4.actions import (
    DEP_ACTION_PARTIAL_OPEN_1,
)
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo
from custom_components.nice_bidiwifi.protocol.t4.settings import PARTIAL_OPEN_1_POSITION
from tests.conftest import FakeCoordinator, config_entry, make_status

SETTING = PARTIAL_OPEN_1_POSITION
TENTH_CM = DmpInfo(2, 0, 21, 0x11, minimum=0, maximum=20000, step=1, scale=10)
CM = replace(TENTH_CM, flags=1, scale=None)


def repository_with_units(endpoint=TENTH_CM, target=CM):
    repository = ParameterRepository()
    for parameter, info in ((0x12, endpoint), (0x18, endpoint), (0x19, endpoint), (0x21, target)):
        repository.record_info(repository.address(4, parameter), info)
    return repository


def entity_for(repository, status):
    owner = FakeCoordinator()
    owner.parameters = repository
    owner.setting_info = repository.setting_info
    owner.data = status
    description = next(x for x in NUMBERS if x.setting == SETTING)
    return NiceBidiNumber(owner, config_entry(), description)


def test_partial_preview_uses_target_scale_and_raw_service_api_stays_raw():
    repository = repository_with_units()
    status = make_status(state="open", partial_open_1_position=500,
                         open_position=10000, max_open_position=12000)
    owner = FakeCoordinator()
    owner.parameters, owner.data = repository, status
    assert NiceBidiDataUpdateCoordinator._partial_open_target_position(owner, DEP_ACTION_PARTIAL_OPEN_1) == 50
    assert repository.dynamic_maximum(SETTING, status) == 1200
    entity = entity_for(repository, status)
    assert entity.native_value == 500
    assert entity.native_max_value == 1200
    prepared = repository.prepare_write(SETTING, 500, dynamic_max=repository.dynamic_maximum(SETTING, status))
    assert prepared.value == 500 and prepared.payload == (500).to_bytes(2, "big")


def test_opposite_scale_does_not_artificially_limit_partial_editor_to_ten_percent():
    repository = repository_with_units(endpoint=CM, target=TENTH_CM)
    status = make_status(state="open", partial_open_1_position=5000,
                         open_position=1000, max_open_position=1000)
    assert repository.partial_open_percent(0x21, status) == 50
    maximum = repository.dynamic_maximum(SETTING, status)
    assert maximum == 10000
    entity = entity_for(repository, status)
    assert entity.native_max_value == maximum
    assert entity.available
    assert repository.prepare_write(SETTING, 5000, dynamic_max=maximum).value == 5000
    with pytest.raises(NiceParameterError, match="between"):
        repository.prepare_write(SETTING, 10001, dynamic_max=maximum)


def test_reverse_axis_and_fractional_maximum_are_bounded_in_target_raw_units():
    repository = repository_with_units(endpoint=replace(TENTH_CM, scale=3), target=CM)
    status = make_status(state="open", partial_open_1_position=500,
                         open_position=0, closed_position=3001, max_open_position=0)
    assert repository.partial_open_percent(0x21, status) == pytest.approx(50.0166611)
    assert repository.dynamic_maximum(SETTING, status) == 1000


@pytest.mark.parametrize("metadata", ["partial", "incompatible"])
def test_unknown_unit_relationship_does_not_create_a_writable_guessed_bound(metadata):
    repository = ParameterRepository()
    repository.record_info(repository.address(4, 0x21), CM)
    if metadata == "incompatible":
        for parameter in (0x12, 0x18, 0x19):
            repository.record_info(repository.address(4, parameter), replace(CM, function=23))
    status = make_status(state="open", partial_open_1_position=500,
                         open_position=1000, max_open_position=1200)
    assert repository.partial_open_percent(0x21, status) is None
    with pytest.raises(NiceParameterError, match="cannot be converted"):
        repository.dynamic_maximum(SETTING, status)
    assert not entity_for(repository, status).available


def test_no_metadata_keeps_legacy_raw_coordinate_behavior():
    repository = ParameterRepository()
    status = make_status(state="open", partial_open_1_position=500,
                         open_position=1000, max_open_position=1200)
    assert repository.partial_open_percent(0x21, status) == 50
    assert repository.dynamic_maximum(SETTING, status) == 1200
    assert entity_for(repository, status).native_max_value == 1200


def test_missing_maximum_format_uses_compatible_open_endpoint_instead():
    repository = repository_with_units()
    repository.record_info(repository.address(4, 0x12), None)
    status = make_status(state="open", partial_open_1_position=500,
                         open_position=10000, max_open_position=12000)
    assert repository.dynamic_maximum(SETTING, status) == 1000


def test_maximum_uses_typed_little_endian_observation_instead_of_legacy_uint():
    repository = repository_with_units()
    repository.record_info(repository.address(4, 0x12), replace(TENTH_CM, byte_order="little"))
    data = (12000).to_bytes(2, "little")
    repository.observe(repository.address(4, 0x12), data)
    status = make_status(state="open", open_position=10000, max_open_position=int.from_bytes(data, "big"))
    assert repository.dynamic_maximum(SETTING, status) == 1200


def test_single_motor_indexed_settings_use_index_zero_without_averaging():
    repository = repository_with_units()
    values = {0x12: 12000, 0x18: 10000, 0x19: 0, 0x21: 500}
    for parameter, value in values.items():
        info = repository.info_for(repository.address(4, parameter))
        repository.record_info(repository.address(4, parameter), replace(info, flags=info.flags | 0x80, array_size=1))
        repository.observe(repository.address(4, parameter, index=0), b"\0" + value.to_bytes(2, "big"))
    status = make_status(state="open", partial_open_1_position=None,
                         open_position=10000, max_open_position=12000)
    assert repository.partial_open_percent(0x21, status) == 50
    assert repository.dynamic_maximum(SETTING, status) == 1200



def test_a_converted_limit_with_no_legal_raw_value_does_not_expose_an_empty_editor():
    repository = repository_with_units(endpoint=CM, target=replace(CM, minimum=5))
    status = make_status(state="open", partial_open_1_position=10,
                         open_position=0, closed_position=0, max_open_position=0)
    with pytest.raises(NiceParameterError, match="contradicts"):
        repository.dynamic_maximum(SETTING, status)
    entity = entity_for(repository, status)
    assert not entity.available
    assert entity.native_min_value <= entity.native_max_value


def test_index_zero_maximum_is_used_even_when_legacy_scalar_maximum_is_absent():
    repository = repository_with_units()
    indexed = replace(TENTH_CM, flags=0x91, array_size=1)
    repository.record_info(repository.address(4, 0x12), indexed)
    repository.observe(repository.address(4, 0x12, index=0), b"\x00" + (12300).to_bytes(2, "big"))
    status = make_status(open_position=10000, max_open_position=None, closed_position=0)
    assert repository.dynamic_maximum(SETTING, status) == 1230
    assert entity_for(repository, status).native_max_value == 1230
