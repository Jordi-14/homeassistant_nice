# Position, State, and Calibration

This document explains how the integration reports gate state, position, and
calibration data.

## Position Model

The cover exposes Home Assistant's native position support. Nice controllers do
not all expose position through the same path, so the integration separates two
concepts:

- `real_position`: a position percentage backed by a controller position
  source.
- `display_position`: the value shown by the cover and the `Gate position`
  sensor.
- `display_position_estimated`: `true` when `display_position` is simulated or
  held from the last known value.
- `position_simulation_action`: `open` or `close` while the integration is
  animating the displayed position after a command.

Use `real_position` for automations that need a confirmed physical percentage.
Use `display_position` only when a dashboard-friendly value is acceptable.

A controller must report at least one real numeric position before the
integration exposes any Home Assistant position. A state-only gate never gets
synthetic endpoint percentages or time-derived position. Once real position
reporting has been observed, the integration may bridge sparse updates with a
clearly marked cached or simulated display value.

### Conservative animation between readings

After a command, the percentage waits for the controller to report movement.
It can then move beyond the latest reported position at 90% of the estimated
speed for that part of the journey. Opening and closing are learned separately
in six position bands: 0-10%, 10-20%, 20-50%, 50-80%, 80-90%, and 90-100%.
Speeds blend continuously between band centers, so a slow startup does not
limit cruising speed and crossing a band does not cause an abrupt jump.

The learner uses reported positions and their elapsed time, never displayed
estimates. Duplicate positions, backward readings, very short reply bursts,
implausible speeds and gaps spanning more than two bands are not used to train
band speeds. Each movement contributes at most one sample per band, with at
least two useful intervals and sufficient distance covered. The median of up
to seven recent movements is used. Established bands reject large outliers;
an unlearned band can use a provisional estimate from the current movement.
Until enough data exists, it falls back to the full-travel calibrated speed,
then the observed directional speed, then the existing 1%/second fallback.

Profiles are saved across restarts separately from calibrated stop thresholds.
Changing a reported motor-speed setting invalidates only that direction's
learned speeds. The `movement_speed_profile` cover attribute and diagnostics
show measured speeds before the 90% margin and the sample count of each band.

Calibration feeds the same learner from its existing movement and target tests,
even while display animation is disabled. It adds no extra gate movements.
Completed calibration also saves a profile snapshot for recovery. A scalar
calibration that changes the position scale discards profiles learned with the
old scale; subsequent normal movements rebuild them. Existing installations
can simply learn from normal use without repeating calibration.

The display advances steadily, refreshing every quarter second. A reading
farther along the movement advances the display immediately. Duplicate readings
or readings behind the estimate do not move it backwards while the same
movement continues. The underlying reported position remains unchanged and
continues to drive position-target calculations. A confirmed stop or direction
change can reconcile the display with the reported position.

A status poll that started before a newer live update cannot replace its state
or position. Fresh readings can still report a genuine stop or reversal.
Position-target calculations prefer the real reported percentage over the
estimated display value. Calibration measurements and motor settings
are not changed by the animation margin.

These measures reduce prediction overshoot. They cannot guarantee the gate's
physical position between messages if it stops unexpectedly or reports an
incorrect value. The animation remains marked as estimated.

Home Assistant covers do not have a separate visual state for "stopped
mid-travel". A stopped half-open gate normally appears as open with a
percentage, for example `Open - 42%`, while both open and close actions remain
available.

## Position Sources

The integration currently knows four practical position-source classes.

### Encoder Raw

This is the NewRobus/BiDi-WiFi style path. The controller exposes DMP encoder
registers:

```text
percent = (04/11 - 04/19) / (04/18 - 04/19) * 100
```

Where:

- `04/11` is the current encoder position.
- `04/18` is the open endpoint.
- `04/19` is the closed endpoint.

This is the best source. It supports real intermediate position, raw endpoint
bounds, calibrated stop correction, and reliable final-position checks.

