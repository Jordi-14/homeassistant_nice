# Individual motor covers: 0.9.4b1

This release includes optional individual motor covers and capability-based parameter
entity discovery. It includes all parameter interpretation and permission-refresh
improvements from b3. Individual movement uses the app's manual commands with a
Home Assistant target watcher; hardware validation remains pending.

## What appears in HA

The existing whole-gate cover keeps its identity and controller adapter. A
single-motor gate gets no duplicate individual-motor cover, including a
controller that reports a one-element indexed vector. With Pro controls enabled,
a supported two-motor controller can additionally create **Motor M1** and
**Motor M2**. These advanced maintenance covers are disabled and hidden by default.

Discovery waits for the controller's actual current/open/closed INFO: the counts
must agree, the indexed layout must be supported, the values must be numeric in
comparable units, and the menu must allow a position mover to be edited. This
matches the app's canSet-enabled configuration controls. It is not a product-name
whitelist. Unsupported indexed GETs prevent control discovery. The first live
value can load after an entity is enabled; absent capability metadata does not
create a placeholder.

Each motor's percentage comes from its own current, stored open and stored closed
positions. When `04/19` (closing target) is absent, a compatible indexed `04/13`
(closing limit, named `CTRL_POSITION_MINIMUM_CLOSING` by MyNice Pro) supplies the
closed reference. Its actual reported value is used, never an assumed zero or
an INFO range minimum. A readable `04/19` retains precedence. This fallback does
not write either limit. The app confirms the parameter's meaning and per-motor
interpretation; the resulting HA cover still needs hardware validation.

Indexed position bytes are never combined into a whole-gate travel limit. Once
multi-motor INFO is known, any previously saved scalar baseline and its false
repair warning are discarded.

All three references must be complete, comparable indexed numeric readings with
consistent counts and units. Reversed encoder ranges work. Missing values,
contradictory units and zero-width ranges do not acquire a guessed percentage.
There is no movement animation, fixed 7000 range or averaging into the main cover.
A current position more than a minute old becomes unknown.

Only M1 and M2 have verified native movement bindings. The app maps index zero
to M1 and every nonzero index to M2, so that path is not a general N-motor motion
API. The integration does not expose an M3 cover or invent a wire code from the
M1/M2 pattern. A count above two does not get these movement covers until a
matching command contract is established.

Readings and indexed configuration values are separate: they follow the actual
reported element count, currently bounded to 16, where each format and operation
is supported. A sensor or setting for M3 does not imply a verified Move M3 command.
Stop remains available on existing M1/M2 covers if feedback, permission freshness
or connection health fails; acceptance and physical delivery are separate questions.

## Capability-based parameter discovery

Optional parameter sensors now wait for readable device INFO instead of creating
a sensor for every register in the app catalog. An indexed parameter creates its
confirmed individual elements, not a permanently unusable scalar aggregate.
Explicitly unsupported GETs are excluded. Scalar configuration aliases likewise
wait for usable metadata and writable access, then create the appropriate number
or select control instead of an unsupported type.

Discovery is dynamic: valid capabilities can add an entity later, and repeated
observations do not duplicate it. Temporary unavailable values do not delete
already discovered entities. The existing core compatibility catalog and user
registry identities are retained; this change does not purge configured entities
or rewrite dashboards. Firmware/model capability changes can make an existing
entity unavailable rather than silently deleting its history or custom name.

## How a movement works

Opening requests that motor's stored 100% endpoint; closing requests its 0%
endpoint. A percentage request uses the same measured coordinate system. Moving
with a cover does not change any stored target, force, speed or partial profile.

Before starting, the integration refreshes motor INFO, current positions and
limits, checks that both leaves are stationary, and obtains fresh administrator
and menu evidence. It takes ownership of one individual movement at a time.

From 0.9.4b1, the menu refresh and route reservation happen before the final two
stationary current-position samples. Both motors are read independently on that
reserved route. This prevents a slow menu refresh from expiring the feedback
before the first command. Movement during preparation, stale feedback, changed
limits/metadata and changed device/session still reject the request before a
movement pulse. Command expiry and feedback expiry have distinct diagnostic
messages. The feedback, progress and maximum travel deadlines are unchanged.

