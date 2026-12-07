"""Native INFO interpretation, catalog coverage, real HA services and motor telemetry."""

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component

from custom_components.nice_bidiwifi.app_parameter_data import APP_SCALAR_PARAMETERS
from custom_components.nice_bidiwifi.controller_catalog import PARAMETERS_BY_KEY
from custom_components.nice_bidiwifi.entities.configuration import (
    ConfigurationSensor,
    configuration_controls,
)
from custom_components.nice_bidiwifi.errors import NiceParameterError
from custom_components.nice_bidiwifi.parameters import ParameterRepository, SupportState
from custom_components.nice_bidiwifi.protocol.t4.codec import dmp_checksum
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo, decode_dmp_info
from custom_components.nice_bidiwifi.protocol.t4.settings import APP_SETTINGS
from custom_components.nice_bidiwifi.protocol.t4.values import ParameterCodec
from tests.conftest import FakeClient, make_status
from tests.native_menu_fixtures import install_menu_fixture
from tests.test_client import _client, _dmp_response
from tests.test_controller_menu import instance
from tests.test_motor_parameters import grant

INFO = DmpInfo(2, 0, 4, 1, minimum=0, maximum=4000, step=1)


def test_all_native_type_translations_match_the_independent_encoder_reference():
    reference = json.loads(
        (Path(__file__).parent / "fixtures/native_info_reference.json").read_text()
    )
    for wire, expected in reference["function_types"].items():
        info = decode_dmp_info(bytes([1, int(wire), 0, 0, 0, 100, 1]))
        assert info.function_type == expected
    for wire, expected in reference["display_formats"].items():
        info = decode_dmp_info(bytes([1, 0, int(wire), 0, 0, 100, 1]))
        assert info.display_format == expected
    assert decode_dmp_info(bytes([1, 0x7F, 4, 0, 0, 100, 1])).function_type is None
    assert decode_dmp_info(bytes([1, 0, 0xFF, 0, 0, 100, 1])).display_format is None


@pytest.mark.parametrize("setting", APP_SETTINGS, ids=lambda s: s.key)
def test_all_77_reviewed_scalar_entries_have_a_guarded_writer(setting):
    repository = ParameterRepository()
    grant(repository, setting, INFO)
    result = repository.prepare_native_write(setting, 3000)
    assert result.address.index is None
    assert result.payload == bytes.fromhex("0b b8")
    assert result.metadata == INFO
    repository.invalidate_menu_permissions()
    with pytest.raises(NiceParameterError, match="permission"):
        repository.prepare_write(setting, 3000)


def test_catalog_is_exactly_the_reviewed_app_menu_set_and_not_arbitrary_registers():
    assert len(APP_SETTINGS) == len(APP_SCALAR_PARAMETERS) == 77
    for symbol, parameter, _local, _alert in APP_SCALAR_PARAMETERS:
        definition = PARAMETERS_BY_KEY[symbol.lower()]
        assert definition.binding == (4, parameter)
        assert definition.setting in APP_SETTINGS
        assert definition.safe_read
        assert not any(
            token in symbol
            for token in ("SEARCH", "DELETE", "RESET", "PASSWORD", "CMD_")
        )


@pytest.mark.parametrize(
    "wire_format,unit",
    [
        (0x0A, "%"),
        (0x10, "min"),
        (0x11, "s"),
        (0x12, "ms"),
        (0x13, "pulses"),
        (0x14, "m"),
        (0x15, "cm"),
        (0x17, "°"),
        (0x18, "N"),
        (0x19, "A"),
        (0x1A, "mA"),
        (0x1B, "V"),
        (0x1C, "mV"),
        (0x1D, "W"),
        (0x1E, "mW"),
    ],
)
def test_units_follow_native_display_format_not_register_guess(wire_format, unit):
    info = replace(INFO, function=wire_format)
    assert ParameterCodec(info).unit == unit


def test_native_info_translates_wire_codes_and_keeps_constraint_network_order():
    info = decode_dmp_info(bytes.fromhex("82000a01000003e80002"))
    assert info.function_type == 8 and info.display_format == 20
    assert (info.minimum, info.maximum, info.step, info.byte_order) == (
        0,
        1000,
        2,
        "little",
    )
    assert ParameterCodec(info).decode(bytes.fromhex("2a00")) == (42, 4.2)
    assert decode_dmp_info(bytes.fromhex("020014810200000fa00001")).display_format == 11


