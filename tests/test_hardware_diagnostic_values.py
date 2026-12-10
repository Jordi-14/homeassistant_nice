"""One native-derived hardware interpretation feeds sensors and diagnostic views.

HardwareDiagnostic::appendToString @0x21adc/0x21c28 uses sign-magnitude for C,
while init @0x21800 selects availability from INFO. The positive paths use
unsigned fields. Reference artifact SHA256:
874d0e1d0ff486a1297b465568f49d73bf55ec411e50589e4ccecec1536a88e0.
"""

from dataclasses import replace

import pytest

from custom_components.nice_bidiwifi.protocol.t4.dmp import DmpResponse
from custom_components.nice_bidiwifi.protocol.t4.io import decode_hardware_diagnostic
from custom_components.nice_bidiwifi.protocol.t4.status import status_from_dmp_registers
from tests.test_io_diagnostics import D2_INFO


def _data(*, temperature=28, voltage=32):
    data = bytearray(28)
    data[8:10] = voltage.to_bytes(2, "big")
    data[14:16] = temperature.to_bytes(2, "big")
    return bytes(data)


def _status(data, info):
    return status_from_dmp_registers(
        {"04/D2": DmpResponse("", 4, 0xD2, value=data)}, hardware_info=info,
    )


@pytest.mark.parametrize(("word", "expected"), [
    (0x001C, 28), (0x0005, 5), (0x8005, -5), (0x8033, -51),
    (0x8000, 0), (0x0000, 0), (0xFFFB, -32763), (0xFFFF, None),
])
def test_primary_and_card_share_native_temperature(word, expected):
    data = _data(temperature=word)
    view = decode_hardware_diagnostic(data, D2_INFO, include_primary=True)
    status = _status(data, D2_INFO)
    assert view.get("motor_temperature") == expected
    assert status.motor_temperature == expected
    assert view["service_voltage"] == status.service_voltage == 32


def test_explicit_unavailable_descriptors_suppress_primary_values():
    info = replace(D2_INFO, values=(0,) * len(D2_INFO.values))
    data = _data(temperature=0, voltage=32)
    assert decode_hardware_diagnostic(data, info, include_primary=True) == {}
    status = _status(data, info)
    assert status.motor_temperature is None
    assert status.service_voltage is None
    assert status.diagnostics_parameters is not None  # Keep the raw evidence.


def test_missing_descriptors_are_unavailable_not_legacy_fallback():
    info = replace(D2_INFO, values=(0x8000,))
    view = decode_hardware_diagnostic(_data(), info, include_primary=True)
    assert view == {"work_time_left": 0}
    status = _status(_data(), info)
    assert status.motor_temperature is None and status.service_voltage is None


def test_installed_zero_measurements_are_not_discarded_as_empty():
    data = bytes(28)
    status = _status(data, D2_INFO)
    assert status.motor_temperature == 0
    assert status.service_voltage == 0
    assert decode_hardware_diagnostic(data, D2_INFO, include_primary=True)["motor_temperature"] == 0


@pytest.mark.parametrize("info", [None, replace(D2_INFO, values=None)])
def test_missing_installation_metadata_retains_raw_nonpercent_compatibility(info):
    data = _data(temperature=0x8005)
    view = decode_hardware_diagnostic(data, info, include_primary=True)
    assert view["motor_temperature"] == _status(data, info).motor_temperature == -5
    assert view["service_voltage"] == 32
    assert "bus_current" not in view
    assert decode_hardware_diagnostic(_data(temperature=0x8000), info, include_primary=True).get("motor_temperature") is None


def test_installed_non_temperature_high_bit_is_unsigned_data():
    data = bytearray(_data(voltage=0x8001))
    data[0:2] = (0x8001).to_bytes(2, "big")
    data[6:8] = (0x8001).to_bytes(2, "big")
    view = decode_hardware_diagnostic(bytes(data), D2_INFO, include_primary=True)
    assert view["work_time_left"] == 32769
    assert view["service_voltage"] == _status(bytes(data), D2_INFO).service_voltage == 32769
    assert "bus_current" in view


def test_known_wrong_descriptor_layout_is_not_guessed():
    info = replace(D2_INFO, size=1)
    assert decode_hardware_diagnostic(_data(), info, include_primary=True) is None
    status = _status(_data(), info)
    assert status.motor_temperature is None and status.service_voltage is None


def test_raw_zero_without_metadata_remains_unknown():
    assert decode_hardware_diagnostic(bytes(28), None, include_primary=True) is None
    assert _status(bytes(28), None).motor_temperature is None