The native Pro commands are manual hold-to-run commands. MyNice Pro's mover
sends on touch-down and repeats every 400 ms during a long press, using an
asynchronous DEP send. The configuration mover reads current position after
release and Stop. HA's percentage target needs feedback while moving, so its
movement watcher also reads each motor independently during the move.

From b7, a movement reserves its already authenticated route. Signing and frame
transmission are serialized, but replies are matched by NHK request ID outside
the send lock. A slow GET or earlier acknowledgement no longer blocks the next
400 ms repeat or Stop. Up to four repeats may await acknowledgement; exhausting
that bound stops the operation instead of building a command backlog. The app's
default DEP timeout is used separately from the configured DMP GET timeout.

Ordinary status/diagnostic/menu scans and configuration writes are deferred during
this reservation. Both motor feedback readers, periodic role verification and
the unsolicited-event reader remain active. A slow peer cannot delay processing
a selected motor's target or reversal. This is a new HA-owned movement watcher,
not an assertion that the controller provides an individual automatic
run-to-position command. There is no browser press/release dependency.

The watcher requests the motor's native Stop when it reaches or crosses the
requested position, receives a controller terminal stop/intervention or
obstruction, reverses direction, loses fresh feedback, stops progressing,
observes peer movement, changes session/metadata/limits, loses authority, reaches
the travel deadline or is interrupted. There is no automatic restart after one
of these conditions and no retry of a rejected or failed command. Repeats while
an earlier acknowledgement is still pending are intentional hold-to-run traffic,
not a retry of the same request. A rejection or expired reply stops the sequence.
Stop takes the next available frame-send slot, without waiting for older replies.
The session is drained before another movement can start; route fallback and
reauthentication are not attempted underneath a movement.

The default limits are 2 seconds for feedback age, 3 seconds without progress and
60 seconds for an individual operation. Administrator role is rechecked during
longer moves. Every pulse has its own dispatch deadline and scoped guard. Stop
has priority over movement and background reads. Network or controller failure
can delay or prevent delivery; these are software watchdogs, not an independent
physical emergency stop. Sparse feedback can make an intermediate stop overshoot.

There is no hardcoded requirement that M2 be fully open before opening M1, or
that M1 be fully closed before closing M2. A motor can move while its peer stays
at any unchanged position. Only one individual movement is owned at a time;
unexpected movement of the peer still interrupts that job.

Normal opening/closing offsets do not establish a universal requirement for
another leaf to finish its entire travel. Installation-specific leaf clearance
must follow that mechanism's actual requirements. The integration does not infer
physical clearance from the controller model or from zero offsets. The main
cover remains the normal interface for coordinated whole-gate movement.

A whole-gate command, position request, calibration, reconnect or unload first
interrupts the individual job and waits for its owned Stop IO to finish. Pending
explicit Stops also hold ownership so they cannot arrive after a later movement.
Configuration mutations are blocked during individual movement. An unacknowledged
Stop blocks another individual move until an explicit Stop is accepted and fresh
stationary feedback can be established.

## Partial open 1, 2 and 3

The app and Nice's Oview documentation describe a separate target for each motor
in each partial-open profile. The integration already has indexed editors for
`Intermediate position 1/2/3` (`04/21` through `04/23`) and the model-dependent
`Pedestrian opening position 1/2/3` (`04/1B` through `04/1D`). Actual menu access
and INFO determine which family appears and is writable on a particular device.

There is no verified universal “route Partial open to M1/M2/both” switch. Where
the controller exposes those indexed targets, the profile's two target values
are the mechanism to investigate. From a fully closed starting point, the desired
leaf's target can be an opening position and the other's its confirmed closed
coordinate, if the controller allows that combination. Both targets can also
request opening. Never assume that the closed coordinate is the number zero.
Readback proves the stored values; the exact resulting leaf sequence still needs
confirmation on Thomas's firmware and mechanism.

These are controller-wide profiles: changing one also affects remotes, the Nice
app and other sources using that same Partial open command. The new motor covers
do not rewrite or borrow a partial profile for each movement. The command-mode
setting controls the action sequence; it is not a verified motor-routing selector.