### Position interpretation and endpoint confirmation

When controller INFO is available, the main cover decodes each scalar coordinate
with its own format, byte order, units and scale. Current, opening and closing
coordinates must be comparable. Incomplete or incompatible metadata does not
produce a percentage by mixing raw numbers. Original raw readings remain in
diagnostics. Target thresholds use endpoints converted into the current-position
register's units, so display and percentage positioning use the same conversion.

A current position outside the reported travel endpoints is unavailable rather
than clamped to 0% or 100%. This also clears the old animated/held percentage;
a subsequent valid reading restores reporting. If this happens during a
percentage movement or calibration, the integration requests Stop and ends that
operation rather than continuing with an unreliable position. Calibration requires
a controller open/closed state to confirm full travel. A calculated percentage alone cannot
confirm an endpoint or hide a disagreement between the readings and limits.

After Stop, fresh measured position is retained even while a short-lived stale
movement state is masked. An estimated stopping target does not override that
measurement. A reading captured before Stop is not fresh stopping evidence.

Valid and invalid position observations follow the same ordering rules. A delayed
poll cannot restore an older percentage after a newer bad live reading, or clear
a newer good reading with an older warning. Cached live values are not re-scaled
when a later poll supplies different endpoint values.

This calibration measures percentage stopping accuracy. It does not replace the
controller's own travel-limit learning, freeze controller limits, or start a
manufacturer relearning procedure. Safety interruptions still end calibration;
there is no automatic retry after a photocell reversal.

### Explicit percentage sources

An explicitly identified percentage source remains usable as a percentage.
A raw T4 `04/40` quantity is not identified as a percentage by its recipient
address or because its value happens to be at most 100. Both accepted recipient
addresses retain the original unsigned quantity for interpretation against
controller INFO, known encoder endpoints or an explicit scalar calibration.
Without a usable reference, the percentage remains unknown and the unverified
quantity remains available in diagnostics and to an explicitly started HA
scalar calibration. This prevents a raw count of 100 being reported as 100%
when the gate's encoder range is 0–5000.

### Live Scalar

Some older controllers, such as the RBA4R10 case from issue #14, expose live T4
`04/40` values as a raw scalar instead of a direct percent. When the controller
also supplies usable encoder endpoints, live values use those endpoints so they
agree with polled encoder positions. This works with encoder calibration or
without a calibration profile; a new calibration is not required for this
conversion.

For controllers without usable encoder endpoints, standardized calibration can
learn the observed closed/open scalar bounds during full travel. An explicit
`live_scalar` calibration profile takes priority over encoder endpoints. The
legacy `0..7000` conversion remains a fallback until usable bounds are known.
The previously observed `FF.01` raw-range fallback remains for compatibility
when no better reference exists. Unverified recipient formats do not inherit
that fallback or acquire a guessed percent. Public protocol events and the
cover use the same validated live interpretation.

The raw live frame has an unsigned two-byte position. With known controller
metadata it is used only when that representation matches the current-position
register, and it must satisfy that register's limits as well as the travel
endpoints. Signed, wider or incomplete current-position metadata does not justify
a guessed conversion: that live percentage is ignored and the polled position
remains usable. Diagnostics explain the ignored source. A valid explicit
`live_scalar` calibration remains an independent reference for those frames.
Position metadata is loaded for the main cover even when Pro controls are off.

These older controllers may emit their numeric position only while moving.
After an integration reload, the cover position can therefore remain unknown
until the first new movement even when the state-only binary sensor already
reports closed. This is an accepted limitation: the integration does not turn a
state-only `closed` report into a fabricated numeric `0%`. The next valid live
position frame restores percentage reporting.

### State and Time Only

Some devices only report state: open, opening, closing, closed, and sometimes
stopped. Issue #11 ARIA200S/CLBOX currently belongs in this class unless future
probe data shows a real intermediate position source.

