"""Normalized event models for Nice protocol adapters."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any


class NiceEventKind(StrEnum):
    """Kinds of unsolicited Nice events."""

    CHANGE = "change"
    DIAGNOSTIC = "diagnostic"
    LIVE_STATUS = "live_status"
    UNKNOWN = "unknown"


class NiceEventCategory(StrEnum):
    """Stable Home Assistant event categories."""

    STATE_CHANGE = "state_change"
    OBSTRUCTION = "obstruction"
    DIAGNOSTIC = "diagnostic"
    BLUEBUS_ERROR = "bluebus_error"
    BATTERY = "battery"
    MAINTENANCE = "maintenance"
    MOTOR_CURRENT = "motor_current"
    RESET = "reset"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class NiceEvent:
    """One bounded, non-sensitive unsolicited protocol event."""

    kind: NiceEventKind
    category: NiceEventCategory
    received_at: datetime
    event_id: str | None = None
    device_id: str | None = None
    state: str | None = None
    raw_state: str | None = None
    position: float | None = None
    t4_payload_kind: str | None = None
    t4_event_class: str | None = None
    t4_payload_hex: str | None = None
    t4_state: str | None = None
    t4_raw_position: int | None = None
    t4_position_scale: str | None = None
    t4_change_state: str | None = None
    t4_cause: str | None = None
    t4_basic_diagnostic: str | None = None
    t4_advanced_diagnostic: str | None = None
    t4_command: str | None = None
    t4_details: tuple[tuple[str, int], ...] | None = None
    t4_event_description: str | None = None
    t4_evidence: tuple[tuple[tuple[str, object], ...], ...] = ()
    t4_evidence_truncated: bool = False
    # LOCAL-DIAGNOSTIC(pr55): implausible-travel flag; see controllers/events.py:_check_abnormal_stop.
    t4_implausible: bool | None = None
    obstruction: bool | None = None
    obstruction_source: str | None = None
    obstruction_evidence: str | None = None
    protocol_timestamp: str | None = None
    basic_diagnostic_code: str | None = None
    cause_code: str | None = None
    advanced_diagnostic_code: str | None = None
    relative_timestamp: str | None = None
    bluebus_error_status: str | None = None
    battery_device_type: str | None = None
    battery_level_code: str | None = None
    manoeuvre_count: int | None = None
    manoeuvre_threshold: int | None = None
    manoeuvre_average_current: float | None = None
    reset_device_class: str | None = None
    reset_cause: str | None = None
    position_error: str | None = None
    position_ignored_reason: str | None = None
    t4_state_payload_kind: str | None = None

    def as_event_attributes(self) -> dict[str, Any]:
        """Return public attributes suitable for an EventEntity trigger."""
        values: tuple[tuple[str, Any], ...] = (
            ("kind", self.kind.value),
            ("event_id", self.event_id),
            ("device_id", self.device_id),
            ("received_at", self.received_at.isoformat()),
            ("state", self.state),
            ("raw_state", self.raw_state),
            ("position", self.position),
            ("position_error", self.position_error),
            ("position_ignored_reason", self.position_ignored_reason),
            ("t4_payload_kind", self.t4_payload_kind),
            ("t4_event_class", self.t4_event_class),
            ("t4_payload_hex", self.t4_payload_hex),
            ("t4_state", self.t4_state),
            ("t4_state_payload_kind", self.t4_state_payload_kind),
            ("t4_raw_position", self.t4_raw_position),
            ("t4_position_scale", self.t4_position_scale),
            ("t4_change_state", self.t4_change_state),
            ("t4_cause", self.t4_cause),
            ("t4_basic_diagnostic", self.t4_basic_diagnostic),
            ("t4_advanced_diagnostic", self.t4_advanced_diagnostic),
            ("t4_command", self.t4_command),
            ("t4_event_description", self.t4_event_description),
            ("t4_details", dict(self.t4_details) if self.t4_details else None),
            (
                "t4_evidence",
                [dict(part) for part in self.t4_evidence] if self.t4_evidence else None,
            ),
            ("t4_evidence_truncated", True if self.t4_evidence_truncated else None),
            ("t4_implausible", self.t4_implausible),
            ("obstruction", self.obstruction),
            ("obstruction_source", self.obstruction_source),
            ("obstruction_evidence", self.obstruction_evidence),
            ("protocol_timestamp", self.protocol_timestamp),
            ("basic_diagnostic_code", self.basic_diagnostic_code),
            ("cause_code", self.cause_code),
            ("advanced_diagnostic_code", self.advanced_diagnostic_code),
            ("relative_timestamp", self.relative_timestamp),
            ("bluebus_error_status", self.bluebus_error_status),
            ("battery_device_type", self.battery_device_type),
            ("battery_level_code", self.battery_level_code),
            ("manoeuvre_count", self.manoeuvre_count),
            ("manoeuvre_threshold", self.manoeuvre_threshold),
            ("manoeuvre_average_current", self.manoeuvre_average_current),
            ("reset_device_class", self.reset_device_class),
            ("reset_cause", self.reset_cause),
        )
        return {key: value for key, value in values if value is not None}

    def as_diagnostics(self) -> dict[str, Any]:
        """Return a bounded diagnostics representation without identifiers."""
        values = self.as_event_attributes()
        values.pop("device_id", None)
        values["category"] = self.category.value
        values["received_at"] = self.received_at.isoformat()
        return values
