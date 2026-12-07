# Nice 0.9.0: upgrading from 0.8.0

0.9.0 brings the fixes and improvements from the 0.8.1 and 0.9.0 prerelease
series to the stable channel. The largest visible changes are smoother position
reporting, more useful controller diagnostics, optional advanced settings and
clearer explanations when a device cannot support a function.

**0.9.0 has the same integration runtime code as 0.9.0rc5, apart from the version
number.** If you are already testing rc5, you can continue using it; there is no
new runtime fix to compare in this stable release.

## How to update

1. Make a normal Home Assistant backup. If you have edited the integration files,
   save those edits separately before HACS replaces them.
2. Update **Nice** to **0.9.0** through your existing HACS or Marketplace update
   screen, then **restart Home Assistant**. Downloading the files alone does not
   replace code already loaded by HA.
3. Keep your existing Nice entry, credentials, connection mode and calibration.
   Do not delete/re-add the integration or request new pairing as an upgrade step.
4. Check ordinary open/stop/close operation when you would normally use the gate,
   and review any dashboards or automations using the retired entities listed below.

There is no required controller relearning, calibration cycle, force adjustment
or module firmware update. Installing the integration does not reset or restore
existing controller parameters.

The saved config-entry schema is version 2 in both 0.8.0 and 0.9.0. Existing
cover and retained entity identities are preserved. Do not expect every device
to gain every entity: support is determined by the actual controller/module replies.

## What will look different

| Area | What you may notice after updating |
| --- | --- |
| Gate position | A smoother percentage between real readings, with forward jumps when a newer reading is farther along. A confirmed stop or direction change can still correct the displayed estimate. |
| Position support | Improved endpoint-based scaling on supported live-position devices. Devices without a usable numeric position still do not get an invented percentage. |
| Repairs | A warning can appear if the controller reports a reduced open endpoint. It asks you to check the reported travel rather than silently accepting a new full-open reference. |
| Device page | More optional diagnostic cards, parameter mirrors and advanced controls. Hidden entities and disabled entities are different; an unavailable entity can also be enabled but lack a valid reading. |
| Controller settings | Controller-reported ranges, steps, choices and units where verified. Some settings are now unavailable rather than showing or writing an unverified value. |
| Connection errors | More specific authentication, unsupported-command and recovery information. Ordinary commands retain priority over background reads. |
| Faults and history | Clearer separation between live events, the current obstruction flag, retained diagnostics and estimated stop/reversal explanations. |
| History volume | Diagnostic cards and configuration entities no longer add entries solely because an observation became older or an identical value was read again. |

## Position: smoother display, the same physical gate

On gates that report a real numeric position, HA can animate between readings.
It learns opening and closing separately, including slower and faster parts of
the journey. The display uses 90% of the estimated speed for that part of travel
to reduce the chance of running ahead of the next reading. **This changes the
display, not the motor speed or controller programming.**

During the same movement, repeated readings or readings behind the estimate do
not push the display backwards. New readings farther along advance it immediately.
When a stop or reversal is confirmed, the display can reconcile with the reported
position. Sparse or incorrect controller readings still limit accuracy.

The cover and **Gate position** sensor show the same display percentage. For
automations, the cover's `real_position` attribute holds the reported percentage;
`display_position` can include estimation, identified by
`display_position_estimated`. A reported value is still a controller observation,
not an independent physical measurement. Do not use the animated percentage as
proof of clearance or as a replacement for the gate's safety equipment.

Learning improves with useful readings during normal use and is saved across
restarts. A fresh calibration is not required simply to update. Calibration in
HA adjusts position estimation and stop targeting; it is separate from controller
travel/force learning. Changing controller speed can invalidate the relevant
learned speed profile, which then rebuilds during normal use.

See [Position and calibration](position_calibration.md) for the detailed behavior.

If HA raises a controller-limits repair, compare the actual travel and the
manufacturer app's values. Acknowledge the new reference only if the travel was
intentionally changed. An unexplained shortened travel needs investigation;
clearing the warning or running HA calibration is not a controller repair.

## Settings: more useful values, stricter checks

Supported controllers can expose additional parameters, named choices and values
with engineering units. For example, a named mode selector is easier to interpret
than a raw mode number. Where a scaled alternative is available, a different
displayed number can reflect different units rather than a changed controller
setting. Retained raw controls keep their existing IDs and integer service API.

Controller writes now require fresh **module administrator** access and verified
parameter information. New Pro settings additionally require the controller's
menu permissions. These checks are independent: being a module administrator
does not make every controller parameter supported.

If a setting becomes unavailable, check its explanation and diagnostics before
trying to change it. Missing metadata, unsupported commands, uncertain formats,
movement or unknown per-motor layouts can all prevent writing. An old slider
being visible did not establish that its value or write format was correct.
In particular, an unverified motor array is not treated as one combined scalar.

The integration's **Configure -> Pro controls** option is explicit. On a
supported device it can add more visible controls; enabling it does not itself
change the controller settings. Some IT4WIFI firmware accepts everyday gate
commands but rejects parameter access. A clearer error explains this distinction;
this release does not unlock that rejected access.