These devices can measure full-travel duration and direction speed for
calibration diagnostics. They cannot learn real overshoot correction at 20%,
40%, 60%, or 80%, and the timing profile does not enable Home Assistant
position display or set-position support.

## State Sources

The original DMP state register is:

- `04/01 = 01 ff 00 00` -> stopped
- `04/01 = 02 ff 00 00` -> opening
- `04/01 = 03 ff 00 00` -> closing
- `04/01 = 04 ff 00 00` -> open
- `04/01 = 05 ff 00 00` -> closed

For devices that reject the normal DMP status path, the integration can use:

- NHK `DoorStatus` from live `STATUS` / `CHANGE` frames.
- T4 `04/40` frames for live position and sometimes a coarse state byte.
- T4 `04/02` frames for movement or endpoint state.

A transient `DoorStatus=unknown` is treated as sparse status, not as a
connection failure. If a `04/40` frame says `stopped` while NHK `DoorStatus`
still says the gate is moving and the position is clearly intermediate, the
integration keeps the moving state and only uses the position from that frame.

## Calibration Purpose

Calibration is optional. If you only need open, stop, and close, do not
calibrate.

Calibration helps the set-position service and dashboard slider land closer to
intermediate targets. The integration cannot tell the motor "go to 60%"; it can
only send `open` or `close`, then send `stop` at the best known moment. The gate
keeps moving for a short time after `stop`, so the final position depends on
direction, speed, controller latency, inertia, and the position source.

The calibration button is a hidden-by-default diagnostic button. Unhide it only
when the gate is visible, the path is clear, and you are ready for the gate to
move repeatedly for several minutes.

## Standardized Calibration Sequence

Calibration now uses one shared decision flow:

1. Read the initial status and choose the best visible source.
2. If encoder bounds are available, use `encoder` mode.
3. If encoder bounds are missing, start in non-encoder mode and move fully
   closed.
4. Measure a full open and a full close while watching for live position frames.
5. If live `04/40` percent frames appear, promote to `live_percent`.
6. If live `04/40` raw scalar frames appear, promote to `live_scalar` and learn
   closed/open scalar bounds from the full-travel observations.
7. If no real intermediate source appears after the full-travel samples, stay in
   `time` mode.
8. For measured sources, calibrate opening targets from closed: 20%, 40%, 60%,
   and 80%.
9. Move fully open, then calibrate closing targets from open: 80%, 60%, 40%,
   and 20%.
10. Finish by closing the gate.

The physical target sequence is the same for every source that can measure
intermediate position: encoder raw, live percent, and live scalar. Time-only
devices use the same full-travel measurement runner, but they do not run
per-target correction attempts because there is no real final position to
measure after each stop.

If no measured source is found, the time profile measures up to three full open
and close runs and stores the median duration for each direction. This preserves
the robust time-based behavior while avoiding fake target corrections.

## Target Correction

For each measured target, calibration starts from a known endpoint, moves toward
the target, sends `stop` near the current learned threshold, waits for the gate
to settle, then records:

- requested target percentage;
- percentage where the stop command was sent;
- final settled percentage;
- error from target;
- corrected stop percentage for the next attempt;
- command latency;
- movement duration;
- raw value when the source provides one.

Each target can try up to five attempts. The stored correction prefers two
consecutive stable attempts within 2%. If no stable pair exists, it chooses the
best non-outlier attempt. Attempts that are still moving after the settle
timeout are marked invalid and are not used for learning.

Later set-position calls interpolate between stored correction points. For
example, if the user requests 60% and calibration learned that stopping at 52%
settles closest to 60%, the integration sends `stop` around the learned 52%
threshold.

## Profile Modes

The calibration profile stores a `mode`:

- `encoder`: DMP encoder registers were used.
- `live_percent`: live T4 position was already a percentage.
- `live_scalar`: live T4 raw values were normalized with learned bounds.
- `time`: only full-travel timing was available.

The report exposes the same value as `profile_mode`.