## Install and first comparison

1. Select **v0.9.4b1** in HACS, install and restart HA.
2. Keep the existing entry and controller settings. On a two-motor controller,
   use an administrator account and enable Pro controls. Allow the initial
   metadata reads to complete.
3. Find **Motor M1** and **Motor M2** under the device's disabled/hidden entities
   and enable the desired covers. A single-motor controller has no duplicate
   individual covers. Incomplete/incompatible metadata does not create guessed
   movement controls.
4. First compare each displayed position with the app's existing values. With
   the mechanism visible, try a short movement of one motor and press Stop before
   attempting a full travel. Check that the selected leaf is the one that moves
   and that its peer stays still. The existing main cover remains available.
5. If discovery, position or Stop behavior differs from expectations, preserve
   the time and attach sanitized integration diagnostics. No force adjustment,
   relearning or deliberate obstruction is needed as a release test.

## Evidence and remaining validation

The six manual command frames match the supplied Pro 2.18 native encoder and
command map: `01/C1` with M1 stop/open/close codes `00/01/02`, and M2 codes
`10/11/12`. They are separate from ordinary `01/82` T4 actions. Vendor binaries
are not shipped with the integration.

The app shows a held control, 400 ms repetition and explicit Stop on release.
The manufacturer describes per-motor positions and partial targets in the
[MC824H Oview function sheet, pages 3 and following](https://www.niceforyou.com/sites/default/files/upload/manuals/stf_mc824h_en_r001.pdf).
That sheet describes older TF02 firmware and is not hardware validation of a
modern MC824H firmware revision.

The command encoding is verified. Full-travel automatic use of those manual
commands, actual stop latency, physical safety-input/force-limiter behavior,
telemetry cadence and installation-specific leaf clearance have **not** been
validated on hardware. These optional covers are supervised maintenance controls, not a claim of
equivalence to normal unattended gate operation. Software validation used native
encoder references and scripted controllers without moving a real gate or
changing physical controller settings.

## Closing-reference compatibility evidence

MyNice Pro 2.18's `T4Command` catalog distinguishes `CTRL_POSITION_CLOSING`
(`04/19`, “Closing position”) from `CTRL_POSITION_MINIMUM_CLOSING` (`04/13`,
“Maximum closing position”). `BaseConfigurationFragment.prependMotorLabel`
includes both in its motor-specific parameter list. `MoverViewBuilder` builds
indexed controls from `InfoGetValue.getVectorValues()` and applies the reported
range and scale. The app does not require `04/19` to display an indexed `04/13`
control.

Using the closing limit as the HA cover's fallback endpoint is integration
behavior, not a claim that the app uses this exact fallback algorithm. It remains
a distinct limit: no automatic copying to `04/19`, parameter write, controller
relearning, or force adjustment is performed.

## Timing validation in b7

Tests run the movement runtime through the real NHK signing, request envelope,
router, response dispatcher and socket I/O lock against a synthetic controller.
They inject 650 ms and 1,050 ms GET/acknowledgement delays for both M1 and M2, and
check that the nominal 400 ms repeats remain independent of those waits. Other
cases cover wrong IDs and motor indices, missing/out-of-order acknowledgements,
Stop while replies are pending, rejection, role revocation, session change,
cancellation and shutdown. A controlled reader-retirement race and event burst
also verify that reply correlation survives overlapping waits.

These tests do not establish the MC824H's exact keepalive tolerance or prove
continuous physical movement on a particular installation. Real network writes
can still stall; a missed heartbeat deadline stops the operation rather than
sending a delayed restart. Feedback remains limited to two seconds, progress to
three seconds, and travel to 60 seconds. Network failures can prevent Stop.

Integration diagnostics include `motor_control.timing` for the current or most
recent movement: pulse/reply counts, peak pending exchanges, maximum dispatch
queue wait, reply latency and pulse gap. `last_error_detail` contains fixed
validation messages, with error layer/code separately; raw replies and private
identifiers are not included. Please capture these diagnostics promptly if a
short supervised movement stalls or stops unexpectedly.
