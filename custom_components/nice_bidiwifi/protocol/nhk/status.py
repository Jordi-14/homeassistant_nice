"""NHK STATUS and CHANGE event parsing."""

from __future__ import annotations

from dataclasses import replace
import xml.etree.ElementTree as ET

from ...errors import NiceProtocolError
from ...models.status import NiceStatus
from ..t4.codec import decrypt_t4_payloads_from_frame
from ..t4.live import (
    CuwifiLiveStatus,
    effective_live_state,
    parse_cuwifi_live_status_payload,
)
from .codec import xml_payload

NHK_DOOR_STATUS = {
    "closed": "closed",
    "close": "closed",
    "open": "open",
    "opened": "open",
    "opening": "opening",
    "closing": "closing",
    "stopped": "stopped",
    "stop": "stopped",
}
NHK_UNKNOWN_DOOR_STATUS = {"unknown", "unknow"}


def status_value(value: str | None) -> str | None:
    """Normalize an NHK DoorStatus value."""
    if not value:
        return None
    return NHK_DOOR_STATUS.get(value.strip().casefold())


def is_unknown_status(value: str | None) -> bool:
    """Return whether the device explicitly reported an unknown state."""
    return bool(value and value.strip().casefold() in NHK_UNKNOWN_DOOR_STATUS)


def bool_value(value: str | None) -> bool | None:
    """Normalize an NHK boolean value."""
    if value is None:
        return None
    normalized = value.strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return None


def _status_device(root: ET.Element, device_id: int) -> ET.Element | None:
    if root.tag == "Device" and root.get("id") in {None, str(device_id)}:
        return root
    device = root.find(f".//Device[@id='{device_id}']")
    if device is not None:
        return device
    return next((node for node in root.iter("Device") if node.get("id") is None), None)


def _child_text(node: ET.Element | None, path: str) -> str | None:
    if node is None:
        return None
    value = node.findtext(path)
    return value.strip() if value and value.strip() else None


# STATUS fields kept as raw text: module clock (local time, no zone) and the two event counters.
NHK_STATUS_FIELDS = {
    "NHK/InterfaceDate": "./Interface/Date",
    "NHK/InterfaceLastEvent": "./Interface/Events/LastEvent",
}


NHK_STATUS_FIELD_KEYS = frozenset({*NHK_STATUS_FIELDS, "NHK/DeviceLastEvent"})


def _status_fields(root: ET.Element, device: ET.Element | None) -> dict[str, str]:
    fields = {key: _child_text(root, path) for key, path in NHK_STATUS_FIELDS.items()}
    fields["NHK/DeviceLastEvent"] = _child_text(device, "./Events/LastEvent")
    return {key: value for key, value in fields.items() if value is not None}


def parse_nhk_status_xml(status_xml: str, device_id: int = 1) -> NiceStatus | None:
    """Parse one STATUS or CHANGE XML document."""
    try:
        root = ET.fromstring(status_xml)
    except ET.ParseError as err:
        raise NiceProtocolError(f"Invalid NHK status XML: {err}") from err

    device = _status_device(root, device_id)
    raw_state = _child_text(device, "./Properties/DoorStatus")
    raw_obstruct = _child_text(device, "./Properties/Obstruct")
    if raw_state is None and not list(root.iter("Device")):
        raw_state = _child_text(root, ".//DoorStatus")
    if raw_obstruct is None and not list(root.iter("Device")):
        raw_obstruct = _child_text(root, ".//Obstruct")

    state = status_value(raw_state)
    if raw_state is not None and state is None:
        if not is_unknown_status(raw_state):
            raise NiceProtocolError(f"Unsupported NHK DoorStatus value: {raw_state}")
        obstacle = bool_value(raw_obstruct)
        registers = {"NHK/DoorStatus": raw_state, **_status_fields(root, device)}
        if raw_obstruct is not None:
            registers["NHK/Obstruct"] = raw_obstruct
        return NiceStatus(
            observed_fields=frozenset({"state"} | ({"obstacle"} if raw_obstruct is not None else set())),
            fresh_registers=frozenset(registers),
            state=None,
            position=None,
            current_position=None,
            closed_position=None,
            open_position=None,
            registers=registers,
            obstacle=obstacle,
        )
    if state is None:
        return None

    obstacle = bool_value(raw_obstruct)
    registers = {"NHK/DoorStatus": raw_state or state, **_status_fields(root, device)}
    if raw_obstruct is not None:
        registers["NHK/Obstruct"] = raw_obstruct
    return NiceStatus(
        observed_fields=frozenset({"state"} | ({"obstacle"} if raw_obstruct is not None else set())),
        fresh_registers=frozenset(registers),
        state=state,
        position=None,
        current_position=None,
        closed_position=None,
        open_position=None,
        registers=registers,
        obstacle=obstacle,
    )