## Practical Examples

### Normal Open, Stop, and Close

Calibration is not involved when you press open, stop, or close. The integration
sends the matching command and then updates state from the best available status
source.

Examples:

- Encoder device: state and position come from DMP registers.
- CU_WIFI/live-position device: state may come from NHK `DoorStatus`, while
  position may come from live T4 frames.
- Endpoint-only device: state can still be open, opening, closing, closed, or
  stopped, but there is no confirmed intermediate percentage.

### Set Position Without Calibration

If the controller reports real intermediate position but has no calibration
profile yet, the integration can still try set-position by watching the live
position and sending `stop` when the target is crossed.

Example:

1. The gate is closed.
2. The user requests 50%.
3. The integration sends `open`.
4. A live position update eventually reports 50%.
5. The integration sends `stop`.

This can overshoot because the gate keeps moving while the position update is
received, processed, and the stop command travels back to the controller.

If the device has no controller-reported current position, intermediate
set-position cannot start safely. Endpoint requests still work: 0% sends close,
and 100% sends open.

### Set Position With Encoder, Live Percent, or Live Scalar Calibration

Measured-source calibration learns where to send `stop` so the gate settles near
the requested target.

Example from closed:

1. Calibration learned that asking for 60% settles closest to 60% when the stop
   command is sent around 52%.
2. The user requests 60%.
3. The integration sends `open`.
4. It sends `stop` around the learned 52% threshold.
5. The gate physically coasts and settles near 60%.

The opening and closing tables are separate. A good opening stop threshold may
not be correct while closing because the gate can move at a different speed and
coast differently in each direction.

### Live Scalar Calibration

Live-scalar devices report raw values instead of direct percentages. Calibration
learns the raw bounds during full travel.

Example:

1. Full close/open observations show closed around raw `1200` and open around
   raw `5200`.
2. A later raw live frame reports `3200`.
3. The integration normalizes that as roughly 50%.
4. Target calibration uses the normalized percentage table just like the encoder
   and live-percent modes.

This avoids relying on a fixed raw range when a controller's real travel span is
different.

### Time-Only Calibration

Time-only calibration is for devices that do not report real intermediate
position. It measures and records full-travel duration.

Example:

1. Full opening takes 20 seconds.
2. Full closing takes 24 seconds.
3. The calibration report records those direction-specific timings.

The integration deliberately does not convert those timings into a displayed
percentage or set-position feature. Without controller feedback, a timed value
could drift whenever the gate slows down, starts from an unexpected point, is
interrupted, or moves differently under load.

### Stopping Halfway

On measured-source devices, stopping halfway should preserve the latest real
position when the controller reports one. If the last real frame was sparse or
delayed, the displayed position may temporarily hold the last known value or use
simulation until a better update arrives.

On state-only/time-only devices, a stopped halfway gate has no Home Assistant
position. The state remains available, but no percentage is invented.

### Sparse or Strange Live Frames

Some CU_WIFI devices report coarse position only every few seconds. Some also
send a `04/40` frame whose state byte says `stopped` while NHK `DoorStatus`
still says the gate is opening or closing. If the position is clearly
intermediate, the integration keeps the moving state and uses only the position
from that frame.

Implausible live jumps are not trusted for target timing. If the integration
expects the gate to be moving steadily toward 60% and a stale frame suddenly
claims an impossible jump, calibrated timing remains the safer source.

### When To Recalibrate

Recalibrate after changes that can affect travel time or position scaling:

- motor firmware update;
- controller replacement;
- gate speed or force changes;
- mechanical service that changes travel distance or friction;
- switching from a hardcoded live-scalar range to learned live-scalar bounds;
- repeated set-position overshoot after an integration update.

You do not need to recalibrate just because Home Assistant restarted.

## Reporting and Logs

During calibration the integration polls every 0.5 seconds and waits 0.5 seconds
after a stop or fully reached endpoint before sending the next movement command.

