"""Local NHK/T4 client for Nice."""

from __future__ import annotations

import base64
from collections.abc import Callable
import logging
import re
import secrets
import ssl
import threading
import time
from dataclasses import replace
from typing import Any

from .errors import (
    DMP_STATUS_NHK_FALLBACK_ERROR_CODES,
    NiceAuthError as NiceBidiAuthError,
    NiceConnectionError as NiceBidiConnectionError,
    NiceError as NiceBidiError,
    NiceProtocolError,
    NiceReadPreemptedError,
    NiceReceiverFormatError,
    NiceParameterError,
    NiceUnsupportedError,
    NiceResponseError,
    ProtocolLayer,
    is_request_rejection,
    nice_error_code as nice_bidi_error_code,
)
from .models.commands import CommandAcknowledgement, CommandReceipt
from .session_state import SessionState
from .protocol.nhk.access import parse_pairings, validate_user_change, user_change_body, user_metadata_preserved, parse_response
from .parameters import ParameterRepository, PreparedParameterWrite, SupportState
from .protocol.t4.values import ParameterCodec
from .protocol.t4.coordinates import scalar_coordinate_metadata
from .models.credentials import NiceCredentials as NiceBidiCredentials
from .models.administration import (
    NiceGroupSnapshot,
    NiceInterfaceClock,
    NiceLogSnapshot,
)
from .models.device import (
    NiceDeviceInfo as NiceBidiDeviceInfo,
    NiceServiceCapability as NiceBidiServiceCapability,
)
from .models.status import (
    STATE_CLOSED,
    STATE_CLOSING,
    STATE_OPEN,
    STATE_OPENING,
    STATE_PARTIALLY_OPEN,
    STATE_STOPPED,
    NiceStatus as NiceBidiStatus,
)
from .protocol.nhk.codec import (
    ETX,
    STX,
    frame_xml as _frame,
    printable as _printable,
    response_matches,
    response_error_summary as _response_error_summary,
    response_summary as _response_summary,
    reverse_hex as _reverse_hex,
    sha256 as _sha256,
    xml_attribute as _attr,
    xml_escape as _xml_escape,
    xml_payload as _xml_payload,
)
from .protocol.nhk.info import device_info_supports_nhk_status, parse_info_xml
from .protocol.nhk.administration import (
    LOG_EVENTS_PER_SCOPE,
    MAX_T4_LOG_ROWS,
    build_logs_body,
    build_t4_logs_body,
    build_reboot_body,
    build_update_clock_body,
    build_update_name_body,
    parse_groups_xml,
    parse_logs_xml,
    parse_t4_logs_xml,
    validate_interface_name,
)
from .protocol.nhk.status import parse_nhk_status_frames as _parse_nhk_status_frames
from .protocol.t4.actions import (
    DEP_ACTION_COMMANDS,
    DEP_ACTION_COURTESY_LIGHT,
    DEP_ACTION_COURTESY_LIGHT_TIMER,
    DEP_ACTION_LOCK,
    DEP_ACTION_PARTIAL_OPEN_1,
    DEP_ACTION_PARTIAL_OPEN_2,
    DEP_ACTION_PARTIAL_OPEN_3,
    DEP_ACTION_STEP_STEP,
    DEP_ACTION_UNLOCK,
    build_dep_action_frame,
)
from .protocol.t4.codec import (
    decrypt_t4_payloads_from_frame as _decrypt_t4_payloads_from_frame,
    random_t4_key as _random_t4_key,
    xor_sha256 as _xor_sha256,
)
from .protocol.t4.dmp import (
    STATUS_BY_BYTE,
    build_dmp_read_frame,
    build_dmp_write_frame,
    decode_dmp_response,
    DmpResponse,
    parse_dmp_response,
)
from .protocol.t4.history import ControllerHistoryRow
from .protocol.t4.replies import checked_dmp_reply
from .protocol.t4.settings import SETTINGS_BY_REGISTER, TYPED_SETTINGS_BY_REGISTER
from .protocol.t4.info import DMP_INFO_FLAGS, DmpInfo, decode_dmp_info
from .protocol.t4.registers import (
    CONTROLLER_TARGET,
    CORE_STATUS_PROFILE,
    EXTENDED_CONTROLLER_PROFILE,
    OXI_INFO_PROFILE,
)
from .protocol.t4.status import status_from_dmp_registers, STATUS_FIELD_REGISTERS, CORE_FIELD_REGISTERS
from .transport.dispatcher import (
    RawEventCallback,
    ReaderFailureCallback,
    ResponseDispatcher,
)
from .transport.base import FrameTransport
from .transport.lan import (
    LanTlsTransport,
    SocketFrameTransport,
    SocketLike,
    make_local_tls_context as _make_context,
)

_LOGGER = logging.getLogger(__name__)

__all__ = [
    "DEP_ACTION_COURTESY_LIGHT",
    "DEP_ACTION_COURTESY_LIGHT_TIMER",
    "DEP_ACTION_LOCK",
    "DEP_ACTION_PARTIAL_OPEN_1",
    "DEP_ACTION_PARTIAL_OPEN_2",
    "DEP_ACTION_PARTIAL_OPEN_3",
    "DEP_ACTION_STEP_STEP",
    "DEP_ACTION_UNLOCK",
    "ETX",
    "NiceBidiServiceCapability",
    "STATE_CLOSED",
    "STATE_CLOSING",
    "STATE_OPEN",
    "STATE_OPENING",
    "STATE_PARTIALLY_OPEN",
    "STATE_STOPPED",
    "STATUS_BY_BYTE",
    "STX",
    "_make_context",
    "parse_dmp_response",
    "decode_dmp_response",
]

NHK_STATUS_POST_RESPONSE_LISTEN_SECONDS = 0.75
TransportFactory = Callable[[str, int, float], FrameTransport]