def test_signed_numbers_and_valid_minus_one_are_not_unavailable_sentinels():
    info = decode_dmp_info(bytes.fromhex("04000500ffffff9c0000006400000001"))
    assert (info.minimum, info.maximum, info.step) == (-100, 100, 1)
    codec = ParameterCodec(info)
    assert codec.decode(bytes.fromhex("fffffff6")) == (-10, -10)
    assert codec.decode(bytes.fromhex("ffffffff")) == (-1, -1)
    assert codec.encode(-10) == bytes.fromhex("fffffff6")
    repository = ParameterRepository()
    grant(repository, APP_SETTINGS[0], info)
    assert repository.prepare_write(APP_SETTINGS[0], -10).payload == bytes.fromhex(
        "fffffff6"
    )


def test_index_lists_and_key_lists_use_different_wire_values():
    info = decode_dmp_info(bytes.fromhex("0100f641020001"))
    codec = ParameterCodec(info)
    assert codec.options == (("0: None", 0), ("1: Radio", 1))
    assert codec.encode(1) == b"\x01"
    keyed = ParameterCodec(decode_dmp_info(bytes.fromhex("0100f661020019")))
    assert keyed.options == (("0: None", 0), ("25: Oview", 25))
    assert keyed.encode(25) == b"\x19"


def test_extended_output_options_use_the_app_wire_value_not_its_enum_index():
    codec = ParameterCodec(
        replace(
            INFO,
            size=1,
            function=0xF4,
            flags=0x61,
            options=(24, 25),
            minimum=None,
            maximum=None,
            step=None,
        )
    )
    assert codec.options == (("24: Out loop 1", 24), ("25: Out loop 2", 25))
    assert codec.encode(25) == b"\x19"


@pytest.mark.parametrize("keyed", [False, True])
def test_string_option_lists_round_trip_their_declared_keys(keyed):
    flags = 0x61 if keyed else 0x41
    info = decode_dmp_info(bytes([1, 0, 8, flags, 2]) + b"one\0two\0")
    codec = ParameterCodec(info)
    value = "two" if keyed else 1
    assert codec.encode(value) == (b"two" if keyed else b"\x01")
    assert codec.decode(codec.encode(value)) == (value, value)
    with pytest.raises(NiceParameterError):
        codec.encode("not in the list")


def test_text_and_bit_values_are_readable_but_procedures_and_secrets_are_not():
    text = ParameterCodec(DmpInfo(12, 3, 7, 0))
    assert text.decode(b"controller\0") == ("controller", "controller")
    assert text.write_reason is not None
    bits = ParameterCodec(replace(INFO, function=2))
    assert bits.decode(b"\x00\x05") == (5, 5)
    assert bits.decode(b"\xff\xff") == (65535, 65535)
    for function in (0x0E, 0x0F, 0x30, 0x80, 0x82):
        codec = ParameterCodec(replace(INFO, data_format=function))
        assert not codec.readable and codec.write_reason


def test_native_string_list_consumes_the_remainder_and_preserves_empty_labels():
    info = decode_dmp_info(bytes([1, 0, 8, 0x41, 8]) + b"one\0two\0")
    assert info.string_choices == ("one", "two")
    empty = decode_dmp_info(bytes([1, 0, 8, 0x41, 3]) + b"one\0\0two\0")
    assert empty.string_choices == ("one", "", "two")


def test_variable_width_text_and_choice_lists_do_not_require_a_fake_numeric_size():
    text = ParameterCodec(DmpInfo(0, 3, 7, 0))
    assert text.decode(b"text") == ("text", "text")
    info = decode_dmp_info(bytes([0, 0, 8, 0x41, 2]) + b"one\0two\0")
    codec = ParameterCodec(info)
    assert codec.encode(1) == b"\x01" and codec.decode(b"\x01") == (1, 1)
    assert (
        ParameterCodec(
            replace(INFO, function=0xF6, flags=0x61, options=(0, 25))
        ).encode(25)
        == b"\x19"
    )


