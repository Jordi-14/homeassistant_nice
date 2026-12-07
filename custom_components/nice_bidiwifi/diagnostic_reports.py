"""Pinned NHK diagnostic observations, separate from inferred movement failures."""

from __future__ import annotations

from collections import deque
from copy import deepcopy
import math
import time

from .redaction import configured_secrets, redact_text

MAX_REPORT_SNAPSHOTS = 8
POSITION_FIELDS = (
    "state", "position", "current_position", "open_position", "closed_position",
    "limit_open", "limit_closed",
)


class DiagnosticReports:
    """Receipt and changed content do not establish a new physical intervention."""

    def __init__(self, configuration, *, clock=time.monotonic):
        self._clock = clock
        self._secrets = configured_secrets(configuration)
        self._snapshots = deque(maxlen=MAX_REPORT_SNAPSHOTS)
        self._last = None
        self._session = None
        self._last_signature = None
        self._state = None
        self._movement_sequence = 0
        self._last_context = None
        self.received_count = 0

    def observe_state(self, state):
        """Track observed movement boundaries, without inferring physical travel."""
        if state is None:
            return
        if state in {"opening", "closing"} and state != self._state:
            self._movement_sequence += 1
        self._state = state

    def _text(self, value):
        return redact_text(str(value), self._secrets)[:128] if value is not None else None

    def record(self, event, *, session, observations, display_position=None):
        now = self._clock()
        codes = {
            "cause_code": self._text(event.cause_code),
            "basic_diagnostic_code": self._text(event.basic_diagnostic_code),
            "advanced_diagnostic_code": self._text(event.advanced_diagnostic_code),
            "bluebus_error_status": self._text(event.bluebus_error_status),
            "reset_cause": self._text(event.reset_cause),
        }
        protocol_time = self._text(event.protocol_timestamp)
        relative_time = self._text(event.relative_timestamp)
        signature = (*codes.values(), protocol_time, relative_time)
        state = observations.observation("state")
        if state is not None:
            self.observe_state(state.value)
        context = (session, self._movement_sequence)
        relation = (
            "session_baseline" if session != self._session
            else "changed_movement_context" if context != self._last_context
            else "repeated_report" if signature == self._last_signature
            else "changed_report"
        )
        seen_before = any(r["_signature"] == signature for r in self._snapshots)
        existing = next((r for r in self._snapshots
                         if (r["session"], r["observed_movement_sequence"]) == context
                         and r["_signature"] == signature), None)
        self.received_count += 1
        if existing is None:
            position = {}
            for name in POSITION_FIELDS:
                observation = observations.observation(name)
                if observation is None:
                    continue
                value = observation.value
                if isinstance(value, float) and not math.isfinite(value):
                    continue
                if value is not None and not isinstance(value, (str, int, float, bool)):
                    continue
                position[name] = {
                    "value": self._text(value) if isinstance(value, str) else value,
                    "source": self._text(observation.source),
                    "read_age_seconds": round(max(0, now - observation.monotonic), 3)
                    if observation.received_at else None,
                    "received_at": self._text(observation.received_at) or None,
                    "controller_value_freshness": "unverified",
                }
            existing = {
                "_signature": signature,
                "session": session,
                "observed_movement_sequence": self._movement_sequence,
                "first_report_number": self.received_count,
                "first_received_at": event.received_at.isoformat(),
                "first_event_id": self._text(event.event_id),
                "protocol_timestamp": protocol_time,
                "relative_timestamp": relative_time,
                "raw_codes": codes,
                "reported_door_status": self._text(event.raw_state),
                "observation": relation,
                "same_report_seen_before": seen_before,
                "intervention_freshness": "unknown",
                "physical_cause": "unknown",
                "position_before_event": position,
                "ha_display_position_before_event": display_position
                if isinstance(display_position, (int, float)) and math.isfinite(display_position)
                else None,
                "capture_order": "before_applying_event",
                "repeat_count": 0,
            }
            self._snapshots.append(existing)
        else:
            existing["repeat_count"] += 1
        existing["last_received_at"] = event.received_at.isoformat()
        existing["last_event_id"] = self._text(event.event_id)
        existing["last_observation"] = relation
        self._last = existing
        self._session, self._last_signature = session, signature
        self._last_context = context

    @staticmethod
    def _export(record):
        return deepcopy({k: v for k, v in record.items() if not k.startswith("_")})

    def diagnostics(self):
        return {
            "received_count": self.received_count,
            "snapshot_limit": MAX_REPORT_SNAPSHOTS,
            "count_basis": "received_diagnostic_reports_not_fresh_interventions",
            "last_report": self._export(self._last) if self._last is not None else None,
            "snapshots": [self._export(r) for r in self._snapshots],
        }
