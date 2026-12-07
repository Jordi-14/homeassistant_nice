# Recovery and diagnostic evidence: v0.9.0b28

These recovery changes shipped in b28 and are included in stable **0.9.0** and
the retained **0.9.0rc5** test release. B28 is a historical reference and is no
longer offered for installation. See the [0.9.0 upgrade guide](release_0_9_0.md).
Controller settings, paired access and calibration do not need to be changed.

## Connection cleanup

Recoverable close is queued on the current session owner, or runs immediately
if the session is idle. Preemptible reads yield and no new exchange can enter
until the queued close finishes. Cleanup therefore cannot introduce a second
lock-acquisition timeout that replaces the original connection error. It does
not close TLS concurrently from another thread or replay writes. Permanent
shutdown still fences queued work and waits for completion. An unexpected close
callback failure fences the session and exposes only its error class through
the scheduler diagnostics; it does not silently reuse the session.

This improves integration recovery. It does not repair Wi-Fi association or
establish why a module disappeared from a router's client list during a LAN outage.

## Menu permission expiry

Each permission decision uses one captured profile and menu snapshot. Unknown
or expired evidence produces a permission denial, rather than looking for an
`unknown_set` attribute. Writes retain their separate fresh dispatch-time guards.

## NHK diagnostic reports

`event_stream.diagnostic_reports` in integration diagnostics holds a received-report
count and up to eight pinned snapshots. These are separate from the rolling event
timeline and the legacy inferred abnormal-stop counter. The snapshot includes:

- Raw diagnostic codes, module timestamp, relative timestamp and HA receipt time.
- The observation session, repeated/changed report content and observed movement
  sequence. A later observed movement gets a separate snapshot even with the same code.
- State, encoder, endpoints and limit-switch observations available before applying
  the diagnostic, including their sources and read ages, plus the HA display value.

These are reported values, not independent measurements. A recent read does not
prove the controller's returned value is current. Module times are retained without
assuming their timezone. Changed content, a new message ID or reconnection cannot
establish a fresh physical intervention, so intervention freshness remains unknown.
Snapshots are bounded, redacted, and returned as copies; raw frames, credentials,
remote identifiers and keys are not retained by this feature.

An NHK `causeCodeX91` alone no longer increments `abnormal_stop_count` or fires
`nice_bidiwifi_abnormal_stop`. The normal protocol event still contains the report,
and the dedicated diagnostic count/snapshots preserve it. Existing explicit T4 fault
and legacy inferred-stop handling remain separate; that counter is not a count of
independently proven physical faults. A diagnostic's contextual DoorStatus does
not overwrite live movement state or reset its movement tracking.

The MC824H torque scaling, missing motor speed support and all-zero history
interpretation are unchanged. No missing sensor value is manufactured.

## Ordinary-use checks

Check controls, Pro-setting availability, startup/reload and normal connection
recovery. If a natural connection incident recurs, capture sanitized integration
diagnostics before a manual reload when practical, with its time and time zone.
For a diagnostic report, compare its pinned codes and observation ages with the
matching app log and what was physically observed. No deliberate network outage,
obstruction, additional gate cycle, relearning or parameter change is requested.

Software regressions cover permission expiry, busy-session cleanup, cleanup versus
the next exchange and shutdown, preserving the original error, redaction/bounds,
retained diagnostics across sessions, distinct movement contexts and continued
handling of an explicit T4 fault. Reporter-specific hardware validation is pending.
