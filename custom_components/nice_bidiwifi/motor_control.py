"""Per-motor cover feedback and owned, bounded manual-command movement jobs."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import partial
import math
import threading
import time

from homeassistant.exceptions import HomeAssistantError

from .ecosystem_catalog import require_gate_adapter
from .errors import NiceBidiError, NiceParameterError, NiceReadPreemptedError
from .models.commands import CommandKind, NiceCommand
from .protocol.t4.motor_actions import build_motor_action_frame
from .protocol.t4.values import ParameterCodec
from .parameters import SupportState

HEARTBEAT_SECONDS = 0.4
FEEDBACK_INTERVAL = 0.25
FEEDBACK_MAX_AGE = 2.0
PROGRESS_TIMEOUT = 3.0
MAX_TRAVEL_SECONDS = 60.0
AUTH_REFRESH_SECONDS = 10.0
POSITION_PARAMETERS = (0x11, 0x18, 0x19)
MAX_PENDING_PULSES = 4


class _TargetReached(NiceParameterError):
    """Fresh feedback completed a target before another pulse dispatched."""


@dataclass(frozen=True)
class MotorPosition:
    percent: float
    measured_percent: float
    raw: int
    opened: int
    closed: int
    captured: float


@dataclass
class _Movement:
    motor: int
    target: float
    scope: object
    generation: int
    identity: tuple
    cancelled: threading.Event = field(default_factory=threading.Event)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    direction: str | None = None
    transmitted: bool = False
    error: Exception | None = None
    reason: str | None = None
    started_at: float | None = None
    last_pulse: float = 0
    metadata: tuple = ()
    parameters: tuple = ()
    channel: object | None = None
    pulses: set = field(default_factory=set)
    authentication: asyncio.Task | None = None
    ratio: int | None = None
    limits: tuple = ()
    last_feedback: float = 0
    last_progress: float = 0
    best_position: float | None = None
    peer: float | None = None
    stop_task: asyncio.Task | None = None


class MotorControlRuntime:
    """One movement owner per entry; all start/stop IO remains single-send."""

    def __init__(self, owner):
        self.owner = owner
        self.current = None
        self.closing = False
        self.last_error = None
        self.last_error_detail = None
        self.last_error_code = None
        self.last_error_layer = None
        self.last_timing = None
        self.last_reason = None
        self.last_stop = None
        self.unconfirmed_stops = set()
        self.feedback_epoch = 0
        self.last_stop_at = {}
        self._request_lock = asyncio.Lock()
        self._pending_stops = 0
        self._stops_done = asyncio.Event()
        self._stops_done.set()

    @property
    def busy(self):
        return self.current is not None

    @property
    def active(self):
        return self.current is not None and self.current.transmitted

    def position_parameters(self):
        """Use the controller's explicit closing limit when no closing target exists.

        MyNice Pro names 04/13 CTRL_POSITION_MINIMUM_CLOSING and labels its
        indexed elements per motor. Never invent zero or substitute INFO.min.
        An advertised 04/19 always takes precedence, even if its GET fails.
        """
        repository = self.owner.parameters
        if repository.info_for(repository.address(4, 0x19)) is not None:
            return POSITION_PARAMETERS
        if repository.info_for(repository.address(4, 0x13)) is not None:
            return (0x11, 0x18, 0x13)
        return POSITION_PARAMETERS

    def metadata(self):
        repository = self.owner.parameters
        return tuple(
            repository.info_for(repository.address(4, p)) for p in self.position_parameters()
        )

    @property
    def motor_count(self):
        current = self.metadata()[0]
        if (
            current
            and current.indexed
            and current.array_size
            and 1 <= current.array_size <= 16
        ):
            return current.array_size
        return 0

    def position(self, motor):
        if (
            isinstance(motor, bool)
            or not isinstance(motor, int)
            or not 0 <= motor < self.motor_count
        ):
            return None
        metadata = self.metadata()
        if any(
            info is None or not info.indexed or info.array_size != self.motor_count
            for info in metadata
        ):
            return None
        repository = self.owner.parameters
        ratio = self.owner.configuration.position_ratio()
        codecs = [ParameterCodec(info, transformation_ratio=ratio) for info in metadata]
        if (
            any(
                not codec.readable or not codec.numeric or codec.kind != "number"
                for codec in codecs
            )
            or len({codec.unit for codec in codecs}) != 1
        ):
            return None
        observations = [
            repository.observation_for(repository.address(4, p, index=motor))
            for p in self.position_parameters()
        ]
        if any(
            observation is None
            or isinstance(observation.raw_value, bool)
            or not isinstance(observation.raw_value, int)
            for observation in observations
        ):
            return None
        if any(
            (info.minimum is not None and observation.raw_value < info.minimum)
            or (info.maximum is not None and observation.raw_value > info.maximum)
            for info, observation in zip(metadata, observations, strict=True)
        ):
            return None
        try:
            values = [
                codec.engineering(observation.raw_value)
                for codec, observation in zip(codecs, observations, strict=True)
            ]
        except NiceParameterError:
            return None
        if not 0 <= time.monotonic() - observations[0].monotonic <= 60:
            return None
        current, opened, closed = values
        if opened == closed:
            return None
        percent = float((current - closed) * 100 / (opened - closed))
        if not math.isfinite(percent):
            return None
        return MotorPosition(
            max(0.0, min(100.0, percent)),
            percent,
            observations[0].raw_value,
            observations[1].raw_value,
            observations[2].raw_value,
            observations[0].monotonic,
        )

    def profile_supported(self):
        """Match confirmed controller capabilities, not a product-name guess.

        The app's manual movement path has bindings for at most two motors.
        Its configuration mover is enabled by the position menu's canSet flag.
        """
        if self.motor_count not in (1, 2):
            return False
        metadata = self.metadata()
        if any(
            info is None or not info.indexed or info.array_size != self.motor_count
            for info in metadata
        ):
            return False
        codecs = [
            ParameterCodec(
                info, transformation_ratio=self.owner.configuration.position_ratio()
            )
            for info in metadata
        ]
        if (
            any(
                not codec.readable or not codec.numeric or codec.kind != "number"
                for codec in codecs
            )
            or len({codec.unit for codec in codecs}) != 1
        ):
            return False
        try:
            require_gate_adapter(self.owner.device_info)
            for codec in codecs:
                codec.engineering(0)
        except (NiceBidiError, HomeAssistantError):
            return False
        repository = self.owner.parameters
        if any(
            repository.support_for(repository.address(4, p, index=i), "get")
            is SupportState.UNSUPPORTED
            for p in self.position_parameters()
            for i in range(self.motor_count)
        ):
            return False
        snapshot = self.owner.controller_menu.snapshot
        position_bindings = {
            (4, p)
            for p in (
                0x12,
                0x13,
                0x18,
                0x19,
                0x1B,
                0x1C,
                0x1D,
                0x21,
                0x22,
                0x23,
                0x24,
                0x25,
            )
        }
        return bool(
            snapshot
            and snapshot.complete
            and any(
                row.binding in position_bindings
                and not row.is_group
                and row.installer_get
                and row.installer_set
                for row in snapshot.records
            )
        )

    def block_reason(self, motor, *, stop=False):
        owner = self.owner
        if isinstance(motor, bool) or not isinstance(motor, int) or motor not in (0, 1):
            return "Native motion bindings are verified only for M1 and M2"
        if stop:
            return None
        if self.closing or owner.observations.closed:
            return "Integration is shutting down"
        if self.busy:
            return "Another individual motor movement is active"
        if not self.profile_supported():
            return "Individual motor movement capabilities have not been confirmed"
        if not owner.controller_menu.enabled:
            return "Enable Pro controls to use individual motor covers"
        if owner.controller_menu.report()["state"] != "available":
            return "Verified administrator and controller menu context is required"
        if not owner.last_update_success:
            return "The controller is unavailable"
        if self.unconfirmed_stops:
            return (
                "The previous stop was not acknowledged; send Stop and verify the gate"
            )
        if self.position(motor) is None:
            return (
                "Comparable individual current, open and closed positions are required"
            )
        if not -5 <= self.position(motor).measured_percent <= 105:
            return "The motor is outside its usable learned range; verify its limits"
        if owner.data is not None and owner.data.obstacle is True:
            return "The controller reports an obstruction"
        try:
            require_gate_adapter(owner.device_info)
            owner.access.stationary_guard()
            owner.lifecycle.require_idle()
        except (NiceBidiError, HomeAssistantError) as error:
            return str(error)
        return None

    def request_stop(self, reason="stop_requested", *, motor=None):
        operation = self.current
        if operation is not None and (motor is None or operation.motor == motor):
            if operation.reason is None:
                operation.reason = reason
            operation.cancelled.set()
            if operation.transmitted and operation.stop_task is None:
                operation.stop_task = asyncio.create_task(
                    self._wire(
                        operation.motor,
                        "stop",
                        lambda: require_gate_adapter(self.owner.device_info),
                    )
                )
            operation.wake.set()

    async def async_interrupt(self, *, close=False):
        if close:
            self.closing = True
        if (operation := self.current) is not None:
            self.request_stop("shutdown" if close else "interrupted")
            await asyncio.shield(operation.done.wait())
        await asyncio.shield(self._stops_done.wait())

    def _context(self, operation):
        owner = self.owner
        if (
            self.closing
            or owner.observations.closed
            or operation.cancelled.is_set()
            or operation.generation != owner.observations.generation
            or operation.scope != owner.client.access_session_scope
            or operation.identity != owner.controller_menu.device_identity()
            or not owner.controller_menu.enabled
        ):
            raise NiceParameterError(
                "Motor movement was stopped or its device/session changed"
            )
        if operation.metadata and (
            operation.metadata != self.metadata()
            or operation.parameters != self.position_parameters()
        ):
            raise NiceParameterError("Motor metadata changed during movement")
        if operation.metadata and not self.profile_supported():
            raise NiceParameterError("Individual motor movement capability was revoked")
        if (
            operation.metadata
            and operation.ratio != owner.configuration.position_ratio()
        ):
            raise NiceParameterError(
                "Motor position conversion changed during movement"
            )
        if operation.limits:
            present = tuple(
                (position.opened, position.closed)
                if (position := self.position(i)) is not None
                else None
                for i in range(min(2, self.motor_count))
            )
            if present != operation.limits:
                raise NiceParameterError("Motor limits changed during movement")
        if owner.calibration_controller.calibration_state == "running":
            raise NiceParameterError("Position calibration is running")
        owner.lifecycle.require_idle()

    async def _read(self, operation, parameters, motors, *, feedback=False):
        owner = self.owner
        for parameter in parameters:
            for motor in motors:
                self._context(operation)
                while True:
                    try:
                        raw = await owner.hass.async_add_executor_job(
                            partial(
                                owner.client.read_dmp_indexed,
                                4,
                                parameter,
                                motor,
                                preemptible=True,
                                **({"feedback": True} if feedback else {}),
                            )
                        )
                        break
                    except NiceReadPreemptedError:
                        # A harmless yielded GET is not an actuator failure.
                        # The independent watchdog still bounds feedback age.
                        self._context(operation)
                        await asyncio.sleep(min(0.05, FEEDBACK_INTERVAL))
                self._context(operation)
                owner.parameters.observe(
                    owner.parameters.address(4, parameter, index=motor),
                    raw,
                    source="motor_cover_get",
                )
        owner.async_update_listeners()

    def _reached(self, operation, position):
        return (
            position >= operation.target
            if operation.direction == "open"
            else position <= operation.target
        )

    async def _prepare(self, operation):
        owner = self.owner
        await owner.position_controller._async_cancel_position_target()
        owner.position_controller._clear_position_simulation()
        for parameter in (*POSITION_PARAMETERS, 0x13):
            if parameter == 0x13 and owner.parameters.info_for(owner.parameters.address(4, 0x19)) is not None:
                continue
            self._context(operation)
            info = await owner.hass.async_add_executor_job(
                partial(owner.client.read_dmp_info, 4, parameter, preemptible=True)
            )
            self._context(operation)
            if info is None:
                if parameter in (0x19, 0x13):
                    owner.parameters.record_info(owner.parameters.address(4, parameter), None)
                    continue
                raise NiceParameterError("Fresh individual motor metadata is required")
            owner.parameters.record_info(owner.parameters.address(4, parameter), info)
        if not self.profile_supported():
            raise NiceParameterError(
                "Fresh motor metadata has an unreviewed motor count or missing movement capability"
            )
        if any(info.function_type == 11 for info in self.metadata()):
            await owner.configuration.async_refresh_ratio(force=True)
        motors = range(min(2, self.motor_count))
        await self._read(operation, self.position_parameters(), motors)
        positions = [self.position(i) for i in motors]
        if not positions or any(position is None for position in positions):
            raise NiceParameterError(
                "Individual motor positions or limits are unavailable/incomparable"
            )
        # Freeze the verified limits/decoder before further preparation. A
        # menu/role refresh can be slow; it must not age our final feedback.
        operation.parameters = self.position_parameters()
        operation.metadata = self.metadata()
        operation.ratio = owner.configuration.position_ratio()
        operation.limits = tuple(
            (position.opened, position.closed) for position in positions
        )
        await owner.controller_menu.async_refresh()
        self._context(operation)
        # Reserve the authenticated route before final stationary samples, so
        # queued optional scans cannot age them before the first movement send.
        operation.channel = await owner.hass.async_add_executor_job(
            partial(
                owner.client.open_motor_session,
                operation.scope,
                before_dispatch=lambda: self._context(operation),
            )
        )
        self._context(operation)

        async def sample_current():
            results = await asyncio.gather(
                *(
                    self._read(operation, (0x11,), (motor,), feedback=True)
                    for motor in motors
                ),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            result = [self.position(i) for i in motors]
            now = time.monotonic()
            if any(
                position is None
                or not 0 <= now - position.captured <= FEEDBACK_MAX_AGE
                for position in result
            ):
                raise NiceParameterError("Fresh stationary motor feedback is required")
            return result

        fresh = await sample_current()
        if any(
            abs(current.measured_percent - previous.measured_percent) > 0.1
            for current, previous in zip(fresh, positions, strict=True)
        ):
            raise NiceParameterError("A motor moved during preparation")
        await asyncio.sleep(FEEDBACK_INTERVAL)
        latest = await sample_current()
        if any(
            abs(current.measured_percent - previous.measured_percent) > 0.1
            for current, previous in zip(latest, fresh, strict=True)
        ):
            raise NiceParameterError(
                "All motors must be stationary before individual movement"
            )
        position = self.position(operation.motor)
        if position is None:
            raise NiceParameterError("Motor position is unavailable")
        operation.direction = "open" if operation.target > position.percent else "close"
        operation.best_position = position.measured_percent
        operation.peer = (
            self.position(1 - operation.motor).measured_percent
            if self.motor_count > 1
            else None
        )
        if operation.target == position.percent:
            operation.reason = "already_at_target"
            return False
        operation.parameters = self.position_parameters()
        operation.metadata = self.metadata()
        operation.ratio = owner.configuration.position_ratio()
        operation.limits = tuple(
            (self.position(i).opened, self.position(i).closed) for i in motors
        )
        operation.last_feedback = position.captured
        operation.last_progress = time.monotonic()
        return True

    def _record_error(self, operation, error):
        operation.error = error
        cause = error.__cause__ or error
        self.last_error = type(cause).__name__
        self.last_error_code = getattr(cause, "code", None)
        self.last_error_layer = getattr(cause, "layer", None)
        # Only our fixed validation messages are exposed, never raw XML/network
        # exceptions that can include credentials or device identifiers.
        self.last_error_detail = str(cause) if isinstance(cause, NiceParameterError) else None

    async def _motor_feedback(self, operation, motor):
        try:
            while not operation.cancelled.is_set():
                await self._read(operation, (0x11,), (motor,), feedback=True)
                position = self.position(motor)
                if position is None:
                    raise NiceParameterError("Invalid motor feedback")
                if motor != operation.motor:
                    if abs(position.measured_percent - operation.peer) > 0.5:
                        raise NiceParameterError("The other motor moved; individual movement interrupted")
                else:
                    operation.last_feedback = position.captured
                    if self._reached(operation, position.measured_percent):
                        self.request_stop("target_reached")
                        return
                    delta = position.measured_percent - operation.best_position
                    progress = delta if operation.direction == "open" else -delta
                    if progress < -0.5:
                        raise NiceParameterError("Motor reversed; movement interrupted")
                    if progress > 0:
                        operation.best_position = position.measured_percent
                        operation.last_progress = time.monotonic()
                    if operation.transmitted and time.monotonic() - operation.last_progress > PROGRESS_TIMEOUT:
                        raise NiceParameterError("Motor stopped progressing; no movement restart attempted")
                try:
                    await asyncio.wait_for(operation.wake.wait(), FEEDBACK_INTERVAL)
                except TimeoutError:
                    pass
        except Exception as error:
            if not operation.cancelled.is_set():
                self._record_error(operation, error)
                self.request_stop("feedback_error")

    async def _feedback(self, operation):
        await asyncio.gather(*(self._motor_feedback(operation, motor)
                               for motor in range(min(2, self.motor_count))))

    async def _refresh_authority(self, operation):
        try:
            while not operation.cancelled.is_set():
                try:
                    await asyncio.wait_for(operation.wake.wait(), AUTH_REFRESH_SECONDS)
                    return
                except TimeoutError:
                    pass
                self._context(operation)
                await self.owner.access.async_refresh()
                self._context(operation)
                self.owner.access.require_admin()
        except Exception as error:
            if not operation.cancelled.is_set():
                self._record_error(operation, error)
                self.request_stop("authority_error")

    async def _wire(self, motor, direction, guard, *, on_dispatch=None, on_sent=None):
        command = NiceCommand(f"motor_m{motor + 1}_{direction}", CommandKind.T4_ACTION)
        operation = partial(
            self.owner.client.send_motor_action, motor, direction, before_dispatch=guard,
            **({"on_dispatch": on_dispatch} if on_dispatch is not None else {}),
            **({"on_sent": on_sent} if on_sent is not None else {}),
        )
        async def execute():
            if self.current is None or self.current.channel is None:
                return await self.owner._async_execute_command(command, operation)
            # Keep the pinned session alive long enough to attempt Stop after
            # an unknown acknowledgement. No reconnect or replay on failure.
            started = time.monotonic()
            movement = self.current
            def publish():
                return direction == "stop" or (self.current is movement and not movement.cancelled.is_set())
            try:
                result = await self.owner.command_executor.execute(command, operation, record_result=False)
            except Exception as error:
                if publish():
                    self.owner._store_failed_command(command, started, error)
                raise
            if publish():
                self.owner._store_accepted_command(command, started, result=result)
            return result
        task = asyncio.create_task(execute())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
                self.request_stop("cancelled")
        if cancelled:
            # Retrieve the outcome before propagating cancellation. The native
            # executor and its command have completed, so no late send survives.
            if not task.cancelled():
                task.exception()
            raise asyncio.CancelledError
        result = task.result()
        if direction == "stop" and str(result.acknowledgement) == "accepted":
            self.last_stop_at[motor] = time.monotonic()
            self.feedback_epoch += 1
        return result

    async def _watchdog(self, operation):
        while not operation.cancelled.is_set():
            try:
                self._context(operation)
                now = time.monotonic()
                if (
                    operation.transmitted
                    and now - operation.started_at > MAX_TRAVEL_SECONDS
                ):
                    raise NiceParameterError("Motor travel deadline expired")
                if (
                    operation.transmitted
                    and now - operation.last_feedback > FEEDBACK_MAX_AGE
                ):
                    raise NiceParameterError("Motor feedback deadline expired")
                if operation.transmitted and self.motor_count > 1:
                    peer = self.position(1 - operation.motor)
                    if peer is None or now - peer.captured > FEEDBACK_MAX_AGE:
                        raise NiceParameterError("Other motor feedback deadline expired")
                if (
                    operation.transmitted
                    and now - operation.last_progress > PROGRESS_TIMEOUT
                ):
                    raise NiceParameterError("Motor progress deadline expired")
            except (NiceBidiError, HomeAssistantError) as error:
                self._record_error(operation, error)
                self.request_stop("watchdog")
                return
            try:
                await asyncio.wait_for(
                    operation.wake.wait(), min(0.1, FEEDBACK_INTERVAL)
                )
            except TimeoutError:
                pass

    async def _run(self, operation):
        owner = self.owner
        feedback = None
        watchdog = None
        try:
            if not await self._prepare(operation):
                return
            self._context(operation)
            operation.started_at = time.monotonic()
            operation.authentication = asyncio.create_task(self._refresh_authority(operation))
            feedback = asyncio.create_task(self._feedback(operation))
            watchdog = asyncio.create_task(self._watchdog(operation))
            while not operation.cancelled.is_set():
                now = time.monotonic()
                if (
                    operation.transmitted
                    and now - operation.started_at > MAX_TRAVEL_SECONDS
                ):
                    raise NiceParameterError("Motor movement reached its time limit")
                expires = time.monotonic() + min(
                    max(0.5, HEARTBEAT_SECONDS * 2), FEEDBACK_MAX_AGE
                )

                def guard(expires=expires):
                    try:
                        self._context(operation)
                        owner.access.require_admin()
                        if not owner.controller_menu.valid(for_display=True):
                            raise NiceParameterError(
                                "Motor controller menu context expired"
                            )
                        if time.monotonic() >= expires:
                            raise NiceParameterError("Motor command expired before dispatch")
                        if time.monotonic() - operation.last_feedback > FEEDBACK_MAX_AGE:
                            raise NiceParameterError("Motor feedback expired before dispatch")
                        if operation.transmitted and time.monotonic() - operation.last_pulse > max(0.5, HEARTBEAT_SECONDS * 2):
                            raise NiceParameterError("Motor heartbeat deadline expired; no restart attempted")
                        best_position = operation.best_position
                        position = self.position(operation.motor)
                        if position is None or best_position is None:
                            raise NiceParameterError(
                                "Motor feedback is unavailable before dispatch"
                            )
                        progress = position.measured_percent - best_position
                        if operation.direction == "close":
                            progress = -progress
                        if progress < -0.5:
                            raise NiceParameterError("Motor reversed before dispatch")
                        if self._reached(operation, position.measured_percent):
                            raise _TargetReached(
                                "The measured motor target is already reached"
                            )
                        if operation.peer is not None:
                            peer = self.position(1 - operation.motor)
                            if peer is None or time.monotonic() - peer.captured > FEEDBACK_MAX_AGE:
                                raise NiceParameterError("Other motor feedback expired before dispatch")
                            if abs(peer.measured_percent - operation.peer) > 0.5:
                                raise NiceParameterError(
                                    "The other motor moved before dispatch"
                                )
                        if owner.data is not None and owner.data.obstacle is True:
                            raise NiceParameterError(
                                "The controller reports an obstruction"
                            )
                    except NiceParameterError:
                        raise
                    except (NiceBidiError, HomeAssistantError) as error:
                        raise NiceParameterError(str(error)) from error

                def dispatched(guard=guard):
                    guard()
                    now = time.monotonic()
                    if not operation.transmitted:
                        self.feedback_epoch += 1
                        operation.started_at = now
                        operation.last_progress = now
                    operation.transmitted = True
                    operation.last_pulse = now

                if len(operation.pulses) >= MAX_PENDING_PULSES:
                    raise NiceParameterError("Too many unacknowledged motor commands; movement interrupted")
                sent = asyncio.Event()
                loop = asyncio.get_running_loop()
                pulse = asyncio.create_task(self._wire(
                    operation.motor, operation.direction, guard, on_dispatch=dispatched,
                    on_sent=lambda loop=loop, sent=sent: loop.call_soon_threadsafe(sent.set)))
                operation.pulses.add(pulse)
                def completed(task):
                    operation.pulses.discard(task)
                    if task.cancelled():
                        return
                    error = task.exception()
                    if error is None:
                        operation.ready.set()
                        owner.async_update_listeners()
                    elif not operation.cancelled.is_set():
                        cause = error.__cause__ or error
                        if isinstance(cause, _TargetReached):
                            self.request_stop("target_reached")
                        else:
                            self._record_error(operation, error)
                            self.request_stop("movement_error")
                pulse.add_done_callback(completed)
                sent_wait = asyncio.create_task(sent.wait())
                try:
                    await asyncio.wait((pulse, sent_wait), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    sent_wait.cancel()
                    await asyncio.gather(sent_wait, return_exceptions=True)
                try:
                    await asyncio.wait_for(
                        operation.wake.wait(),
                        max(
                            0,
                            operation.last_pulse + HEARTBEAT_SECONDS - time.monotonic(),
                        ),
                    )
                except TimeoutError:
                    pass
            if operation.error:
                raise operation.error
        except asyncio.CancelledError:
            self.request_stop("cancelled")
        except Exception as error:
            cause = error.__cause__ or error
            if isinstance(cause, _TargetReached) or (
                operation.reason == "target_reached"
                and isinstance(cause, NiceParameterError)
                and cause.delivery == "not_sent"
            ):
                self.request_stop("target_reached")
            else:
                self._record_error(operation, error)
                self.request_stop("movement_error")
        finally:
            cleanup = asyncio.create_task(self._finish(operation, feedback, watchdog))
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    self.request_stop("cancelled")
            cleanup.result()

    async def _finish(self, operation, feedback, watchdog):
        owner = self.owner
        self.request_stop(operation.reason or "finished")
        stop = operation.stop_task
        if feedback is not None:
            await asyncio.gather(feedback, return_exceptions=True)
        if watchdog is not None:
            await asyncio.gather(watchdog, return_exceptions=True)
        if operation.authentication is not None:
            await asyncio.gather(operation.authentication, return_exceptions=True)
        if operation.pulses:
            await asyncio.gather(*tuple(operation.pulses), return_exceptions=True)
        try:
            if stop is not None:
                try:
                    receipt = await asyncio.shield(stop)
                except asyncio.CancelledError:
                    await asyncio.gather(stop, return_exceptions=True)
                    raise
                self.last_stop = str(receipt.acknowledgement)
                if self.last_stop != "accepted":
                    raise NiceParameterError("Motor stop was not acknowledged")
                self.unconfirmed_stops.discard(operation.motor)
        except BaseException as error:
            operation.error = error
            self.last_error = type(error.__cause__ or error).__name__
            self.last_stop = "unknown"
            self.unconfirmed_stops.add(operation.motor)
        finally:
            await asyncio.shield(self._stops_done.wait())
            self.last_reason = operation.reason
            try:
                if operation.channel is not None:
                    self.last_timing = operation.channel.report()
                    await owner.hass.async_add_executor_job(
                        owner.client.end_motor_session, operation.channel)
            finally:
                self.current = None
                operation.done.set()
                operation.ready.set()
                owner.async_update_listeners()
                if not self.closing and not owner.observations.closed:
                    owner._request_refresh_in_background()

    async def async_move(self, motor, target):
        if (
            isinstance(target, bool)
            or not isinstance(target, (int, float))
            or not math.isfinite(target)
            or not 0 <= target <= 100
        ):
            raise HomeAssistantError("Motor position must be between 0 and 100")
        async with self._request_lock:
            await self.async_interrupt()
            if reason := self.block_reason(motor):
                raise HomeAssistantError(reason)
            operation = _Movement(
                motor,
                float(target),
                self.owner.client.access_session_scope,
                self.owner.observations.generation,
                self.owner.controller_menu.device_identity(),
            )
            self.current = operation
            self.last_error = None
            self.last_error_detail = None
            self.last_error_code = None
            self.last_error_layer = None
            self.owner.tasks.create(
                self._run(operation), f"nice-motor-m{motor + 1}-movement"
            )
            try:
                await operation.ready.wait()
            except asyncio.CancelledError:
                self.request_stop("caller_cancelled")
                await asyncio.shield(operation.done.wait())
                raise
            if operation.error:
                raise HomeAssistantError(str(operation.error)) from operation.error

    async def async_stop(self, motor):
        build_motor_action_frame(motor, "stop")
        operation = self.current
        self.request_stop("explicit_stop", motor=motor)
        self._pending_stops += 1
        self._stops_done.clear()
        try:
            receipt = await self._wire(
                motor, "stop", lambda: require_gate_adapter(self.owner.device_info)
            )
            self.last_stop = str(receipt.acknowledgement)
            if self.last_stop != "accepted":
                raise NiceParameterError("Motor stop was not acknowledged")
            self.unconfirmed_stops.discard(motor)
        except BaseException:
            self.last_stop = "unknown"
            self.unconfirmed_stops.add(motor)
            raise
        finally:
            self._pending_stops -= 1
            if not self._pending_stops:
                self._stops_done.set()
            if operation is not None and operation.motor == motor:
                await asyncio.shield(operation.done.wait())
        self.owner._request_refresh_in_background()

    def observe_event(self, event):
        if not self.active:
            return
        if event.t4_change_state in {
            "force_limiter_intervent",
            "fototest_failed",
            "memory_err",
            "hw_err",
            "double_cmd_err",
            "lockedmotor_err",
            "stopped_for_command_arrival",
        }:
            self.request_stop("controller_intervention")
        elif event.t4_change_state and event.t4_change_state.startswith("stopped_"):
            self.request_stop("controller_terminal_state")
        elif event.obstruction is True:
            self.request_stop("obstruction_reported")
        elif event.t4_command not in {None, "undefined"}:
            # An ordinary reported command is not assumed to be our manual
            # C1 heartbeat. Yield control instead of fighting another movement.
            self.request_stop("reported_gate_command")
        elif event.t4_details:
            code = dict(event.t4_details).get("manual_command_code")
            if code is not None and code != self.current.motor * 16 + (
                1 if self.current.direction == "open" else 2
            ):
                self.request_stop("external_manual_command")

    def report(self):
        operation = self.current
        return {
            "motor_count": self.motor_count,
            "motion_bindings": ["M1", "M2"],
            "active_motor": operation.motor + 1 if operation else None,
            "target": operation.target if operation else None,
            "direction": operation.direction if operation else None,
            "busy": self.busy,
            "last_reason": self.last_reason,
            "last_error": self.last_error,
            "last_error_detail": self.last_error_detail,
            "last_error_code": self.last_error_code,
            "last_error_layer": self.last_error_layer,
            "timing": operation.channel.report() if operation and operation.channel else self.last_timing,
            "maximum_pending_pulses": MAX_PENDING_PULSES,
            "last_stop": self.last_stop,
            "unconfirmed_stops": [
                f"M{motor + 1}" for motor in sorted(self.unconfirmed_stops)
            ],
            "heartbeat_seconds": HEARTBEAT_SECONDS,
            "feedback_max_age_seconds": FEEDBACK_MAX_AGE,
            "travel_limit_seconds": MAX_TRAVEL_SECONDS,
            "hardware_validation": "unverified; supervised maintenance control only",
            "stop_delivery": "best_effort; network or controller failures can prevent stop",
        }