def test_secret_typed_values_never_appear_in_diagnostics():
    repository = ParameterRepository()
    address = repository.address(4, 0x5E)
    repository.record_info(address, DmpInfo(12, 0x0F, 7, 0))
    repository.observe(address, b"secret-value")
    assert "secret-value" not in str(repository.diagnostics())
    assert repository.diagnostics()[address.key]["raw"] is None
    repository.record_info(address, DmpInfo(12, 0x0F, 0xFF, 0))
    assert "secret-value" not in str(repository.diagnostics())
    assert repository.diagnostics()[address.key]["raw"] is None


def test_virtual_positions_use_the_controller_ratio_and_exact_inverse_conversion():
    info = replace(INFO, data_format=0x25, function=0x14, flags=0x11, scale=20)
    with pytest.raises(NiceParameterError, match="ratio"):
        ParameterCodec(info).engineering(100)
    codec = ParameterCodec(info, transformation_ratio=10)
    assert codec.decode(b"\x00\x7d") == (125, 12.5)
    assert codec.unit == "m" and codec.to_raw(12.5) == 125
    with pytest.raises(NiceParameterError, match="exactly"):
        codec.to_raw(12.55)


def test_native_percentage_and_absolute_percentage_formats_are_distinct():
    relative = ParameterCodec(replace(INFO, function=0x0A, maximum=255))
    absolute = ParameterCodec(replace(INFO, function=0x0B, maximum=255))
    assert relative.decode(bytes.fromhex("0080")) == (128, 128 * 100 / 255)
    assert absolute.decode(bytes.fromhex("0080")) == (128, 128)
    assert relative.to_raw(128 * 100 / 255) == 128
    with pytest.raises(NiceParameterError, match="exactly"):
        relative.to_raw(50)


@pytest.mark.parametrize(
    "info,value,expected",
    [
        (
            DmpInfo(4, 0, 5, 1, minimum=-100, maximum=100, step=1),
            -10,
            bytes.fromhex("fffffff6"),
        ),
        (
            DmpInfo(4, 0, 5, 1, minimum=-100, maximum=100, step=1, byte_order="little"),
            -10,
            bytes.fromhex("f6ffffff"),
        ),
        (decode_dmp_info(bytes([1, 0, 8, 0x61, 2]) + b"one\0two\0"), "two", b"two"),
    ],
)
def test_real_client_encodes_typed_values_without_an_unsigned_integer_assumption(
    monkeypatch, info, value, expected
):
    client = _client()
    grant(client.parameters, APP_SETTINGS[0], info)
    prepared = client.parameters.prepare_write(APP_SETTINGS[0], value)
    frames = []
    ack = bytearray(_dmp_response(4, APP_SETTINGS[0].parameter, b""))
    ack[11] = 0x29
    ack[-2] = dmp_checksum(*ack[9:-2])
    monkeypatch.setattr(
        client,
        "_t4_request_locked",
        lambda protocol, frame, *args: (
            frames.append(frame) or b"<Response/>",
            [bytes(ack)],
        ),
    )
    monkeypatch.setattr(
        client, "_run_command_once", lambda operation, **kwargs: operation()
    )
    client.write_parameter(prepared)
    assert prepared.payload == expected
    assert frames[0][14:-2] == expected


class TypedClient(FakeClient):
    def __init__(self):
        super().__init__()
        self.dmp_info = {}
        self.values = {}
        self.vector = [100, 200, 300]
        self.index_reads = []
        self.prepared = []

    def read_dmp_value(self, group, parameter, **kwargs):
        return self.values.get((group, parameter))

    def read_dmp_indexed(self, group, parameter, index, **kwargs):
        self.index_reads.append(index)
        return bytes([index]) + self.vector[index].to_bytes(2, "big")

    def write_parameter(self, prepared, *, before_dispatch=None):
        if before_dispatch:
            before_dispatch()
        self.prepared.append(prepared)
        self.values[(prepared.setting.group, prepared.setting.parameter)] = (
            prepared.payload
        )


