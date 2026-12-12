"""One-element motor coordinates retain the existing whole-gate position."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.nice_bidiwifi.entities.motor_cover import setup_motor_covers
from custom_components.nice_bidiwifi.protocol.t4.dmp import build_dmp_read_frame
from custom_components.nice_bidiwifi.protocol.t4.info import DmpInfo
from tests.test_client import _client, _dmp_response


def _position_client(*, width=1, order="big", reverse=False, counts=(1, 1, 1), wrong_echo=False, virtual=False):
    client = _client()
    raw_values = {0x11: 1000, 0x18: 0 if reverse else 2000, 0x19: 2000 if reverse else 0}
    for parameter, count in zip(raw_values, counts, strict=True):
        info = DmpInfo(2, 37 if virtual else 0, 20 if virtual else 4, (0x80 | width) if count else 1,
            minimum=0, maximum=65535, step=24, array_size=count or None, byte_order=order)
        client.parameters.record_info(client.parameters.address(4, parameter), info)
    calls = []

    def exchange(protocol, payload, *args):
        group, parameter = payload[9:11]
        calls.append((group, parameter, payload))
        if parameter in raw_values:
            info = client.parameters.info_for(client.parameters.address(group, parameter))
            data = raw_values[parameter].to_bytes(2, order)
            if info.indexed and all(c in (0, 1) for c in counts):
                assert payload == build_dmp_read_frame(0, 3, 4, parameter, 0, index_size=width)
                data = (1 if wrong_echo else 0).to_bytes(width, "big") + data
            elif info.indexed:
                data = b"\x00" + data + b"\x01" + data
            return b"<Response/>", [_dmp_response(group, parameter, data)]
        if (group, parameter) == (4, 0x10):
            return b"<Response/>", [_dmp_response(group, parameter, (1000).to_bytes(2, "big"))]
        return b"<Response/>", [_dmp_response(group, parameter, b"\x01")]

    client._t4_request_locked = exchange
    return client, calls


@pytest.mark.parametrize("width", [1, 2, 3])
@pytest.mark.parametrize("order", ["big", "little"])
@pytest.mark.parametrize("reverse", [False, True])
def test_single_motor_index_zero_is_decoded_as_main_position(width, order, reverse):
    client, calls = _position_client(width=width, order=order, reverse=reverse)
    status = client._read_status_locked()
    assert status.position == 50
    assert status.current_position == 1000
    assert client.parameters.info_for(client.parameters.address(4, 0x11)).indexed
    assert client.parameters.observation_for(client.parameters.address(4, 0x11, index=0)).raw_value == 1000
    assert len(calls) == 4
    assert {"04/11", "04/18", "04/19"}.issubset(status.fresh_registers)


def test_scalar_and_single_indexed_coordinates_can_form_one_coherent_gate():
    client, _ = _position_client(counts=(1, 0, 1))
    assert client._read_status_locked().position == 50


def test_unrelated_indexed_maximum_does_not_hide_explicit_scalar_coordinates():
    client, _ = _position_client(counts=(0, 0, 0))
    client.parameters.record_info(client.parameters.address(4, 0x12),
        DmpInfo(2, 0, 4, 0x81, minimum=0, maximum=65535, step=1, array_size=2))
    assert client._read_status_locked().position == 50


def test_multi_motor_coordinates_are_not_averaged_or_folded_into_main_cover():
    client, _ = _position_client(counts=(2, 2, 2))
    status = client._read_status_locked()
    assert status.position is None
    assert status.current_position is None


def test_wrong_index_echo_cannot_reuse_previous_single_motor_position():
    client, _ = _position_client(wrong_echo=True)
    assert client._read_status_locked().position is None


def test_single_motor_projection_does_not_create_an_extra_motor_cover():
    owner = SimpleNamespace(controller_menu=SimpleNamespace(enabled=True),
        motor_control=SimpleNamespace(motor_count=1), async_add_listener=lambda _: lambda: None)
    entry = SimpleNamespace(async_on_unload=Mock())
    add = Mock()
    remove = setup_motor_covers(owner, entry, add)
    assert callable(remove)
    add.assert_not_called()


def test_metadata_change_during_single_motor_poll_invalidates_projection():
    client, _ = _position_client()
    original = client._t4_request_locked
    changed = False

    def exchange(protocol, payload, *args):
        nonlocal changed
        result = original(protocol, payload, *args)
        if payload[10] == 0x19 and not changed:
            changed = True
            info = client.parameters.info_for(client.parameters.address(4, 0x11))
            client.parameters.record_info(client.parameters.address(4, 0x11), replace(info, array_size=2))
        return result

    client._t4_request_locked = exchange
    status = client._read_status_locked()
    assert status.position is None
    assert status.registers["Position/Invalid"] == "coordinate_metadata_changed"


@pytest.mark.parametrize("count", [0, 1])
def test_virtual_position_ratio_is_acquired_without_pro_controls(count):
    client, calls = _position_client(counts=(count, count, count), virtual=True)
    assert client.parameters.position_ratio() is None
    assert client._read_status_locked().position == 50
    assert client.parameters.position_ratio() == 1000
    assert sum((group, parameter) == (4, 0x10) for group, parameter, _ in calls) == 1
    assert client._read_status_locked().position == 50
    assert sum((group, parameter) == (4, 0x10) for group, parameter, _ in calls) == 1


def test_missing_virtual_ratio_is_not_probed_again_on_every_status_tick():
    client, calls = _position_client(virtual=True)
    original = client._t4_request_locked

    def exchange(protocol, payload, *args):
        if payload[9:11] == b"\x04\x10":
            calls.append((4, 0x10, payload))
            return b"<Response/>", []
        return original(protocol, payload, *args)

    client._t4_request_locked = exchange
    assert client._read_status_locked().position is None
    assert client._read_status_locked().position is None
    assert sum((group, parameter) == (4, 0x10) for group, parameter, _ in calls) == 1


def test_undiscovered_indexed_payload_is_not_a_scalar_position():
    from custom_components.nice_bidiwifi.protocol.t4.dmp import DmpResponse
    from custom_components.nice_bidiwifi.protocol.t4.status import (
        status_from_dmp_registers,
    )
    registers = {"04/18": DmpResponse(plain_hex="", group=4, parameter=0x18,
        operation=0x19, value=bytes.fromhex("01 0c 2c"))}
    assert status_from_dmp_registers(registers).open_position is None


def test_typed_three_byte_scalar_position_remains_supported():
    from custom_components.nice_bidiwifi.protocol.t4.dmp import DmpResponse
    from custom_components.nice_bidiwifi.protocol.t4.status import (
        status_from_dmp_registers,
    )
    info = DmpInfo(3, 0, 4, 1, minimum=0, maximum=1000000, step=1)
    registers = {f"04/{p:02X}": DmpResponse(plain_hex="", group=4, parameter=p,
        operation=0x19, value=value.to_bytes(3, "big"))
        for p, value in ((0x11, 100000), (0x18, 200000), (0x19, 0))}
    status = status_from_dmp_registers(registers,
        position_metadata={key: info for key in registers})
    assert status.position == 50
    assert status.open_position == 200000