class NiceBidiClient:
    """Persistent NHK client for a Nice interface."""

    def __init__(
        self,
        host: str,
        port: int,
        credentials: NiceBidiCredentials,
        *,
        device_id: int = 1,
        timeout: float = 10.0,
        t4_timeout_ms: int = 200,
        transport_factory: TransportFactory = LanTlsTransport.connect,
        route_name: str = "local",
        should_yield: Callable[[], bool] | None = None,
        parameters: ParameterRepository | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.credentials = credentials
        self.device_id = device_id
        self.timeout = timeout
        self.t4_timeout_ms = t4_timeout_ms
        self._transport_factory = transport_factory
        self._route_name = route_name
        self._should_yield = should_yield
        self.session_state = SessionState()
        self._transport: FrameTransport | None = None
        self._dispatcher: ResponseDispatcher | None = None
        # Listener bookkeeping must never wait for the session/network lock:
        # HA registers and removes listeners directly on its event loop.
        # Lock order: session -> callback -> dispatcher bookkeeping. Callback
        # paths never acquire the session lock, and never do I/O or reader joins.
        self._callback_lock = threading.Lock()
        self._event_callbacks: list[RawEventCallback] = []
        self._event_failure_callbacks: list[ReaderFailureCallback] = []
        self._session_id = 0
        self._session_key: bytes | None = None
        self._sequence = 1
        self._lock = threading.RLock()
        self._reconnect_count = 0
        self.parameters = parameters if parameters is not None else ParameterRepository(device_id)

    @property
    def _socket(self) -> SocketLike | None:
        """Return the underlying socket for backward-compatible diagnostics."""
        return (
            getattr(self._transport, "socket", None)
            if self._transport is not None
            else None
        )

    @property
    def legacy_tls_active(self) -> bool:
        """Return whether the connected transport uses legacy TLS compatibility."""
        return bool(
            self._transport
            and getattr(self._transport, "legacy_compatibility", False)
        )

    @property
    def tls_cipher_security_level(self) -> int | None:
        """Return the configured OpenSSL cipher security level when known."""
        if self._transport is None:
            return None
        return getattr(self._transport, "cipher_security_level", None)

    @_socket.setter
    def _socket(self, connected_socket: SocketLike | None) -> None:
        """Attach a socket through the framed transport compatibility boundary."""
        if connected_socket is None:
            self._close_locked()
            return
        self._set_transport(SocketFrameTransport(connected_socket))

    def _set_transport(self, transport: FrameTransport) -> None:
        """Set the active transport and its sole reader."""
        dispatcher = ResponseDispatcher(transport)
        with self._callback_lock:
            self._transport = transport
            self._dispatcher = dispatcher
            for callback in self._event_callbacks:
                dispatcher.add_event_callback(callback)
            for callback in self._event_failure_callbacks:
                dispatcher.add_failure_callback(callback)

    def add_event_callback(self, callback: RawEventCallback) -> Callable[[], None]:
        """Register a callback for unsolicited protocol frames."""
        with self._callback_lock:
            self._event_callbacks.append(callback)
            if self._dispatcher is not None:
                self._dispatcher.add_event_callback(callback)

        removed = False
        def remove() -> None:
            nonlocal removed
            with self._callback_lock:
                if removed:
                    return
                removed = True
                if callback in self._event_callbacks:
                    self._event_callbacks.remove(callback)
                if self._dispatcher is not None:
                    self._dispatcher.remove_event_callback(callback)

        return remove

    def add_event_failure_callback(
        self,
        callback: ReaderFailureCallback,
    ) -> Callable[[], None]:
        """Register a callback for an interrupted unsolicited-event stream."""
        with self._callback_lock:
            self._event_failure_callbacks.append(callback)
            if self._dispatcher is not None:
                self._dispatcher.add_failure_callback(callback)

        removed = False
        def remove() -> None:
            nonlocal removed
            with self._callback_lock:
                if removed:
                    return
                removed = True
                if callback in self._event_failure_callbacks:
                    self._event_failure_callbacks.remove(callback)
                if self._dispatcher is not None:
                    self._dispatcher.remove_failure_callback(callback)

        return remove

    @property
    def event_stream_active(self) -> bool:
        """Return whether the persistent protocol reader is active."""
        dispatcher = self._dispatcher
        return bool(dispatcher and dispatcher.running)

    @property
    def event_stream_error(self) -> str | None:
        """Return the current reader failure without exposing frame contents."""
        dispatcher = self._dispatcher
        failure = dispatcher.failure if dispatcher is not None else None
        return failure.__class__.__name__ if failure is not None else None

    @property
    def reconnect_count(self) -> int:
        """Return the number of internal reconnect attempts.

        Read without the session lock: sensors call this on the event loop
        while an operation may hold the lock for a full network timeout.
        """
        return self._reconnect_count

    def close(self) -> None:
        """Close the current session."""
        with self._lock:
            self._close_locked()

    def read_status(
        self,
        *,
        include_extended: bool = False,
        preemptible: bool = False,
        extra_registers: tuple[tuple[int, int], ...] = (),
    ) -> NiceBidiStatus:
        """Read status and position DMP registers.

        A preemptible read stops between registers when a command is waiting
        for the session, so polling never delays gate movement.
        `extra_registers` are optional controller registers read after the core ones.
        """
        return self._run_with_reconnect(
            lambda: self._read_status_locked(
                include_extended=include_extended,
                preemptible=preemptible,
                extra_registers=extra_registers,
            ),
            preemptible=preemptible,
        )

    def read_nhk_status(self, *, preemptible: bool = False) -> NiceBidiStatus:
        """Read state from NHK STATUS/CHANGE properties."""
        return self._run_with_reconnect(
            lambda: self._read_nhk_status_locked(preemptible=preemptible),
            preemptible=preemptible,
        )

    def read_info(self) -> NiceBidiDeviceInfo:
        """Read static BiDi-WiFi and control-unit metadata."""
        return self._run_with_reconnect(self._read_info_locked)

    def read_bus_profiles(self):
        """Read advertised BusT4 profiles and bounded public identity fields."""
        return self._run_with_reconnect(
            self._read_bus_profiles_locked, preemptible=True
        )

    def _read_bus_profiles_locked(self):
        from .protocol.t4.discovery import PROFILE_NAMES, decode_profile_replies

        scope = (self._route_name, self.session_state.generation)
        if self._should_yield is not None and self._should_yield():
            raise NiceReadPreemptedError("Bus discovery yielded before dispatch")
        request = build_dmp_read_frame(255, 255, 0, 4)
        response, plains = self._t4_request_locked(
            "DMP", request, 255, 255, self.t4_timeout_ms
        )
        self._raise_response_error(response, "T4_REQUEST")
        try:
            profiles, rejected, ignored = decode_profile_replies(plains)
        except NiceProtocolError as error:
            raise NiceUnsupportedError(
                "Bus profile response has an unverified format",
                code="bus_profile_layout",
            ) from error
        # Inspect receivers/controllers first, without turning observed profiles
        # into write permissions or reading MACs, descriptions, PINs or keys.
        targets = sorted(profiles, key=lambda t: (profiles[t] not in {10, 4}, t))
        devices = []
        for index, target in enumerate(targets):
            row = {
                "source": f"{target[0]:02X}.{target[1]:02X}",
                "profile_code": profiles[target],
                "profile": PROFILE_NAMES.get(profiles[target]),
                "identity_inspected": index < 8,
            }
            if index < 8:
                for parameter, key in (
                    (9, "product"),
                    (10, "hardware"),
                    (11, "firmware"),
                ):
                    if self._should_yield is not None and self._should_yield():
                        raise NiceReadPreemptedError(
                            "Bus identity query yielded to queued work"
                        )
                    request = build_dmp_read_frame(*target, 0, parameter)
                    response, replies = self._t4_request_locked(
                        "DMP", request, *target, self.t4_timeout_ms
                    )
                    self._raise_response_error(response, "T4_REQUEST")
                    try:
                        matches = [
                            r
                            for raw in replies
                            if (
                                r := checked_dmp_reply(
                                    raw,
                                    target=target,
                                    group=0,
                                    parameter=parameter,
                                    operation=0x19,
                                )
                            )
                            is not None
                        ]
                    except NiceResponseError as error:
                        row[key] = {
                            "state": "unsupported"
                            if error.unsupported
                            else "unavailable",
                            "code": error.code,
                        }
                        continue
                    except NiceProtocolError:
                        row[key] = {"state": "unverified_reply"}
                        continue
                    if len(matches) != 1:
                        row[key] = {"state": "unverified_reply"}
                        continue
                    raw = matches[0].value
                    row[key] = (
                        "".join(
                            c
                            for c in raw.decode("ascii", errors="ignore")
                            if 32 <= ord(c) < 127
                        ).strip()[:96]
                        or None
                    )
            devices.append(row)
        if scope != (self._route_name, self.session_state.generation):
            raise NiceParameterError("Bus discovery session changed")
        return {
            "session_scope": scope,
            "devices": devices,
            "rejected": rejected,
            "ignored_replies": ignored,
            "complete_inventory": False,
            "absence_established": False,
            "configuration_changed": False,
            "identity_basis": "reported_profile_and_model_not_serial_identity",
        }

    def read_receiver_memory_page(self, start: int, count: int):
        if (
            isinstance(start, bool)
            or isinstance(count, bool)
            or not isinstance(start, int)
            or not isinstance(count, int)
            or not 0 <= start <= 1023
            or not 1 <= count <= 16
            or start + count > 1024
        ):
            raise NiceParameterError("Receiver memory page is outside its bounds")
        return self._run_with_reconnect(
            lambda: self._read_receiver_memory_page_locked(start, count),
            preemptible=True,
        )

    def _receiver_exchange_locked(
        self, group, parameter, payload=b"", *, flags=0x99, target=(0, 10)
    ):
        from .protocol.t4.radio import build_receiver_request

        if self._should_yield is not None and self._should_yield():
            raise NiceReadPreemptedError("Receiver query yielded to queued work")
        request = build_receiver_request(
            group, parameter, payload, flags=flags, target=target
        )
        try:
            response, plains = self._t4_request_locked(
                "DMP", request, *target, self.t4_timeout_ms
            )
            self._raise_response_error(response, "T4_REQUEST")
            matches = [
                reply
                for plain in plains
                if (
                    reply := checked_dmp_reply(
                        plain,
                        target=target,
                        group=group,
                        parameter=parameter,
                        # OXIBD BK00E returns FIN-only query data for a
                        # payload-bearing 0A/25 GET. Scope this alternate
                        # reply kind to that exact read, never ordinary SET.
                        operation=0x01
                        if target == (0, 10)
                        and (group, parameter, flags, len(payload))
                        == (10, 0x25, 0x99, 2)
                        and len(plain) >= 16
                        and plain[11] == 0x01
                        else flags & 0x7F,
                    )
                )
                is not None
            ]
            if len(matches) != 1:
                error = NiceReceiverFormatError(
                    "Receiver query requires one addressed reply",
                    code="receiver_reply_count",
                )
                error.inspection_evidence = {
                    "payload_lengths": [len(plain) for plain in plains[:16]],
                    "headers": [
                        {
                            "source": plain[4:6].hex(),
                            "register": plain[9:11].hex(),
                            "flags": plain[11],
                            "sequence": plain[12],
                            "status": plain[13],
                        }
                        for plain in plains[:16]
                        if len(plain) >= 16 and plain[0] == 0x55
                    ],
                }
                raise error
            return matches[0].value
        except NiceBidiError as error:
            error.inspection_stage = (
                f"{group:02X}/{parameter:02X}@{target[0]:02X}.{target[1]:02X}"
            )
            raise

    def _read_receiver_memory_page_locked(self, start, count):
        from .protocol.t4.radio import decode_memory_reply

        scope = (self._route_name, self.session_state.generation)
        if self._receiver_exchange_locked(0, 4) != b"\x0a":
            raise NiceProtocolError("Receiver profile is not verified")
        records = []
        for position in range(start, start + count):
            raw = self._receiver_exchange_locked(10, 0x25, position.to_bytes(2, "big"))
            try:
                record = decode_memory_reply(raw, expected_position=position)
            except NiceProtocolError as cause:
                error = NiceReceiverFormatError(
                    "Receiver memory format has not been verified", code=cause.code
                )
                error.inspection_stage = "memory_record_decode"
                error.inspection_evidence = {"response_size": len(raw), "requested_slot": position}
                raise error from cause
            records.append(record.public_summary())
        if scope != (self._route_name, self.session_state.generation):
            raise NiceProtocolError("Receiver memory session changed")
        return {
            "session_scope": scope,
            "target": "00.0A",
            "start": start,
            "count": count,
            "records": records,
            "complete_receiver_inventory": False,
            "private_codes_retained": False,
        }

    def inspect_receiver_protocols(self, *, before_dispatch=None):
        return self._run_command_once(
            lambda: self._inspect_receiver_protocols_locked(before_dispatch),
            before_dispatch=before_dispatch,
        )

    def _inspect_receiver_protocols_locked(self, before_dispatch):
        import secrets
        from .protocol.t4.radio import RadioAuthContext, decode_radio_protocols

        scope = (self._route_name, self.session_state.generation)
        # CuProtocolsHandler uses the controller proxy, C1/BE/BF in group 04.
        # External radio map symbols 6F/71/72 do not establish the same recipe.
        target = (0, 3)

        def exchange(group, parameter, payload=b"", *, flags=0x99):
            try:
                return self._receiver_exchange_locked(
                    group, parameter, payload, flags=flags, target=target
                )
            except NiceBidiError as error:
                error.inspection_stage = f"{group:02X}/{parameter:02X}@00.03"
                raise

        if exchange(0, 4) != b"\x04":
            raise NiceUnsupportedError(
                "Controller radio profile is not verified", code="controller_profile"
            )
        # Check advertised formats where available. INFO-not-implemented is
        # distinct from a missing command: the native app supplies these layouts.
        for parameter, size in ((0xC1, 4), (0xBE, 12), (0xBF, 12)):
            try:
                raw_info = exchange(4, parameter, flags=0x89)
            except NiceResponseError as error:
                if error.layer is ProtocolLayer.DMP and error.code == "F0":
                    continue
                raise
            info = decode_dmp_info(raw_info)
            if info is None or info.size != size or info.indexed:
                raise NiceUnsupportedError(
                    "Built-in radio metadata is unavailable",
                    code=f"controller_radio_info_{parameter:02X}",
                )
        # A successful read confirms the challenge operation before any SET.
        if len(exchange(4, 0xC1)) != 4:
            raise NiceUnsupportedError(
                "Controller challenge shape is unsupported", code="radio_nonce_shape"
            )
        mac = exchange(0, 7)
        # The manufacturer's getDeviceT4MAC consumes the first four bytes,
        # not necessarily the whole STD_MAC reply. Tail bytes stay private.
        if not 4 <= len(mac) <= 32:
            raise NiceUnsupportedError(
                "Controller authentication identity shape is unsupported",
                code="radio_identity_shape",
            )
        result = {}
        for parameter, key in ((0xBE, "supported"), (0xBF, "enabled")):
            if before_dispatch is not None:
                before_dispatch()
            nonce = secrets.randbits(32)
            exchange(4, 0xC1, nonce.to_bytes(4, "little"), flags=0xA9)
            receiver_nonce = exchange(4, 0xC1)
            if len(receiver_nonce) != 4:
                raise NiceUnsupportedError(
                    "Controller challenge shape is unsupported",
                    code="radio_nonce_shape",
                )
            context = RadioAuthContext(
                int.from_bytes(mac[:4], "little"),
                0,
                nonce,
                int.from_bytes(receiver_nonce, "little"),
                parameter,
            )
            signature = context.signature(b"").to_bytes(4, "little")
            encrypted = exchange(4, parameter, signature)
            result[key] = decode_radio_protocols(encrypted, context)
        if scope != (self._route_name, self.session_state.generation):
            raise NiceParameterError("Receiver authentication session changed")
        return {
            "session_scope": scope,
            "target": "00.03",
            "receiver_kind": "controller_builtin",
            "state": "available",
            **result,
            "gate_configuration_changed": False,
            "authentication_session_changed": True,
        }

    def read_receiver_diagnostics(self, *, background: bool = True):
        """Inspect the existing OXI slot, never scan keys or remote memory."""
        return self._run_with_reconnect(self._read_receiver_diagnostics_locked, preemptible=True)

    def _receiver_get_locked(self, group, parameter):
        allowed = {(0,4),(0,9),(0,10),(0,11),(10,0),(10,0x41),(10,8),(10,0x70)}
        if (group, parameter) not in allowed:
            raise NiceParameterError("Receiver GET is outside the reviewed inspection scope")
        if self._should_yield is not None and self._should_yield():
            raise NiceReadPreemptedError("Receiver inspection yielded to queued work")
        response, plains = self._t4_request_locked("DMP", build_dmp_read_frame(0, 10, group, parameter), 0, 10, self.t4_timeout_ms)
        self._raise_response_error(response, "T4_REQUEST")
        matches = [reply for plain in plains if (reply := checked_dmp_reply(plain, target=(0,10), group=group, parameter=parameter, operation=0x19)) is not None]
        if len(matches) != 1:
            raise NiceProtocolError("Receiver inspection requires one addressed reply")
        return matches[0].value

    def _read_receiver_diagnostics_locked(self):
        from .protocol.t4.radio import decode_receiver_counts, decode_receiver_outputs, decode_coding_type
        from .protocol.t4.enums import RADIO_RECEIVER_TYPES
        scope = (self._route_name, self.session_state.generation)
        profile = self._receiver_get_locked(0, 4)
        if profile != b"\x0a":
            raise NiceProtocolError("The inspected bus slot does not advertise a radio profile")
        result = {"target":"00.0A", "profile":10, "session_scope":scope, "support":{}}
        for key, parameter in (("product",9),("hardware",10),("firmware",11)):
            raw = self._receiver_get_locked(0, parameter)
            result[key] = raw.decode('ascii', errors='ignore').strip('\x00 ')[:64] if raw else None
        for key, parameter, decode in (
            ("receiver_type",0,lambda raw: {"code":int.from_bytes(raw,'big'),"name":RADIO_RECEIVER_TYPES.get(int.from_bytes(raw,'big'))} if len(raw)==1 else None),
            ("coding",0x41,lambda raw: {"code":int.from_bytes(raw,'big'),"name":decode_coding_type(int.from_bytes(raw,'big'))} if len(raw)==1 else None),
            ("outputs",8,decode_receiver_outputs),
            ("transmitters",0x70,decode_receiver_counts),
        ):
            try:
                raw = self._receiver_get_locked(10, parameter)
            except NiceResponseError as error:
                result['support'][key] = {'state':'unsupported' if error.unsupported else 'unavailable','code':error.code}
                continue
            value = decode(raw)
            result[key] = value
            result['support'][key] = {'state':'available' if value is not None else 'unavailable'}
        if scope != (self._route_name, self.session_state.generation):
            raise NiceProtocolError('Receiver session changed during inspection')
        result['state'] = 'available' if all(v['state']=='available' for v in result['support'].values()) else 'partial'
        result['protocol_masks'] = {'state':'not_inspected','reason':'Scoped radio challenge exchange required; encrypted bytes are not plain bitmaps'}
        return result

    def read_controller_menu(self, *, preemptible: bool = True, background: bool = False):
        """Read a complete bounded STD_MENU without changing controller access."""
        return self._run_with_reconnect(self._read_controller_menu_locked, preemptible=preemptible)

    def _read_controller_menu_locked(self):
        from .protocol.t4.menu import ControllerMenuSnapshot, build_controller_menu_request, decode_menu_records
        scope = (self._route_name, self.session_state.generation)
        sequence = 0
        seen = {0}
        records = []
        started = time.monotonic()
        for page in range(16):
            if self._should_yield is not None and self._should_yield():
                raise NiceReadPreemptedError("Menu yielded to a pending command")
            if time.monotonic() - started > 15:
                raise NiceProtocolError("Menu continuation deadline exceeded")
            response, plains = self._t4_request_locked("DMP", build_controller_menu_request(sequence), 0, 3, self.t4_timeout_ms)
            self._raise_response_error(response, "T4_REQUEST")
            matches = [value for plain in plains if (value := checked_dmp_reply(plain, target=(0, 3), group=0, parameter=0x10, operation=0x19, allow_continuation=True)) is not None]
            if len(matches) != 1:
                raise NiceProtocolError("Menu requires exactly one matching page")
            reply = matches[0]
            decoded = decode_menu_records(reply.value, group=4)
            records.extend(decoded)
            if len(records) > 512:
                raise NiceProtocolError("Menu exceeds record limit")
            if scope != (self._route_name, self.session_state.generation):
                raise NiceProtocolError("Menu session changed during inspection")
            if reply.finished:
                return ControllerMenuSnapshot(tuple(records), scope, page + 1, self.device_id)
            if not decoded or reply.sequence in seen:
                raise NiceProtocolError("Menu continuation did not progress")
            sequence = reply.sequence
            seen.add(sequence)
        raise NiceProtocolError("Menu exceeds page limit")

    def read_dmp_info(
        self, group: int, parameter: int, *, preemptible: bool = False
    ) -> DmpInfo | None:
        """Read the value format (DMP INFO) of one controller register.

        A preemptible read yields to a pending gate command before it is sent.
        """
        return self._run_with_reconnect(
            lambda: self._read_dmp_info_locked(group, parameter, preemptible=preemptible),
            preemptible=preemptible,
        )

    def read_dmp_indexed(
        self, group: int, parameter: int, index: int, *, preemptible: bool = False
    ) -> bytes | None:
        """Read one element of an indexed (array) controller register."""
        return self._run_with_reconnect(
            lambda: self._read_dmp_indexed_locked(group, parameter, index, preemptible=preemptible),
            preemptible=preemptible,
        )

    def read_info_xml(self) -> str:
        """Read raw INFO XML from the BiDi-WiFi."""
        return self._run_with_reconnect(self._read_info_xml_locked)

    def read_dmp_value(self, group: int, parameter: int, *, preemptible: bool = False) -> bytes | None:
        """Read one parameter without a broad status scan."""
        return self._run_with_reconnect(lambda: self._read_dmp_value_locked(
            group, parameter, operation=0x19, preemptible=preemptible,
        ), preemptible=preemptible)

    def read_logs(
        self,
        event_count: int = LOG_EVENTS_PER_SCOPE,
    ) -> NiceLogSnapshot:
        """Read a bounded interface and automation event log."""
        return self._run_with_reconnect(
            lambda: self._read_logs_locked(event_count)
        )

    def read_t4_logs(
        self,
        max_rows: int = MAX_T4_LOG_ROWS,
        *,
        preemptible: bool = False,
    ) -> tuple[ControllerHistoryRow, ...]:
        """Read one page of the controller event history (read-only)."""
        return self._run_with_reconnect(
            lambda: self._read_t4_logs_locked(max_rows, preemptible=preemptible),
            preemptible=preemptible,
        )

    def read_groups(self) -> NiceGroupSnapshot:
        """Read a bounded, redacted summary of local access groups."""
        return self._run_with_reconnect(self._read_groups_locked)

    def read_core_tables(self):
        from .core_inspection import CoreTableReader
        return CoreTableReader(self).read()

    def read_device_inventory(self):
        from .protocol.nhk.lifecycle import parse_inventory

        return self._run_with_reconnect(
            lambda: parse_inventory(self._read_info_xml_locked().encode()),
            preemptible=True,
        )

    def read_boot_state(self, operation, interface_id, *, before_dispatch=None):
        from .protocol.nhk.lifecycle import boot_read_body, parse_boot_read

        body = boot_read_body(operation, interface_id)

        def execute():
            if before_dispatch is not None:
                before_dispatch()
            response = self._signed_exchange_locked("T4_UPDATE", body)
            return parse_boot_read(response, operation, interface_id)

        return self._run_with_reconnect(execute, preemptible=True)

    def read_pairings(self, *, background=False):
        return self._run_with_reconnect(self._read_pairings_locked, preemptible=True)

    def _read_pairings_locked(self):
        return parse_pairings(self._signed_exchange_locked("PAIRINGS"))

    def change_user(self, target, operation, role, *, before_dispatch=None):
        if operation not in {"approve", "edit"}:
            raise NiceParameterError("Unresolved access-management operation")
        def execute():
            snapshot = self._read_pairings_locked()
            validate_user_change(snapshot, (self.credentials.username,self.credentials.source), target, operation, role)
            if before_dispatch is not None:
                before_dispatch()
            if self._should_yield is not None and self._should_yield():
                error = NiceReadPreemptedError("Access change yielded before dispatch")
                error.delivery = "not_sent"
                raise error
            kind = "USER_NEW" if operation == "approve" else "USER_EDIT"
            response = self._signed_exchange_locked(kind,user_change_body(target,role))
            parse_response(response,kind)
            verified = self._read_pairings_locked()
            current = verified.principal(*target.identity)
            if current is None or current.role is not role:
                raise NiceBidiConnectionError("Access mutation was acknowledged but readback did not confirm it")
            if not user_metadata_preserved(target, current):
                raise NiceBidiConnectionError("Access mutation was acknowledged but readback changed user metadata")
            return verified
        return self._run_command_once(execute,before_dispatch=before_dispatch)

    def identify_interface(self, *, before_dispatch=None):
        def execute():
            request_id = self._next_request_id()
            xml = self._start_request(request_id,"IDENTIFY") + "</Request>\r\n"
            parse_response(self._send_locked(xml,expected_type="IDENTIFY",expected_id=request_id),"IDENTIFY")
        return self._run_command_once(execute,before_dispatch=before_dispatch)

    def update_interface_name(self, name: str, *, before_dispatch=None) -> None:
        """Update the shared Wi-Fi interface name once."""
        validated = validate_interface_name(name)
        self._run_command_once(
            lambda: self._change_interface_locked(
                build_update_name_body(validated)
            ), before_dispatch=before_dispatch,
        )

    def update_interface_clock(self, clock: NiceInterfaceClock, *, before_dispatch=None) -> None:
        """Update the shared Wi-Fi interface clock once."""
        body = build_update_clock_body(clock)
        self._run_command_once(lambda: self._change_interface_locked(body), before_dispatch=before_dispatch)

    def reboot_interface(self, *, before_dispatch=None) -> None:
        """Request one shared Wi-Fi interface reboot."""
        self._run_command_once(
            lambda: self._change_interface_locked(build_reboot_body()), before_dispatch=before_dispatch,
        )

    def send_action(self, action: str, *, before_dispatch=None) -> None:
        """Send a high-level DoorAction command."""
        if action not in {"open", "stop", "close"}:
            raise ValueError("action must be open, stop, or close")
        self._run_command_once(lambda: self._send_action_locked(action), before_dispatch=before_dispatch)

    def send_dep_action(self, action: str, *, before_dispatch=None) -> None:
        """Send a low-level DEP action command."""
        if action not in DEP_ACTION_COMMANDS:
            valid = ", ".join(sorted(DEP_ACTION_COMMANDS))
            raise ValueError(f"action must be one of: {valid}")
        self._run_command_once(lambda: self._send_dep_action_locked(action), before_dispatch=before_dispatch)

    def send_motor_action(self, motor: int, direction: str, *, before_dispatch=None, on_dispatch=None):
        """Send one manual pulse/stop; never retry an uncertain movement."""
        from .protocol.t4.motor_actions import build_motor_action_frame
        frame = build_motor_action_frame(motor, direction)

        def send():
            if before_dispatch is not None:
                before_dispatch()
            if on_dispatch is not None:
                on_dispatch()
            response, _ = self._t4_request_locked("DEP", frame, 0, 3, self.t4_timeout_ms)
            self._raise_response_error(response, "T4_REQUEST")

        return self._run_command_once(send, before_dispatch=before_dispatch)

    def send_t4_action(self, action: str, *, before_dispatch=None) -> None:
        """Send a T4 action as the NHK `T4Action` service, the way MyNice Welcome drives IT4WIFI modules."""
        if action not in DEP_ACTION_COMMANDS:
            valid = ", ".join(sorted(DEP_ACTION_COMMANDS))
            raise ValueError(f"action must be one of: {valid}")
        self._run_command_once(lambda: self._send_t4_action_locked(action), before_dispatch=before_dispatch)

    def write_dmp_register(
        self,
        group: int,
        parameter: int,
        value: int,
        *,
        size: int = 1,
        byte_order: str = "big",
        before_dispatch: Callable[[], None] | None = None,
    ) -> CommandReceipt:
        """Write a BusT4/DMP register."""
        if size < 1:
            raise ValueError("size must be at least 1")
        if value < 0:
            raise ValueError("value must be non-negative")
        if value > (1 << (size * 8)) - 1:
            raise ValueError(f"value must fit in {size} byte(s)")
        payload = value.to_bytes(size, byte_order)
        return self._run_command_once(
            lambda: self._write_dmp_register_locked(group, parameter, payload), before_dispatch=before_dispatch
        )

    def test_connection(self) -> NiceBidiStatus:
        """Authenticate and read status once."""
        try:
            return self.read_status()
        except NiceBidiConnectionError as err:
            error_code = nice_bidi_error_code(err)
            if error_code not in DMP_STATUS_NHK_FALLBACK_ERROR_CODES:
                raise
            info = self.read_info()
            if device_info_supports_nhk_status(info, self.device_id):
                try:
                    return self.read_nhk_status()
                except NiceBidiError:
                    _LOGGER.debug(
                        "Nice NHK status validation failed after DMP Code %s",
                        error_code,
                        exc_info=True,
                    )
            if error_code == "5":
                raise err from None
            return NiceBidiStatus(
                state=None,
                position=None,
                current_position=None,
                closed_position=None,
                open_position=None,
                registers={},
            )

    def write_parameter(self, prepared: PreparedParameterWrite, *, before_dispatch: Callable[[], None] | None = None) -> CommandReceipt:
        """Send the parameter engine's exact validated payload to its scoped target."""
        target = prepared.address
        if (target is None or target.device_id != self.device_id
                or (target.address, target.endpoint) != (0, 3)
                or (target.group, target.parameter) != (prepared.setting.group, prepared.setting.parameter)
                or (target.index is None and prepared.setting not in (SETTINGS_BY_REGISTER.get((target.group, target.parameter)), TYPED_SETTINGS_BY_REGISTER.get((target.group, target.parameter))))):
            raise NiceParameterError("Prepared parameter has an incompatible target or definition")
        if target.index is not None:
            current = self.parameters.prepare_indexed_write(prepared.setting, prepared.value, target.index)
            if current != prepared:
                raise NiceParameterError("Motor metadata changed before writing")
        if not prepared.payload or prepared.byte_order not in {"big", "little"}:
            raise NiceParameterError("Prepared parameter has an invalid value format")
        if prepared.metadata is not None:
            if self.parameters.info_for(target) != prepared.metadata:
                raise NiceParameterError("Prepared controller metadata changed")
            expected_payload = ParameterCodec(prepared.metadata, transformation_ratio=self.parameters.position_ratio()).encode(prepared.value)
        elif isinstance(prepared.value, int) and not isinstance(prepared.value, bool):
            expected_payload = prepared.value.to_bytes(len(prepared.payload), prepared.byte_order)
        else:
            raise NiceParameterError("Prepared scalar value is invalid")
        if prepared.payload != expected_payload:
            raise NiceParameterError("Prepared parameter payload is inconsistent")
        return self._run_command_once(
            lambda: self._write_dmp_register_locked(target.group, target.parameter, prepared.payload, **({"index": target.index} if target.index is not None else {})),
            before_dispatch=before_dispatch,
        )

    def _run_with_reconnect(self, operation: Callable[[], Any], *, preemptible: bool = False) -> Any:
        last_error: Exception | None = None
        with self._lock:
            for attempt in range(2):
                try:
                    if preemptible and self._should_yield is not None and self._should_yield():
                        raise NiceReadPreemptedError("Read yielded before connecting")
                    self._ensure_connected_locked()
                    if preemptible and self._should_yield is not None and self._should_yield():
                        raise NiceReadPreemptedError("Read yielded after connecting")
                    return operation()
                except (OSError, ssl.SSLError, NiceBidiConnectionError) as exc:
                    if nice_bidi_error_code(exc) in {"3", "4"} and getattr(exc,"request_type",None) != "CONNECT":
                        self._session_key = None
                        self.session_state.invalidate(nice_bidi_error_code(exc))
                        if attempt == 0 and self._transport is not None and self._transport.connected:
                            self._connect_locked()
                            continue
                        raise NiceBidiAuthError("Session/signature verification was rejected after bounded recovery",layer="nhk",code=nice_bidi_error_code(exc),request_type="CONNECT") from exc
                    if is_request_rejection(exc):
                        raise
                    if preemptible and self._should_yield is not None and self._should_yield():
                        self._close_locked()
                        raise NiceReadPreemptedError("Read reconnect yielded to urgent work") from exc
                    last_error = exc
                    self._close_locked()
                    if attempt == 0:
                        _LOGGER.debug(
                            "Nice %s operation failed; reconnecting once: %s",
                            self._route_name,
                            exc.__class__.__name__,
                        )
                        self._reconnect_count += 1
                        time.sleep(1.0)
            assert last_error is not None
            raise NiceBidiConnectionError(str(last_error)) from last_error

    def _run_command_once(self, operation: Callable[[], Any], *, before_dispatch: Callable[[], None] | None = None) -> Any:
        """Run a write once so an ambiguous response cannot duplicate movement."""
        with self._lock:
            if before_dispatch is not None:
                before_dispatch()
            try:
                self._ensure_connected_locked()
            except (NiceBidiError, OSError) as exc:
                self._close_locked()
                exc.delivery = "not_sent"
                raise
            if before_dispatch is not None:
                try:
                    before_dispatch()
                except Exception as err:
                    err.delivery = "not_sent"
                    raise
            try:
                return operation()
            except NiceBidiAuthError:
                self._close_locked()
                raise
            except (OSError, ssl.SSLError, NiceBidiConnectionError) as exc:
                if nice_bidi_error_code(exc) in {"3", "4"}:
                    self._session_key = None
                    self.session_state.invalidate(nice_bidi_error_code(exc))
                if is_request_rejection(exc):
                    raise
                self._close_locked()
                raise NiceBidiConnectionError(str(exc)) from exc

    def _open_locked(self) -> None:
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                _LOGGER.debug(
                    "Opening Nice %s TLS connection to %s:%s (attempt %s/3)",
                    self._route_name,
                    self.host,
                    self.port,
                    attempt + 1,
                )
                self._set_transport(
                    self._transport_factory(self.host, self.port, self.timeout)
                )
                _LOGGER.debug(
                    "Nice %s TLS connection established to %s:%s",
                    self._route_name,
                    self.host,
                    self.port,
                )
                return
            except (OSError, ssl.SSLError) as exc:
                last_error = exc
                if attempt < 2:
                    _LOGGER.debug(
                        "Nice %s TLS connection attempt %s failed: %s: %s",
                        self._route_name,
                        attempt + 1,
                        exc.__class__.__name__,
                        exc,
                    )
                    time.sleep(0.75 * (attempt + 1))
        assert last_error is not None
        raise NiceBidiConnectionError(str(last_error)) from last_error

    def _connect_locked(self) -> None:
        self.session_state.before_connect()
        client_challenge = f"{secrets.randbits(32):08X}"
        xml = (
            self._start_request(0, "CONNECT")
            + f'<Authentication cc="{client_challenge}" username="{_xml_escape(self.credentials.username)}"/>\r\n'
            + "</Request>\r\n"
        )
        response = self._send_locked(xml, expected_type="CONNECT", expected_id=0)
        text = _printable(response)
        server_challenge = _attr(text, "sc")
        auth_match = re.search(r"<Authentication\b([^>]*)>", text)
        session_id = _attr(auth_match.group(1), "id") if auth_match else None
        if "<Error>" in text:
            self.session_state.rejected(nice_bidi_error_code(text))
            raise NiceBidiAuthError(_response_error_summary(response), layer="nhk",
                                   code=nice_bidi_error_code(text), request_type="CONNECT")
        if not server_challenge or session_id is None:
            raise NiceBidiConnectionError(
                "CONNECT response was empty or missing session data"
            )

        try:
            parsed_session_id = int(session_id)
            server_bytes = _reverse_hex(server_challenge)
            if parsed_session_id < 0 or not server_bytes:
                raise ValueError("Invalid session fields")
        except ValueError as err:
            raise NiceProtocolError("Invalid NHK session fields") from err
        self._session_id = parsed_session_id
        self._sequence = 1
        self.session_state.connected()
        self._session_key = _sha256(
            self.credentials.password,
            server_bytes,
            _reverse_hex(client_challenge),
        )
        _LOGGER.debug(
            "Nice %s NHK authentication succeeded with session id %s",
            self._route_name,
            self._session_id,
        )

    def _ensure_connected_locked(self) -> None:
        # A failed reader means the peer already closed or reset the session.
        # Reconnecting before the request is sent is safe even for commands.
        if (
            self._transport is not None
            and self._transport.connected
            and self._session_key is not None
            and (self._dispatcher is None or self._dispatcher.failure is None)
        ):
            return
        self.session_state.before_connect()
        self._close_locked()
        self._open_locked()
        self._connect_locked()

    def _close_locked(self) -> None:
        # Detach under the same short lock used by registration/reconnection.
        # Never hold it while closing a dispatcher, joining a reader or doing I/O.
        with self._callback_lock:
            transport = self._transport
            dispatcher = self._dispatcher
            self._transport = None
            self._dispatcher = None
        if dispatcher is not None:
            try:
                dispatcher.close()
            except OSError:
                _LOGGER.debug("Nice dispatcher close failed", exc_info=True)
        elif transport is not None:
            try:
                transport.close()
            except OSError:
                _LOGGER.debug("Nice transport close failed", exc_info=True)
        self._session_key = None
        self._session_id = 0
        self._sequence = 1
        self.session_state.closed()

    def _start_request(self, request_id: int, request_type: str) -> str:
        return (
            f'<Request gw="gwID" id="{request_id}" protocolType="NHK" '
            f'protocolVersion="1.0" source="{_xml_escape(self.credentials.source)}" '
            f'target="{_xml_escape(self.credentials.target_mac)}" type="{request_type}">\r\n'
        )

    def _next_request_id(self) -> int:
        request_id = (self._sequence << 8) | (self._session_id & 0xFF)
        self._sequence += 1
        return request_id

    def _sign(self, xml_command: str) -> str:
        if self._session_key is None:
            raise NiceBidiConnectionError("not authenticated")
        return base64.b64encode(
            _sha256(_sha256(xml_command.encode("utf-8")), self._session_key)
        ).decode("ascii")

    def _signed_request_with_id(
        self, request_type: str, body: str = ""
    ) -> tuple[str, int]:
        request_id = self._next_request_id()
        xml_command = self._start_request(request_id, request_type) + body
        return (
            xml_command + f"<Sign>{self._sign(xml_command)}</Sign>\r\n</Request>\r\n",
            request_id,
        )

    def _signed_exchange_locked(self, request_type: str, body: str = "") -> bytes:
        xml, request_id = self._signed_request_with_id(request_type, body)
        return self._send_locked(
            xml, expected_type=request_type, expected_id=request_id
        )

    def _signed_exchange_frames_locked(
        self,
        request_type: str,
        body: str = "",
        *,
        post_response_listen_seconds: float = 0.0,
        interrupt: Callable[[], bool] | None = None,
    ) -> list[bytes]:
        xml, request_id = self._signed_request_with_id(request_type, body)
        return self._send_frames_locked(
            xml,
            expected_type=request_type,
            expected_id=request_id,
            post_response_listen_seconds=post_response_listen_seconds,
            interrupt=interrupt,
        )

    def _send_locked(
        self, xml: str, expected_type: str | None, expected_id: int | None
    ) -> bytes:
        frames = self._send_frames_locked(
            xml, expected_type=expected_type, expected_id=expected_id
        )
        for response in frames:
            if self._matches_response(response, expected_type, expected_id):
                return response
        raise NiceBidiConnectionError("device did not respond")

    def _send_frames_locked(
        self,
        xml: str,
        expected_type: str | None,
        expected_id: int | None,
        *,
        post_response_listen_seconds: float = 0.0,
        interrupt: Callable[[], bool] | None = None,
    ) -> list[bytes]:
        dispatcher = self._dispatcher
        if dispatcher is None:
            raise NiceBidiConnectionError("socket is not open")
        _LOGGER.debug(
            "Sending Nice %s request type=%s id=%s to %s:%s",
            self._route_name,
            expected_type or "unknown",
            expected_id if expected_id is not None else "unknown",
            self.host,
            self.port,
        )
        frames = dispatcher.exchange(
            _frame(xml),
            expected_type=expected_type,
            expected_id=expected_id,
            timeout=self.timeout,
            post_response_listen_seconds=post_response_listen_seconds,
            interrupt=interrupt,
        )
        if frames:
            _LOGGER.debug(
                "Returning Nice %s exchange with %s frame(s), last=%s",
                self._route_name,
                len(frames),
                _response_summary(frames[-1]),
            )
            return frames
        return []

    def _matches_response(
        self, response: bytes, expected_type: str | None, expected_id: int | None
    ) -> bool:
        return response_matches(response, expected_type, expected_id)

    def _send_action_locked(self, action: str) -> None:
        self._send_service_locked("DoorAction", action)

    def _send_t4_action_locked(self, action: str) -> None:
        # MyNice Welcome AutomationAction: base64 of the 3-digit hex code, e.g. partial open 1 = "005" -> "MDA1"
        code = base64.b64encode(f"{DEP_ACTION_COMMANDS[action]:03x}".encode()).decode()
        self._send_service_locked("T4Action", code)

    def _send_service_locked(self, service: str, value: str) -> None:
        body = (
            "<Devices>\r\n"
            f'<Device id="{self.device_id}">\r\n'
            "<Services>\r\n"
            f"<{service}>{value}</{service}>\r\n"
            "</Services>\r\n"
            "</Device>\r\n"
            "</Devices>\r\n"
        )
        response = self._signed_exchange_locked("CHANGE", body)
        self._raise_response_error(response, "CHANGE")

    def _change_interface_locked(self, body: str) -> None:
        response = self._signed_exchange_locked("CHANGE", body)
        if "<Error>" in _printable(response):
            raise NiceBidiConnectionError(_response_error_summary(response))

    def _send_dep_action_locked(self, action: str) -> None:
        response, _ = self._t4_request_locked(
            "DEP",
            build_dep_action_frame(DEP_ACTION_COMMANDS[action]),
            0x00,
            0x03,
            self.t4_timeout_ms,
        )
        self._raise_response_error(response, "T4_REQUEST")

    def _read_dmp_info_locked(
        self, group: int, parameter: int, *, preemptible: bool = False
    ) -> DmpInfo | None:
        try:
            value = self._read_dmp_value_locked(
                group, parameter, flags=DMP_INFO_FLAGS, operation=0x09, preemptible=preemptible
            )
        except NiceProtocolError:
            self.parameters.record_info(self.parameters.address(group, parameter), None, state=SupportState.INVALID)
            raise
        if value is None:
            address = self.parameters.address(group, parameter)
            if self.parameters.support_state(address, "info") is SupportState.UNKNOWN:
                self.parameters.record_info(address, None, state=SupportState.UNAVAILABLE)
            return None
        info = decode_dmp_info(value)
        self.parameters.record_info(self.parameters.address(group, parameter), info, raw=value,
                                    state=SupportState.SUPPORTED if info else SupportState.INVALID)
        return info

    def _read_dmp_indexed_locked(
        self, group: int, parameter: int, index: int, *, preemptible: bool = False
    ) -> bytes | None:
        return self._read_dmp_value_locked(
            group, parameter, index=index, operation=0x19, preemptible=preemptible
        )

    def _read_dmp_value_locked(
        self,
        group: int,
        parameter: int,
        *,
        operation: int,
        flags: int = 0x99,
        index: int | None = None,
        preemptible: bool = False,
    ) -> bytes | None:
        """Send one DMP GET or INFO and return the value of the matching reply, or None."""
        if preemptible and self._should_yield is not None and self._should_yield():
            raise NiceReadPreemptedError("DMP read yielded to a pending command")
        address = self.parameters.address(group, parameter, index=index)
        info = self.parameters.info_for(address)
        index_size = info.index_size if info and info.indexed else 1
        response, plains = self._t4_request_locked(
            "DMP",
            build_dmp_read_frame(
                *CONTROLLER_TARGET.as_tuple(), group, parameter, index, flags=flags, index_size=index_size
            ),
            *CONTROLLER_TARGET.as_tuple(),
            self.t4_timeout_ms,
        )
        if "<Error>" in _printable(response):
            self._raise_response_error(response, "T4_REQUEST")
        for plain in plains:
            try:
                parsed = checked_dmp_reply(plain, target=CONTROLLER_TARGET.as_tuple(),
                                           group=group, parameter=parameter, operation=operation)
            except NiceResponseError as err:
                if err.unsupported:
                    if operation == 0x09:
                        self.parameters.record_info(address, None, state=SupportState.UNSUPPORTED)
                    else:
                        self.parameters.record_support(address, "get", SupportState.UNSUPPORTED, error=err.code)
                    return None
                self.parameters.record_support(address, "info" if operation == 0x09 else "get",
                    SupportState.UNAVAILABLE, error=err.code)
                raise
            if parsed is None:
                continue
            # an indexed reply starts with its element index; a late reply of another element is not it
            if index is not None and not (parsed.value and len(parsed.value) >= index_size
                                         and int.from_bytes(parsed.value[:index_size], "big") == index):
                continue
            if operation == 0x19:
                self.parameters.observe(address, parsed.value)
            return parsed.value
        if operation == 0x19:
            self.parameters.record_support(address, "get", SupportState.UNAVAILABLE, error="no_matching_reply")
        return None

    def _write_dmp_register_locked(
        self,
        group: int,
        parameter: int,
        value: bytes,
        *,
        index: int | None = None,
    ) -> CommandReceipt:
        response, plains = self._t4_request_locked(
            "DMP",
            build_dmp_write_frame(
                *CONTROLLER_TARGET.as_tuple(),
                group,
                parameter,
                value,
                index=index,
            ),
            *CONTROLLER_TARGET.as_tuple(),
            self.t4_timeout_ms,
        )
        self._raise_response_error(response, "T4_REQUEST")
        address = self.parameters.address(group, parameter, index=index)
        for plain in plains:
            try:
                parsed = checked_dmp_reply(plain, target=CONTROLLER_TARGET.as_tuple(),
                                           group=group, parameter=parameter, operation=0x29)
            except NiceResponseError as err:
                self.parameters.record_support(address, "set",
                    SupportState.UNSUPPORTED if err.unsupported else SupportState.SUPPORTED, error=err.code)
                raise
            if parsed is not None:
                self.parameters.record_support(address, "set", SupportState.SUPPORTED)
                return CommandReceipt()
        if plains:
            raise NiceProtocolError("No matching controller acknowledgement for DMP write")
        return CommandReceipt(CommandAcknowledgement.UNKNOWN)

    @staticmethod
    def _raise_response_error(response: bytes, request_type: str) -> None:
        if "<Error>" not in _printable(response):
            return
        code = nice_bidi_error_code(_printable(response)) or "unknown"
        raise NiceResponseError(_response_error_summary(response), layer=ProtocolLayer.NHK,
                                code=code, request_type=request_type, unsupported=code == "5")

    def _read_dmp_register_locked(
        self,
        registers: dict[str, DmpResponse],
        daddr: int,
        dendpoint: int,
        group: int,
        parameter: int,
        *,
        required: bool,
    ) -> None:
        response, plains = self._t4_request_locked(
            "DMP",
            build_dmp_read_frame(daddr, dendpoint, group, parameter),
            daddr,
            dendpoint,
            self.t4_timeout_ms,
        )
        if "<Error>" in _printable(response):
            if required:
                self._raise_response_error(response, "T4_REQUEST")
            _LOGGER.debug(
                "Optional Nice DMP register read failed daddr=%02X dendpoint=%02X register=%02X/%02X: %s",
                daddr,
                dendpoint,
                group,
                parameter,
                _response_summary(response),
            )
            return
        for plain in plains:
            address = self.parameters.address(group, parameter, target=(daddr, dendpoint))
            try:
                parsed = checked_dmp_reply(plain, target=(daddr, dendpoint), group=group,
                                           parameter=parameter, operation=0x19)
            except NiceResponseError as err:
                self.parameters.record_support(address, "get",
                    SupportState.UNSUPPORTED if err.unsupported else SupportState.UNAVAILABLE, error=err.code)
                if err.unsupported or not required:
                    return
                raise
            if parsed is None:
                continue
            key = f"{group:02X}/{parameter:02X}"
            if (daddr, dendpoint) != CONTROLLER_TARGET.as_tuple():
                key = f"{key}@{daddr:02X}.{dendpoint:02X}"
            registers[key] = parsed
            self.parameters.observe(address, parsed.value)
            return
        if required:
            raise NiceProtocolError("No matching DMP register reply")

    def _read_status_locked(
        self,
        *,
        include_extended: bool = False,
        preemptible: bool = False,
        extra_registers: tuple[tuple[int, int], ...] = (),
    ) -> NiceBidiStatus:
        registers: dict[str, DmpResponse] = {}
        profiles = [CORE_STATUS_PROFILE]
        if include_extended:
            profiles.extend((EXTENDED_CONTROLLER_PROFILE, OXI_INFO_PROFILE))
        reads = [
            (profile.target.as_tuple(), group, parameter, profile.required)
            for profile in profiles
            for group, parameter in profile.registers
        ]
        covered = {(target, group, parameter) for target, group, parameter, _ in reads}
        for group, parameter in extra_registers:
            identity = (CONTROLLER_TARGET.as_tuple(), group, parameter)
            if identity not in covered:
                reads.append((*identity, False))
                covered.add(identity)
        position_metadata = {
            f"04/{p:02X}": self.parameters.info_for(self.parameters.address(4, p))
            for p in (0x11, 0x18, 0x19)
        }
        projected_metadata = scalar_coordinate_metadata(position_metadata)
        ratio_address = self.parameters.address(4, 0x10)
        if projected_metadata is not None and self.parameters.position_ratio() is None and any(
            info.function_type == 11 for info in projected_metadata.values()
        ) and self.parameters.observation_for(ratio_address) is None and (CONTROLLER_TARGET.as_tuple(), 4, 0x10) not in covered:
            # One opportunistic read; missing values wait for the ordinary
            # extended refresh rather than being probed on every status tick.
            reads.append((CONTROLLER_TARGET.as_tuple(), 4, 0x10, False))
        single_indexed = projected_metadata is not None and any(
            info is not None and info.indexed for info in position_metadata.values()
        )
        indexed_coordinates = any(info is not None and info.indexed for info in position_metadata.values()) or (
            projected_metadata is None and any(
                (info := self.parameters.info_for(self.parameters.address(4, p))) is not None and info.indexed
                for p in (0x12, 0x13)
            )
        )
        for target, group, parameter, required in reads:
            if preemptible and self._should_yield is not None and self._should_yield():
                raise NiceReadPreemptedError("status read yielded to a pending command")
            info = position_metadata.get(f"{group:02X}/{parameter:02X}") if target == CONTROLLER_TARGET.as_tuple() else None
            if single_indexed and info is not None and info.indexed and group == 4 and parameter in (0x11, 0x18, 0x19):
                raw = self._read_dmp_indexed_locked(group, parameter, 0, preemptible=preemptible)
                value = None
                if raw is not None and len(raw) > info.index_size and int.from_bytes(raw[:info.index_size], "big") == 0:
                    value = raw[info.index_size:]
                registers[f"{group:02X}/{parameter:02X}"] = DmpResponse(
                    plain_hex="", group=group, parameter=parameter, operation=0x19, value=value,
                )
            else:
                self._read_dmp_register_locked(registers, *target, group, parameter, required=required)
                if target == CONTROLLER_TARGET.as_tuple() and (group, parameter) == (4, 0x10) and "04/10" not in registers:
                    self.parameters.observe(ratio_address, None)
        # Only a coherent single-element vector has a scalar projection. Other
        # indexed fields retain their typed repository entries and no aggregate.
        scalar_registers = {
            key: replace(parsed, value=None)
            if (indexed_coordinates and not single_indexed and key in {"04/11", "04/18", "04/19"})
            or (key not in position_metadata and
                (info := self.parameters.info_for(self.parameters.address(parsed.group, parsed.parameter))) is not None and info.indexed)
            else parsed
            for key, parsed in registers.items()
        }
        status = status_from_dmp_registers(
            scalar_registers,
            position_metadata=projected_metadata if single_indexed else position_metadata if any(position_metadata.values()) else None,
            hardware_info=self.parameters.info_for(self.parameters.address(4, 0xD2)),
            transformation_ratio=self.parameters.position_ratio(),
        )
        if any(
            self.parameters.info_for(self.parameters.address(4, p)) != position_metadata[f"04/{p:02X}"]
            for p in (0x11, 0x18, 0x19)
        ):
            status = replace(status, position=None, current_position=None, open_position=None,
                             closed_position=None,
                             registers=dict(status.registers) | {"Position/Invalid": "coordinate_metadata_changed"},
                             fresh_registers=status.fresh_registers | {"Position/Invalid"})
        values = {}
        for key, parsed in registers.items():
            if "@" in key:
                continue
            setting = SETTINGS_BY_REGISTER.get((parsed.group, parsed.parameter))
            if setting and setting.legacy_status:
                observation = self.parameters.observe(self.parameters.address(setting.group, setting.parameter), parsed.value)
                values[setting.key] = (
                    bool(observation.raw_value) if setting.kind == "boolean" and isinstance(observation.raw_value, (int, bool))
                    else observation.raw_value if isinstance(observation.raw_value, (int, bool)) else None
                )
        times = {}
        bindings = {**STATUS_FIELD_REGISTERS, **CORE_FIELD_REGISTERS, "position": "04/11"}
        for name, key in bindings.items():
            if key not in registers:
                continue
            group, parameter = (int(x, 16) for x in key.split("/"))
            info = position_metadata.get(key)
            index = 0 if single_indexed and info is not None and info.indexed else None
            observation = self.parameters.observation_for(self.parameters.address(group, parameter, index=index))
            if observation:
                times[name] = observation.monotonic
        return replace(status, observation_times=times, **values)

    def _read_nhk_status_locked(self, *, preemptible: bool = False) -> NiceBidiStatus:
        interrupt = self._should_yield if preemptible else None
        frames = self._signed_exchange_frames_locked(
            "STATUS",
            post_response_listen_seconds=NHK_STATUS_POST_RESPONSE_LISTEN_SECONDS,
            interrupt=interrupt,
        )
        if interrupt is not None and interrupt():
            # The window may have closed before DoorStatus arrived; later
            # frames are applied as events and the command refreshes status.
            raise NiceReadPreemptedError("status read yielded to a pending command")
        for frame in frames:
            if "<Error>" in _printable(frame):
                raise NiceBidiConnectionError(_response_error_summary(frame))
        return _parse_nhk_status_frames(frames, self.device_id)

    def _read_info_xml_locked(self) -> str:
        response = self._signed_exchange_locked("INFO")
        text = _printable(response)
        if "<Error>" in text:
            raise NiceBidiConnectionError(_response_error_summary(response))
        return _xml_payload(response)

    def _read_info_locked(self) -> NiceBidiDeviceInfo:
        return parse_info_xml(self._read_info_xml_locked(), self.device_id)

    def _read_logs_locked(self, event_count: int) -> NiceLogSnapshot:
        response = self._signed_exchange_locked(
            "LOGS",
            build_logs_body(self.device_id, event_count),
        )
        if "<Error>" in _printable(response):
            raise NiceBidiConnectionError(_response_error_summary(response))
        return parse_logs_xml(_xml_payload(response))

    def _read_t4_logs_locked(
        self, max_rows: int, *, preemptible: bool = False
    ) -> tuple[ControllerHistoryRow, ...]:
        if preemptible and self._should_yield is not None and self._should_yield():
            raise NiceReadPreemptedError("history read yielded to a pending command")
        response = self._signed_exchange_locked(
            "T4_LOGS",
            build_t4_logs_body(self.device_id, max_rows),
        )
        # A rejected or malformed reply must not drop a working session.
        if "<Error>" in _printable(response):
            raise NiceUnsupportedError(_response_error_summary(response))
        try:
            return parse_t4_logs_xml(_xml_payload(response))
        except NiceProtocolError as err:
            raise NiceUnsupportedError(str(err)) from err

    def _read_groups_locked(self) -> NiceGroupSnapshot:
        response = self._signed_exchange_locked("GROUPS")
        if "<Error>" in _printable(response):
            raise NiceBidiConnectionError(_response_error_summary(response))
        return parse_groups_xml(_xml_payload(response))

    def _t4_request_locked(
        self,
        protocol: str,
        plain_payload: bytes,
        daddr: int,
        dendpoint: int,
        tout_ms: int,
    ) -> tuple[bytes, list[bytes]]:
        body = self._t4_request_body(protocol, plain_payload, daddr, dendpoint, tout_ms)
        response = self._signed_exchange_locked("T4_REQUEST", body)
        plains = self._decrypt_t4_payloads(response)
        _LOGGER.debug(
            "Nice T4 %s request daddr=%02X dendpoint=%02X returned %s payload(s)",
            protocol,
            daddr,
            dendpoint,
            len(plains),
        )
        return response, plains

    @staticmethod
    def _t4_request_body(protocol, plain_payload, daddr, dendpoint, tout_ms):
        """Build the same envelope for synchronous and motor-session exchanges."""
        key = _random_t4_key()
        encrypted = _xor_sha256(plain_payload, key)
        encrypted_b64 = base64.b64encode(encrypted).decode("ascii")
        key_b64 = base64.b64encode(key).decode("ascii")
        timeout_attribute = f' tout="{tout_ms}"' if tout_ms is not None else ""
        return (
            '<Interface id="1">\r\n'
            f'<Protocol{timeout_attribute}>{protocol}</Protocol>\r\n'
            f"<DAddress>{daddr:02X}</DAddress>\r\n"
            f"<DEndpoint>{dendpoint:02X}</DEndpoint>\r\n"
            f'<T4 id="1" len="{len(encrypted_b64)}" key="{key_b64}" '
            f'DAddress="{daddr}" DEndpoint="{dendpoint}">{encrypted_b64}</T4>\r\n'
            "</Interface>\r\n"
        )

    def _decrypt_t4_payloads(self, response: bytes) -> list[bytes]:
        return _decrypt_t4_payloads_from_frame(response)
