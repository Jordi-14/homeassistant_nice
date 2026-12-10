"""Parsing for unsolicited NHK change and diagnostic events."""

from __future__ import annotations

from datetime import UTC, datetime
from dataclasses import replace
import xml.etree.ElementTree as ET
import math

from ...errors import NiceProtocolError
from ...models.events import NiceEvent, NiceEventCategory, NiceEventKind
from ..t4.codec import decrypt_t4_payloads_from_frame
from ..t4.live import (
    CuwifiLiveStatus,
    effective_live_state,
    merge_live_event_fields,
    parse_cuwifi_live_status_payload,
)
from .codec import xml_payload
from .status import bool_value, status_value

_MAX_TEXT_LENGTH = 96


def _bounded(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized[:_MAX_TEXT_LENGTH] if normalized else None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _descendant(node: ET.Element, name: str) -> ET.Element | None:
    return next(
        (child for child in node.iter() if _local_name(child.tag) == name),
        None,
    )


def _text(node: ET.Element, name: str) -> str | None:
    child = _descendant(node, name)
    return _bounded(child.text if child is not None else None)


def _integer(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        result = int(value, 10)
        return result if 0 <= result <= 0xFFFFFFFFFFFFFFFF else None
    except ValueError:
        return None


def _number(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except ValueError:
        return None


def _event_kind(root: ET.Element) -> NiceEventKind:
    event_type = (root.get("type") or _local_name(root.tag)).strip().casefold()
    if event_type == "change":
        return NiceEventKind.CHANGE
    if event_type == "diagnostic":
        return NiceEventKind.DIAGNOSTIC
    if "t4" in event_type:
        return NiceEventKind.LIVE_STATUS
    return NiceEventKind.UNKNOWN


def _category(
    *,
    kind: NiceEventKind,
    state: str | None,
    position: float | None,
    obstruction: bool | None,
    basic_diagnostic: str | None,
    cause: str | None,
    advanced_diagnostic: str | None,
    bluebus_error: str | None,
    battery_level: str | None,
    manoeuvre_count: int | None,
    manoeuvre_threshold: int | None,
    manoeuvre_current: float | None,
    reset_cause: str | None,
) -> NiceEventCategory:
    if bluebus_error is not None:
        return NiceEventCategory.BLUEBUS_ERROR
    if reset_cause is not None:
        return NiceEventCategory.RESET
    if battery_level is not None:
        return NiceEventCategory.BATTERY
    if manoeuvre_count is not None or manoeuvre_threshold is not None:
        return NiceEventCategory.MAINTENANCE
    if manoeuvre_current is not None:
        return NiceEventCategory.MOTOR_CURRENT
    if (
        basic_diagnostic is not None
        or cause is not None
        or advanced_diagnostic is not None
        or kind is NiceEventKind.DIAGNOSTIC
    ):
        return NiceEventCategory.DIAGNOSTIC
    if state is not None or position is not None or obstruction is not None:
        return NiceEventCategory.STATE_CHANGE
    return NiceEventCategory.UNKNOWN


def _parse_device_event(
    root: ET.Element,
    device: ET.Element,
    *,
    kind: NiceEventKind,
    received_at: datetime,
    live_status: CuwifiLiveStatus | None,
) -> NiceEvent:
    raw_state = _text(device, "DoorStatus")
    obstruction = bool_value(_text(device, "Obstruct"))
    obstruction_source = "nhk" if obstruction is not None else None
    if obstruction is None and live_status is not None:
        obstruction = live_status.obstruction
        obstruction_source = "t4" if obstruction is not None else None
    basic_diagnostic = _text(device, "BasicDiagnostic")
    cause = _text(device, "CauseCode")
    advanced_diagnostic = _text(device, "AdvDiagnostic")
    relative_timestamp = _text(device, "RelativeTimeStamp")
    bluebus_error = _text(device, "BlueBusErrStatus")
    battery = _descendant(device, "BatteryLevel")
    battery_level = _bounded(battery.text if battery is not None else None)
    battery_device_type = (
        _bounded(battery.get("devType")) if battery is not None else None
    )
    reset = _descendant(device, "CUResetCause")
    reset_cause = _bounded(reset.text if reset is not None else None)
    reset_device_class = _bounded(reset.get("devClass")) if reset is not None else None
    manoeuvre_count = _integer(_text(device, "ManoeuvreCount"))
    manoeuvre_threshold = _integer(_text(device, "ManoeuvreThLimit"))
    manoeuvre_current = _number(_text(device, "ManoeuvreAvgCurrent"))
    state = status_value(raw_state)
    live_state = effective_live_state(live_status) if live_status is not None else None
    if live_state is not None:
        state = live_state
    live_position = live_status.position if live_status is not None else None
    event_kind = (
        NiceEventKind.LIVE_STATUS
        if live_status is not None and live_status.affects_gate_status
        else kind
    )

    return NiceEvent(
        kind=event_kind,
        category=_category(
            kind=event_kind,
            state=state,
            position=live_position,
            obstruction=obstruction,
            basic_diagnostic=basic_diagnostic,
            cause=cause,
            advanced_diagnostic=advanced_diagnostic,
            bluebus_error=bluebus_error,
            battery_level=battery_level,
            manoeuvre_count=manoeuvre_count,
            manoeuvre_threshold=manoeuvre_threshold,
            manoeuvre_current=manoeuvre_current,
            reset_cause=reset_cause,
        ),
        received_at=received_at,
        event_id=_bounded(root.get("id")),
        device_id=_bounded(device.get("id")),
        state=state,
        raw_state=raw_state,
        position=live_position,
        t4_payload_kind=(live_status.payload_kind if live_status is not None else None),
        t4_event_class=live_status.event_class if live_status is not None else None,
        t4_payload_hex=(
            live_status.event_payload_hex if live_status is not None else None
        ),
        t4_state=live_status.state if live_status is not None else None,
        t4_state_payload_kind=live_status.state_payload_kind if live_status is not None else None,
        t4_raw_position=(live_status.raw_position if live_status is not None else None),
        t4_position_scale=(
            live_status.position_scale if live_status is not None else None
        ),
        t4_change_state=live_status.change_state if live_status is not None else None,
        t4_cause=live_status.cause if live_status is not None else None,
        t4_basic_diagnostic=(
            live_status.basic_diagnostic if live_status is not None else None
        ),
        t4_advanced_diagnostic=(
            live_status.advanced_diagnostic if live_status is not None else None
        ),
        t4_command=live_status.command if live_status is not None else None,
        t4_details=live_status.event_details if live_status is not None else None,
        t4_event_description=live_status.event_description
        if live_status is not None
        else None,
        obstruction=obstruction,
        obstruction_source=obstruction_source,
        protocol_timestamp=_text(root, "Timestamp"),
        basic_diagnostic_code=basic_diagnostic,
        cause_code=cause,
        advanced_diagnostic_code=advanced_diagnostic,
        relative_timestamp=relative_timestamp,
        bluebus_error_status=bluebus_error,
        battery_device_type=battery_device_type,
        battery_level_code=battery_level,
        manoeuvre_count=manoeuvre_count,
        manoeuvre_threshold=manoeuvre_threshold,
        manoeuvre_average_current=manoeuvre_current,
        reset_device_class=reset_device_class,
        reset_cause=reset_cause,
    )


def parse_nhk_event_frame(
    frame: bytes,
    device_id: int = 1,
    *,
    received_at: datetime | None = None,
) -> tuple[NiceEvent, ...]:
    """Parse a framed unsolicited response into normalized events."""
    try:
        root = ET.fromstring(xml_payload(frame))
    except (ET.ParseError, UnicodeError, ValueError) as err:
        raise NiceProtocolError(f"Invalid NHK event XML: {err}") from err

    parsed_payloads: list[CuwifiLiveStatus] = []
    try:
        for payload in decrypt_t4_payloads_from_frame(frame):
            if parsed := parse_cuwifi_live_status_payload(payload):
                parsed_payloads.append(parsed)
    except (ValueError, TypeError):
        pass

    # base = last payload with state or position, else the first one
    live_status = next(
        (p for p in reversed(parsed_payloads) if p.raw_position is not None or p.position is not None),
        next((p for p in reversed(parsed_payloads) if p.affects_gate_status),
             parsed_payloads[0] if parsed_payloads else None),
    )
    for other in parsed_payloads:
        if other is not live_status:
            live_status = merge_live_event_fields(live_status, other)

    # State and quantity can come from different frames in the same response.
    # A later unscaled quantity must not hide an explicit state transition.
    state_payload = next((p for p in reversed(parsed_payloads) if effective_live_state(p) is not None), None)
    if live_status is not None and state_payload is not None:
        live_status = replace(live_status, state=state_payload.state,
                              state_payload_kind=state_payload.payload_kind)
    kind = _event_kind(root)
    observed_at = received_at or datetime.now(UTC)
    all_devices = [node for node in root.iter() if _local_name(node.tag) == "Device"]
    devices = [node for node in all_devices if node.get("id") in {None, str(device_id)}]
    if all_devices and not devices:
        return ()
    if not all_devices:
        devices = [root]
    evidence = tuple(
        tuple(
            (key, value)
            for key, value in {
                "payload_index": index,
                "payload_kind": payload.payload_kind,
                "event_class": payload.event_class,
                "event_description": payload.event_description,
                "state": payload.state,
                "raw_position": payload.raw_position,
                "position_scale": payload.position_scale,
                "change_state": payload.change_state,
                "cause": payload.cause,
                "basic_diagnostic": payload.basic_diagnostic,
                "advanced_diagnostic": payload.advanced_diagnostic,
                "command": payload.command,
                "obstruction": payload.obstruction,
                **dict(payload.event_details or ()),
            }.items()
            if value is not None
        )
        for index, payload in enumerate(parsed_payloads[:16])
    )
    return tuple(
        replace(
            _parse_device_event(
                root,
                device,
                kind=kind,
                received_at=observed_at,
                live_status=live_status,
            ),
            t4_evidence=evidence,
            t4_evidence_truncated=len(parsed_payloads) > 16,
        )
        for device in devices
    )
