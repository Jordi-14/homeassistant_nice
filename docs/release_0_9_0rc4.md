# v0.9.0rc4 release candidate

RC4 freezes the current candidate for ordinary-use validation before a separate
0.9.0 stable decision. It includes the b28 recovery/evidence fixes and PR #84's
specific Pro-controls error message. There are no additional runtime changes
from the reviewed merge of #84.

## Compared with rc3

- Pro permission checks use one captured menu/profile and retain fresh dispatch
  validation. Expiry produces a denial instead of an `unknown_set` exception.
- Recoverable close runs on the active session owner and completes before another
  exchange enters. Cleanup cannot replace the original failure with a competing
  lock-acquisition timeout. Shutdown fencing and no automatic write replay remain.
- NHK diagnostic reports have a received count and bounded, redacted pinned
  snapshots with codes, controller/HA times, session, observed movement context,
  and the source/read age of available position and limit observations.
- NHK `causeCodeX91` alone does not assert a fresh abnormal stop. Normal protocol
  events retain it; explicit T4 fault and legacy inferred-stop handling remain
  separate. Diagnostic DoorStatus is context and does not replace live motion.
- Pro setup specifically explains NHK Code 5 on T4_REQUEST. Unsupported DMP
  replies, pairing failures and bus timeouts keep their generic error handling.
  That explanation does not add parameter access to an unsupported module.

See [b28 recovery behavior and evidence fields](recovery_beta.md) for details.

## Updating

Select **v0.9.0rc4** in HACS and restart Home Assistant. RC4 sorts above rc3 and
b28; testers no longer need to choose the lower-numbered corrective beta.
Preserve any local code additions before replacing them with the released files.
Keep controller settings, credentials and calibration for the comparison.

The saved config-entry schema is version 2 in both stable 0.8.0 and rc4. Software
checks cover current entries without data/identity rewriting, older entry
migration with cover registry identity preserved, setup and entity catalog paths.
These are software fixtures, not a claim that every real 0.8.0 installation or
custom entity name has been upgraded on hardware.

Check ordinary controls, reported position, connection health and startup/reload.
For a naturally occurring failure, preserve its time/time zone, sanitized debug
excerpt and downloaded diagnostics before a manual reload when practical. The
pinned diagnostic section is `event_stream.diagnostic_reports`. No deliberate
network interruption, obstruction, extra gate cycle, reset or relearning is needed.

## Stable-release decision

Collect ordinary-use feedback on the b28 recovery changes, especially from #28
and #75, plus regression feedback on controls and reloads. Receipt times and
recent reads do not prove that a controller's returned value is current. Existing
model, per-motor, all-zero history and app-parity gaps remain explicit.

Further features are outside this RC; corrections for demonstrated regressions
can be included in a subsequent candidate. RC4 is not an automatic stable
promotion or a claimed cure for module LAN disappearance and physical gate stops.