Refreshing/discovering data does not automatically reprogram the controller.
Changing a setting entity or deliberately using a configuration workflow can
send a real write, including when invoked by one of your HA automations. Keep
this distinction in mind when reviewing existing automations.

## Diagnostics: more information, fewer misleading conclusions

Depending on the device, you can inspect BlueBus devices, controller inputs and
outputs, motor/power values, counters, menu permissions and maneuver-history
evidence. Many extra diagnostic entities start disabled or hidden. Enable only
the ones you need; enabling every optional diagnostic adds read traffic and will
not create support for missing fields.

**Unknown, stale and unavailable have meaning.** For example, an all-zero history
buffer does not establish eight successful recent movements. A retained diagnostic
may describe an earlier maneuver. A force-limiter event and the current NHK
obstruction flag can differ without either observation being discarded. These
are not interchangeable measures of the gate's present physical condition.

Downloaded integration diagnostics include more source/freshness information,
bounded event/command history, and pinned NHK diagnostic-report snapshots.
Receipt time or a recent read does not prove that the controller returned a
current value. Credentials and private receiver/user identities are excluded or
redacted according to the supported diagnostic export paths.

The **Last successful update** timestamp remains an intentional heartbeat. Other
diagnostic cards no longer fill history merely because their ages increase.

## Check dashboards, templates and automations

Most existing cover controls and retained entities carry over. Review these
specific changes before relying on an old automation:

- **Photocell** and **Last stop reason** are retired, and their old registry
  entries are removed. Their earlier interpretation was unreliable. A supported
  BlueBus diagnostic can help inspect photocell information, and **Last state
  change cause** exposes reported live-event causes where available. Neither is
  a universal drop-in replacement. Validate the specific reading before using it.
- **Last 8 maneuvers** is interpreted as reported history evidence, with model
  limitations. Unknown/all-zero history must not be used as proof of success.
- **NHK diagnostic `causeCodeX91` alone** no longer increments the inferred
  abnormal-stop counter or fires `nice_bidiwifi_abnormal_stop`. Normal protocol
  events and the separate diagnostic-report evidence retain the report. Explicit
  T4 fault handling and other inferred-stop behavior remain separate.
- Routine capture timestamps and ticking ages are no longer entity attributes
  on the affected diagnostic cards and Module permission sensor. Configuration
  sensors, numbers and selects omit `observed_at` and `source`. Diagnostic
  poll/selective/cached DMP reads share the entity source `dmp_get`. Update any
  template using those removed fields. Full acquisition evidence remains in
  downloaded diagnostics.
- Keep a controller setting's existing units and entity identity in mind. Do
  not copy a raw numeric automation value into a differently scaled new alias.

Hidden means an entity is normally omitted from the main device presentation.
Disabled means HA does not run that entity until you enable it. Unavailable
means it currently has no usable value or cannot perform the requested function.

See the [entity reference](../entity_reference.md) for the individual entities.

## New Configure tools are optional

The Configure menu includes module-user/permission inspection, supported access
administration, receiver inspection, and device/configuration inspection tools.
Additional setup flows can request direct module access on supported devices.
Direct pairing still requires a module already reachable on Wi-Fi; this release
does not provide a complete replacement for the app's initial Wi-Fi setup.
Existing working installations do not need any of those setup flows.

Optional Nice cloud inspection can show existing scenes, rules and timers
associated with the configured accessory. It is an explicit read-only action
using credentials entered locally in HA. It does not import, execute or change
those records. HA areas, dashboards, scenes, schedules and notifications remain
managed through Home Assistant's own tools.

Receiver programming, force-map learning, factory resets, controller replacement,
firmware installation and other workflows without a verified complete protocol
remain blocked. Inspecting a menu or enabling a diagnostic does not authorize or
start one of those procedures. Keep using the manufacturer tools for those tasks.

## Reliability and remaining limits

The prerelease work includes fixes to startup/reload, connection/session cleanup,
permission expiry, event handling and background-read scheduling. Command
priority is preserved, and an uncertain command is not automatically replayed
on another route. Local/cloud/fallback choices from an existing entry are kept.

This does not guarantee recovery of a Wi-Fi module that has disappeared from
the network. Some legacy module/firmware combinations still reject local sessions
or advanced parameter requests. Physical force-limiter stops and the origin of
previously reported force-setting changes remain under investigation. Upgrading
is not a reason to raise force, disable protections or trigger controller learning.

If an ordinary-use problem recurs, include the loaded integration version,
controller/module hardware and firmware, the time/time zone, a sanitized diagnostic
download and matching logs. Capture before a manual reload when practical so the
retained evidence is available. There is no need to provoke an obstruction or
network outage to test this release.

## Validation and release scope

The rc5 runtime passed **1,594 tests**, with CI, HACS and Hassfest checks. Software
tests cover setup/migration and entity identity preservation; hardware coverage
still depends on the controller/module combination. This release promotes that
runtime without adding another feature or changing controller behavior.

0.9.0 is the recommended stable update from 0.8.0. **0.9.0rc5 remains available**
for ongoing testing. Earlier beta/RC releases are withdrawn from the public
release list; their Git tags remain historical references.