async def owner_for(
    hass, monkeypatch, symbol="ctrl_acceleration", info=INFO, raw=b"\x00\x14"
):
    owner = await instance(hass)
    owner.client = TypedClient()
    await owner.access.async_refresh()
    monkeypatch.setattr(owner.configuration, "schedule_pro_metadata", lambda: None)
    definition = PARAMETERS_BY_KEY[symbol]
    parameter = definition.binding[1]
    owner.client.dmp_info[(4, parameter)] = info
    owner.client.values[(4, parameter)] = raw
    owner.parameters.record_info(owner.parameters.address(4, parameter), info)
    owner.parameters.observe(owner.parameters.address(4, parameter), raw)
    install_menu_fixture(owner, bytes([0x70, parameter]))
    await owner.controller_menu.async_refresh()
    return owner, definition


async def test_real_ha_acceleration_control_is_writable_with_controller_ranges(
    hass, monkeypatch
):
    owner, definition = await owner_for(hass, monkeypatch)
    numbers = [
        x
        for x in configuration_controls(owner, owner.config_entry, "number")
        if x.definition == definition
    ]
    assert len(numbers) == 1
    assert await async_setup_component(hass, "number", {})
    component = hass.data["number"]
    try:
        await component.async_add_entities(numbers)
        await hass.async_block_till_done()
        entity_id = numbers[0].entity_id
        assert hass.states.get(entity_id).state == "20"
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": entity_id, "value": 3000},
            blocking=True,
        )
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).state == "3000"
        assert len(owner.client.prepared) == 1
        assert str(owner.command_executor.last_result.verification) == "verified"
    finally:
        await component.async_remove_entity(numbers[0].entity_id)
        await owner.async_shutdown()


async def test_pro_alias_uses_full_controller_range_without_changing_legacy_raw_contract(
    hass, monkeypatch
):
    from custom_components.nice_bidiwifi.protocol.t4.settings import OPENING_FORCE

    info = replace(INFO, function=0x0A, maximum=1000)
    owner, definition = await owner_for(
        hass, monkeypatch, "ctrl_force_opening", info, bytes.fromhex("0064")
    )
    try:
        view = owner.configuration.view(definition.key)
        assert (view.value, view.minimum, view.maximum, view.unit) == (10, 0, 100, "%")
        await owner.configuration.async_write(definition.key, 50)
        assert owner.client.prepared[0].value == 500
        assert owner.client.prepared[0].setting != OPENING_FORCE
        with pytest.raises(NiceParameterError):
            owner.parameters.prepare_write(OPENING_FORCE, 500)
    finally:
        await owner.async_shutdown()


async def test_string_key_select_and_signed_setting_use_the_shared_backend(
    hass, monkeypatch
):
    info = decode_dmp_info(bytes([1, 0, 8, 0x61, 2]) + b"one\0two\0")
    owner, definition = await owner_for(hass, monkeypatch, info=info, raw=b"one")
    try:
        selects = [
            x
            for x in configuration_controls(owner, owner.config_entry, "select")
            if x.definition == definition
        ]
        await selects[0].async_select_option(selects[0].options[1])
        assert owner.client.prepared[0].payload == b"two"
        assert str(owner.command_executor.last_result.verification) == "verified"
    finally:
        await owner.async_shutdown()


async def test_changed_metadata_blocks_a_stale_control_before_any_write(
    hass, monkeypatch
):
    owner, definition = await owner_for(hass, monkeypatch)
    owner.client.dmp_info[definition.binding] = replace(INFO, maximum=3500)
    try:
        with pytest.raises(HomeAssistantError, match="metadata changed"):
            await owner.configuration.async_write(definition.key, 3000)
        assert owner.client.prepared == []
    finally:
        await owner.async_shutdown()


async def test_virtual_position_write_refreshes_ratio_and_rejects_a_changed_conversion(
    hass, monkeypatch
):
    info = replace(INFO, data_format=0x25, function=0x14)
    owner, definition = await owner_for(hass, monkeypatch, info=info, raw=b"\x00\x7d")
    owner.parameters.record_position_ratio(b"\x0a")
    owner.client.values[(4, 0x10)] = b"\x0a"
    try:
        assert owner.configuration.view(definition.key).value == 12.5
        await owner.configuration.async_write(definition.key, 15)
        assert owner.client.prepared[0].value == 150
        owner.client.values[(4, 0x10)] = b"\x14"
        with pytest.raises(HomeAssistantError, match="ratio changed"):
            await owner.configuration.async_write(definition.key, 16)
        assert len(owner.client.prepared) == 1
    finally:
        await owner.async_shutdown()