Calibration writes Home Assistant log lines with the prefix `Nice calibration:`.
It also exposes a hidden-by-default diagnostic sensor named `Position
calibration report` with recorder-safe summary attributes. When calibration
finishes or fails, the full detailed report is written to Home Assistant logs in
chunks with the prefix `Nice calibration report`.

The report includes:

- source mode and bounds;
- full-travel speed per direction;
- target points and selected attempts;
- max and average error;
- invalid or failed points;
- command latency;
- all calibration events.

Fast motion polls read only the status needed to track the gate. Cached
maintenance, temperature, voltage, and other broad BusT4 diagnostics remain
visible during those polls and are refreshed again by the normal broad scan;
they are not re-read every half second.

Nice protocol code `5` means that the controller rejected a command as invalid.
If this happens for a calibration Stop, the integration reads fresh physical
state. It accepts the rejection as a redundant Stop only when the controller
already reports a stationary state. If it still reports movement, the
integration retries Stop once after that successful status round trip. A second
rejection fails calibration and records the state and both rejections.

## Safety Notes

Only run calibration when the gate is visible and the path is clear. The
integration deliberately avoids inventing position on devices that do not report
it. A time-only profile records travel measurements but does not expose a
position or enable set-position.

Disable Home Assistant automations that can move the gate during calibration.
Also check controller-side `Auto close`, `Photo close`, and `Always close`
settings, including their pause/time/mode entities. Those settings live in the
gate controller and can move it even when every Home Assistant automation is
disabled. Calibration does not change them automatically.

Some BusT4 diagnostic and configuration entities depend on DMP registers that a
CU_WIFI controller may not expose. Those entities stay hidden or disabled by
default when they are advanced/raw, and otherwise become unavailable when the
controller does not return the required value. The integration does not invent
missing configuration values.

## Dashboard Slider

The integration exposes Home Assistant's native cover position feature. To show
a horizontal slider in a dashboard, use a Tile card with the cover position
feature:

```yaml
type: tile
entity: cover.your_gate_entity
features:
  - type: cover-position
  - type: cover-open-close
```

The exact layout of Home Assistant's built-in cover detail dialog is controlled
by the Home Assistant frontend, not by this integration.


### Single-motor indexed controllers and partial profiles

A complete, compatible one-element current/open/closed vector is read with its
native index-0 requests and projected into the existing main cover. Its original
INFO remains indexed in diagnostics. It does not create another motor cover.
Multi-element vectors are not averaged into a whole-gate position, and partial
or changing metadata cannot produce a single-motor projection.

Each partial-open target is converted using its own INFO before comparison with
opening/closing coordinates. Legacy raw partial editors keep their integer API;
their physical upper limit is converted into that field's raw units too. A known
incompatible conversion blocks the edit rather than borrowing a numeric limit
from another unit. The ordinary partial-open command still uses the controller's
stored profile and does not rewrite it.

Existing scalar calibration profiles remain stored. A controller previously
interpreted as percent solely from the recipient address may need compatible
metadata or a new explicit HA scalar calibration before intermediate position
reporting is available again. This is HA stopping calibration, not manufacturer
travel-limit learning.

## Controller opening-limit warnings

A sudden decrease of more than 15% in a verified scalar opening limit raises the
existing controller-limits repair. This is a diagnostic warning; it does not
change controller settings or repair a lost physical travel reference.

The comparison waits for INFO that establishes how the opening-limit reading is
decoded. A startup value read before INFO arrives is not saved or compared, even
if INFO becomes available later during that same update. Saved references include
the byte order, width, signedness, units and conversion factor. A compatible
reference survives a restart. If its interpretation changes, the first fresh,
verified reading becomes the new reference without a false drop warning.

Old saved references without this decoding information are discarded once on
upgrade. Multi-motor arrays do not become one shared scalar reference. This
monitoring is separate from Home Assistant's position calibration and never
starts a calibration or moves the gate.