def merge_cuwifi_live_status(
    status: NiceStatus | None,
    live_status: CuwifiLiveStatus,
) -> NiceStatus:
    """Merge one CU_WIFI live T4 status into an NHK status snapshot."""
    if status is None:
        status = NiceStatus(
            state=None,
            position=None,
            current_position=None,
            closed_position=None,
            open_position=None,
            registers={},
        )
    registers = dict(status.registers)
    if live_status.state is not None:
        registers["NHK/T4Status"] = live_status.state
        registers["NHK/T4StatePayloadKind"] = live_status.state_payload_kind or live_status.payload_kind
        registers["NHK/T4StatusPayload"] = live_status.payload_hex
    if live_status.position is not None:
        registers["NHK/T4InstantPosition"] = str(round(live_status.position))
        registers["NHK/T4InstantPositionPayload"] = live_status.payload_hex
    if live_status.raw_position is not None:
        registers["NHK/T4InstantPositionRaw"] = str(live_status.raw_position)
        registers["NHK/T4InstantPositionPayload"] = live_status.payload_hex
    if live_status.position_scale is not None:
        registers["NHK/T4InstantPositionScale"] = live_status.position_scale
    if live_status.raw_position is not None and live_status.position_scale is not None:
        registers["NHK/T4LatestPositionRaw"] = str(live_status.raw_position)
        registers["NHK/T4LatestPositionScale"] = live_status.position_scale
    registers["NHK/T4PayloadKind"] = live_status.payload_kind

    position = live_status.position if live_status.position is not None else status.position
    applied_live_state = effective_live_state(live_status)
    state = applied_live_state or status.state
    if (
        live_status.state is not None
        and applied_live_state is None
        and live_status.state != status.state
    ):
        registers["NHK/T4StatusIgnored"] = "04/40_position_only"
    observed = set(status.observed_fields or ())
    if applied_live_state is not None:
        observed.add("state")
    if live_status.position is not None:
        observed.add("position")
    return replace(status, state=state, position=position, registers=registers,
                   observed_fields=frozenset(observed), fresh_registers=frozenset(registers))


def parse_nhk_status_frames(frames: list[bytes], device_id: int = 1) -> NiceStatus:
    """Parse the matched STATUS response and adjacent change frames."""
    status: NiceStatus | None = None
    for frame in frames:
        parsed = parse_nhk_status_xml(xml_payload(frame), device_id)
        if parsed is not None:
            # a CHANGE after the STATUS reply has no clock or counters: keep the STATUS ones
            position_keys = {
                "NHK/T4InstantPosition", "NHK/T4InstantPositionRaw", "NHK/T4InstantPositionScale",
                "NHK/T4InstantPositionPayload", "NHK/T4LatestPositionRaw", "NHK/T4LatestPositionScale",
            }
            kept = {k: v for k, v in (status.registers if status else {}).items()
                    if k in NHK_STATUS_FIELD_KEYS or k in position_keys}
            observed = set(parsed.observed_fields or ())
            position = parsed.position
            if status is not None and "position" not in observed and "position" in (status.observed_fields or ()):
                observed.add("position")
                position = status.position
            status = replace(parsed, position=position, registers={**kept, **parsed.registers},
                             observed_fields=frozenset(observed),
                             fresh_registers=frozenset(kept) | (parsed.fresh_registers or frozenset()))
        for plain in decrypt_t4_payloads_from_frame(frame):
            live_status = parse_cuwifi_live_status_payload(plain)
            # event-only frames (no state or position) must not touch the gate status
            if live_status is not None and (live_status.affects_gate_status or live_status.raw_position is not None):
                status = merge_cuwifi_live_status(status, live_status)
    if status is None:
        raise NiceProtocolError(
            "NHK STATUS response did not include DoorStatus or CU_WIFI T4 status"
        )
    return status