async def test_live_current_positions_are_read_only_dynamic_motors_during_movement(
    hass, monkeypatch
):
    info = replace(INFO, data_format=0x24, function=0x13, flags=0x81, array_size=3)
    owner, definition = await owner_for(
        hass, monkeypatch, "ctrl_position_current", info
    )
    owner.async_set_updated_data(
        make_status(
            state="opening",
            position=None,
            current_position=None,
            open_position=None,
            closed_position=None,
        )
    )
    sensors = [
        ConfigurationSensor(owner, owner.config_entry, definition, index=i)
        for i in range(3)
    ]
    assert await async_setup_component(hass, "sensor", {})
    component = hass.data["sensor"]
    try:
        await component.async_add_entities(sensors)
        await hass.async_block_till_done()
        owner.configuration._telemetry_tick(datetime.now(UTC))
        await owner.configuration._telemetry_task
        await hass.async_block_till_done()
        assert [hass.states.get(x.entity_id).state for x in sensors] == [
            "100",
            "200",
            "300",
        ]
        assert [x.name for x in sensors] == [
            "Current position M1",
            "Current position M2",
            "Current position M3",
        ]
        owner.client.vector = [110, 220, 330]
        owner.configuration._last_attempt.pop(definition.key, None)
        owner.configuration._telemetry_tick(datetime.now(UTC))
        await owner.configuration._telemetry_task
        await hass.async_block_till_done()
        assert [hass.states.get(x.entity_id).state for x in sensors] == [
            "110",
            "220",
            "330",
        ]
        assert owner.data.position is None and owner.client.prepared == []
        owner.async_set_updated_data(make_status(state="stopped", position=None))
        with pytest.raises(HomeAssistantError, match="Read-only"):
            await owner.configuration.async_write(definition.key, 200, index=1)
        owner.parameters.record_support(
            owner.parameters.address(4, 0x11, index=1), "get", SupportState.UNSUPPORTED
        )
        owner.async_set_updated_data(make_status(state="opening", position=None))
        owner.client.index_reads.clear()
        owner.configuration._last_attempt.pop(definition.key, None)
        owner.configuration._telemetry_tick(datetime.now(UTC))
        await owner.configuration._telemetry_task
        assert owner.client.index_reads == [0, 2]
    finally:
        for sensor in sensors:
            await component.async_remove_entity(sensor.entity_id)
        assert owner.configuration._remove_telemetry_tick is None
        await owner.async_shutdown()


@pytest.mark.parametrize(
    "condition", ["polling_disabled", "unhealthy", "installer_busy"]
)
async def test_live_telemetry_respects_polling_health_and_procedure_ownership(
    hass, monkeypatch, condition
):
    owner, definition = await owner_for(
        hass,
        monkeypatch,
        "ctrl_position_current",
        replace(INFO, data_format=0x24, function=0x13, flags=0x81, array_size=3),
    )
    owner.configuration._watched[definition.key] = 1
    try:
        if condition == "polling_disabled":
            hass.config_entries.async_update_entry(
                owner.config_entry, pref_disable_polling=True
            )
        elif condition == "unhealthy":
            owner.last_update_success = False
        else:
            monkeypatch.setattr(
                owner.lifecycle, "block_reason", lambda: "Installer owns the session"
            )
        owner.configuration._telemetry_tick(datetime.now(UTC))
        assert owner.configuration._telemetry_task is None
        assert owner.client.index_reads == []
    finally:
        owner.configuration._watched.clear()
        await owner.async_shutdown()


async def test_late_current_position_reply_is_discarded_after_session_change(
    hass, monkeypatch
):
    info = replace(INFO, data_format=0x24, function=0x13, flags=0x81, array_size=3)
    owner, definition = await owner_for(
        hass, monkeypatch, "ctrl_position_current", info
    )
    original = owner.client.read_dmp_indexed

    def stale(*args, **kwargs):
        value = original(*args, **kwargs)
        owner.observations.invalidate()
        return value

    monkeypatch.setattr(owner.client, "read_dmp_indexed", stale)
    try:
        await owner.configuration.async_refresh_parameter(definition.key)
        assert (
            owner.parameters.observation_for(owner.parameters.address(4, 0x11, index=0))
            is None
        )
        assert owner.client.prepared == []
    finally:
        await owner.async_shutdown()
