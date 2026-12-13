# Controller parameter parity: 0.9.1b5

This beta refactors controller configuration around one native-derived
INFO/value interpreter. It includes the indexed-motor support from b1 and adds
the three areas identified in the app comparison: broader scalar settings,
proper value interpretation and live per-motor current positions.

## Changes from b4

This beta corrects six areas checked against the original apps:

- Hardware sensors and diagnostic cards share the same interpretation and honor
  the controller's availability descriptors. The unsupported universal -9°C
  correction is removed, so a temperature may read 9°C higher after updating.
  Negative temperature values use the app's sign-magnitude format.
- An existing motor target outside its advertised step no longer disables the
  editor or blocks an edit to another motor. Existing peer values are preserved
  exactly; a new proposed value must still meet the controller's range and step.
- Compatible one-element current/open/closed arrays feed the existing main
  cover through native index-0 reads. This creates no duplicate cover. Required
  coordinate-ratio telemetry is acquired without enabling Pro controls, with a
  bounded initial attempt and ordinary refreshes if it is unavailable.
- Each partial-open target uses its own units, scale and converted limit. Raw
  live position is no longer assumed to be a percentage from its destination
  address. A controller without usable metadata, encoder endpoints or an
  existing explicit scalar calibration may therefore show an unknown percentage
  until an HA scalar calibration is completed. This is HA stopping calibration,
  not manufacturer travel-limit learning. See [Position calibration](position_calibration.md).
- Recognized account roles accept the app's capitalization variants. Deliberate
  role edits preserve the returned client and notification metadata rather than
  replacing it with placeholders. This adds no notification preference editor.
- Clock drift uses an explicitly zoned source and its actual capture time.
  Ambiguous controller times remain unknown rather than assuming HA's timezone.

Updating does not automatically change controller settings, saved motor targets,
partial-open profiles or the controller clock. Existing saved calibration
profiles remain stored. A reliable position source is required before an
intermediate percentage movement can start; losing that source during such a
movement requests Stop.

## Changes from b2

Settings no longer become unavailable just because a background permission
renewal is waiting behind other reads. The display can reuse a complete menu
and administrator context for up to five minutes, within the same device,
firmware and authenticated session. A received denial, role change, reset or
session change still blocks the affected controls immediately.

This cache is not permission to send a command. An edit renews administrator
access, controller menu and INFO before preparing the write. The existing
30-second authorization deadline and final dispatch checks still apply. Delayed
refreshes do not renew the cache's timestamp, and expired context is not retained
indefinitely. The same policy covers raw compatibility numbers/switches,
engineering numbers/selects and indexed motor controls.

The controller-menu diagnostic shares that display context instead of waiting
for a second inspection or holding up other diagnostic screens behind an already
queued renewal. Its full acquisition timestamps remain in downloaded diagnostics.
Actual old or contradictory automation-state readings still report stale; the
beta does not relabel old gate telemetry as current.

After updating, watch for settings repeatedly becoming unavailable and returning
with the same value while the gate is idle. No controller parameter change or
new position calibration is required for this fix.

## Broader settings

The reviewed catalog adds 77 ordinary Pro-menu scalar definitions that previously
had readable bindings without a scalar writer. Examples include acceleration,
braking, leaf timing, additional outputs, sensitivities and the scalar versions
of motor settings already supported as arrays. Sixteen entries already had an
indexed write path in b1; b2 adds their scalar counterpart.

This is a catalog count, not a promise of 77 new controls on every gate. A field
appears only when the controller advertises appropriate menu access and complete
usable INFO. A command that replies with a procedure, secret or unsupported
structure does not become a generic writable number merely because its name is
in the menu.

Pro aliases for the existing raw settings also use the shared interpreter and
the controller's actual ranges. Existing raw compatibility entities retain their
IDs and integer API. Their historical constraints are not silently replaced by
an arbitrary register-write service. Existing optional aliases retain their
enabled/hidden defaults and registry choices.

New Pro metadata is requested in small menu-directed batches. It does not join
the broad startup scan. The known current-position telemetry command has its own
read-only INFO path; it does not require the controller to advertise it as an
editable menu item. Enabling Pro or discovering a field sends no configuration
write.

## Shared interpretation

The supplied native decoder at `decompileInfo`, `0x22ba8`, was exercised in an
isolated ARM64 emulator. Its 17 recognized function-code mappings and 40
display-format mappings are captured independently in a regression fixture.
The raw legacy `data_format` and `function` fields remain available for comparison,
with decoded `function_type` and `display_format` alongside them.

