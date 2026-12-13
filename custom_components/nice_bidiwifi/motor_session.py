"""Bounded, pinned NHK exchanges for one individual motor movement.

Only signing and frame transmission hold the dispatch lock. The shared reader
correlates replies later, including when a later Stop replies before an older
position GET. No reconnect, route fallback or command replay is allowed here.
"""

from __future__ import annotations

import threading
import time

from .errors import (
    NiceBidiConnectionError,
    NiceParameterError,
    NiceProtocolError,
    nice_error_code,
)
from .models.commands import CommandReceipt
from .protocol.nhk.access import parse_pairings
from .protocol.nhk.codec import frame_xml, response_matches
from .protocol.t4.dmp import build_dmp_read_frame
from .protocol.t4.motor_actions import build_motor_action_frame
from .protocol.t4.replies import checked_dmp_reply
from .scheduler import OperationPriority, SessionScheduler

MAX_PENDING_EXCHANGES = 10
# Reserve space for the owned Stop and a simultaneous explicit Stop even if a
# UI inspection adds role reads on top of the movement's normal traffic.
MAX_PENDING_NONSTOP = MAX_PENDING_EXCHANGES - 2
REPLY_DEADLINE = 2.0


class MotorSession:
    def __init__(self, client, validate_scope):
        self.client = client
        self.dispatcher = client._dispatcher
        self.generation = client.session_state.generation
        self.validate_scope = validate_scope
        self.closed = False
        self._dispatch = SessionScheduler()
        self._state_lock = threading.Lock()
        self._tickets = set()
        self._maximum_pending = 0
        self._max_queue_ms = 0.0
        self._max_reply_ms = 0.0
        self._max_pulse_gap_ms = 0.0
        self._last_pulse = None
        self._pulse_count = 0
        self._reply_count = 0

    def _validate(self):
        self.validate_scope()
        if (
            self.closed
            or self.client._dispatcher is not self.dispatcher
            or self.client.session_state.generation != self.generation
            or self.client._session_key is None
            or self.dispatcher is None
        ):
            raise NiceParameterError("Individual motor session is no longer valid")

    def _exchange(
        self,
        request_type,
        body,
        *,
        priority,
        guard=None,
        on_dispatch=None,
        on_sent=None,
        pulse=False,
        stop=False,
    ):
        queued = time.monotonic()
        ticket = None
        try:
            # Never hold either lock while waiting for a response. These locks
            # order IDs and bytes, and let Stop precede any queued repeat/GET.
            with self._dispatch.hold(priority, timeout=0.8), self.client._lock:
                self._validate()
                if guard:
                    guard()
                with self._state_lock:
                    if len(self._tickets) >= (
                        MAX_PENDING_EXCHANGES if stop else MAX_PENDING_NONSTOP
                    ):
                        raise NiceParameterError(
                            "Individual motor response capacity exhausted"
                        )
                xml, request_id = self.client._signed_request_with_id(
                    request_type, body
                )
                if on_dispatch:
                    on_dispatch()
                sent = time.monotonic()
                ticket = self.dispatcher.begin_exchange(
                    frame_xml(xml),
                    expected_type=request_type,
                    expected_id=request_id,
                    timeout=self.client.timeout
                    if stop
                    else min(self.client.timeout, REPLY_DEADLINE),
                )
                with self._state_lock:
                    self._tickets.add(ticket)
                    self._maximum_pending = max(
                        self._maximum_pending, len(self._tickets)
                    )
                    self._max_queue_ms = max(self._max_queue_ms, (sent - queued) * 1000)
                    if pulse:
                        if self._last_pulse is not None:
                            self._max_pulse_gap_ms = max(
                                self._max_pulse_gap_ms, (sent - self._last_pulse) * 1000
                            )
                        self._last_pulse = sent
                        self._pulse_count += 1
                if self.closed:
                    ticket.cancel()
                    raise NiceParameterError(
                        "Individual motor session closed during send"
                    )
                if on_sent:
                    on_sent()
            frames = ticket.result()
            self._validate()
            response = next(
                (f for f in frames if response_matches(f, request_type, request_id)),
                None,
            )
            if response is None:
                raise NiceBidiConnectionError(
                    "Individual motor response deadline expired"
                )
            try:
                self.client._raise_response_error(response, request_type)
            except Exception as error:
                if nice_error_code(error) in {"3", "4"}:
                    # No session recovery underneath an owned movement.
                    with self.client._lock:
                        self.client.session_state.invalidate(nice_error_code(error))
                raise
            with self._state_lock:
                self._reply_count += 1
                self._max_reply_ms = max(
                    self._max_reply_ms, (time.monotonic() - sent) * 1000
                )
            return response
        finally:
            if ticket is not None:
                ticket.cancel()
                with self._state_lock:
                    self._tickets.discard(ticket)

    def send_motor_action(
        self, motor, direction, *, before_dispatch=None, on_dispatch=None, on_sent=None
    ):
        frame = build_motor_action_frame(motor, direction)
        # Pro's DEP path uses the default Protocol timeout, not a DMP GET timeout.
        body = self.client._t4_request_body("DEP", frame, 0, 3, None)
        self._exchange(
            "T4_REQUEST",
            body,
            priority=OperationPriority.STOP
            if direction == "stop"
            else OperationPriority.CONTROL,
            guard=before_dispatch,
            on_dispatch=on_dispatch,
            on_sent=on_sent,
            pulse=direction != "stop",
            stop=direction == "stop",
        )
        return CommandReceipt()

    def read_position(self, index, *, before_dispatch=None):
        address = self.client.parameters.address(4, 0x11, index=index)
        info = self.client.parameters.info_for(address)
        if info is None or not info.indexed or not 0 <= index < (info.array_size or 0):
            raise NiceParameterError(
                "Verified indexed motor position metadata is required"
            )
        payload = build_dmp_read_frame(0, 3, 4, 0x11, index, index_size=info.index_size)
        body = self.client._t4_request_body(
            "DMP", payload, 0, 3, self.client.t4_timeout_ms
        )
        response = self._exchange(
            "T4_REQUEST",
            body,
            priority=OperationPriority.READBACK,
            guard=before_dispatch,
        )
        for plain in self.client._decrypt_t4_payloads(response):
            parsed = checked_dmp_reply(
                plain, target=(0, 3), group=4, parameter=0x11, operation=0x19
            )
            if parsed is None or parsed.value is None:
                continue
            if len(parsed.value) != info.index_size + info.size:
                continue
            if int.from_bytes(parsed.value[: info.index_size], "big") == index:
                return parsed.value
        raise NiceProtocolError("No matching individual motor position reply")

    def read_pairings(self):
        return parse_pairings(
            self._exchange("PAIRINGS", "", priority=OperationPriority.READBACK)
        )

    def close(self):
        self.closed = True
        self._dispatch.cancel_pending()
        with self._state_lock:
            tickets = tuple(self._tickets)
        for ticket in tickets:
            ticket.cancel()

    def report(self):
        with self._state_lock:
            return {
                "pending": len(self._tickets),
                "maximum_pending": self._maximum_pending,
                "pulse_count": self._pulse_count,
                "reply_count": self._reply_count,
                "maximum_queue_ms": round(self._max_queue_ms, 1),
                "maximum_reply_ms": round(self._max_reply_ms, 1),
                "maximum_pulse_gap_ms": round(self._max_pulse_gap_ms, 1),
                "response_wait_holds_session": False,
            }