The shared codec handles:

- Numeric values, signed INT values and the value's declared byte order.
- Native units, including seconds/milliseconds/minutes, percent, pulses,
  meters/centimeters/degrees, voltage/current/power and force units.
- The distinction between a percentage of the controller's reported maximum
  (`PCT`) and an absolute percentage value (`PCTVALUE`).
- Multiply/divide scales and virtual positions using the controller's
  transformation ratio. A missing ratio remains unavailable; it is not guessed.
- Boolean choices, direct option keys, indexed lists and inline string lists.
  Unknown labels keep their actual codes. Explicit Pro enum wire values supply
  the additional names; enum ordinals are never treated as request bytes.
- Read-only text, numeric block representations and bit/hex values with an
  explicit formatted representation. Secret and procedure types are not read
  or exposed as ordinary configuration values. Unverified diagnostic structures
  remain with their dedicated diagnostic adapters.

The INFO constraint bytes follow the native decoder's network byte order,
independently of the value's little-endian flag. Inverse engineering conversion
must land on a valid controller value and step. Only floating-point roundoff
around an exact value is tolerated; arbitrary user values are not silently
rounded to a different setting.

All ordinary Pro writes use current administrator/menu evidence, fresh INFO,
stationary/calibration/installer guards, target and session checks, one-send
semantics and readback. A changed displayed type, scale or virtual-position ratio
prevents the stale edit from being sent. No uncertain write is replayed.

The vendor library is not shipped or required by HA. Native encoder/decoder
references and software fixtures validate the port; they do not establish
physical behavior on every controller or firmware.

## Live M1...Mn current positions

When the controller reports an indexed `CTRL_POSITION_CURRENT` vector, separate
read-only **Current position M1**, **M2**, through **Mn** sensors are created,
using the reported element count (bounded to 16). The app's current-position
reader selects the same vector index used by its individual motor controls.

For new supported Pro installations these sensors are enabled/visible by default;
existing registry choices are preserved. If they were previously disabled,
enable the desired sensors on the device page.

Enabled telemetry attempts a read cycle every second while moving and every
five seconds while idle. Bus speed and command traffic determine the actual
resolution. Reads yield to commands, stop when the device is unhealthy or polling
is disabled, respect installer ownership, skip explicitly unsupported elements
and discard results from an obsolete session. Other configuration reads still
wait until stationary and retain their slower cadence.

Values use the controller's supported units and scaling. They are not averaged
into a cover percentage, and they do not create an individual motor cover or jog
button. Ordinary gate state and the existing display-position animation keep
their existing adapters. If no reliable overall position exists, these sensors
do not manufacture one.

## Updating and testing

1. Select **v0.9.1b5** explicitly in HACS/Marketplace with prereleases enabled,
   then restart HA. Stable 0.9.0 and rc5 remain available. Superseded 0.9.1b1/b2 releases have been withdrawn. No re-pairing
   or controller learning is required. Existing
   calibration remains stored; see the position-source exception above if an
   intermediate percentage becomes unknown.
2. With the gate stationary, inspect module access and enable Pro controls on a
   supported administrator account. Allow the initial batched reads to finish;
   discovering a larger supported menu can take several minutes.
3. Compare the displayed values, units, ranges, steps and named options with the
   app, sequentially rather than keeping competing local app sessions open.
4. During normal gate use, check that each available motor sensor follows its own
   reported position. Unsupported fields should remain unavailable rather than
   acquiring an estimated value.

Some parameter aliases may now show a different unit or converted value because
the earlier register-based guesses were incomplete. **Review automations using
engineering aliases before copying an old raw number into the new interpretation.**
The original raw compatibility entities remain the appropriate API for existing
raw-integer automations.

These are real controller settings, including settings that affect the mechanism
and remote operation. Start with read-only comparisons. If a familiar setting is
deliberately edited, record its original value, change one setting at a time and
check readback. No force adjustment, deliberate obstruction, reset or controller
relearning is needed as a release test.

Downloaded diagnostics include raw and interpreted metadata, values, units,
constraints, conversion context and per-motor entries. They should explain a
missing field or failed verification. No real gate setting was changed during
development. Installer procedures, Wi-Fi setup, receiver programming and firmware
are outside this beta's implementation scope.

The optional individual motor covers and capability-based entity discovery added
in b4 are documented in [Individual motor covers](motor_covers.md).
