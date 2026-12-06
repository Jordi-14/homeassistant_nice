# v0.9.0rc5 release candidate

RC5 fixes excessive entity updates caused by routine observation metadata.
It includes all rc4 recovery, command and diagnostic-report fixes.

## Compared with rc4

- Module permission no longer publishes a constantly increasing role age or a
  new acquisition timestamp with every read.
- Diagnostic cards omit ticking ages, per-field ages and routine read timestamps.
  Equivalent poll, selective and cached DMP GET paths use the stable entity
  source `dmp_get`. Their original sources remain in downloaded diagnostics.
- Configuration sensors, numbers and selects omit `observed_at` and `source`.
  Reading an unchanged setting no longer adds a history entry for those fields.
- Actual values, raw values, permissions, errors, availability and diagnostic
  stale/recovery transitions continue to update. Backend freshness checks and
  downloaded diagnostic evidence retain their timestamps and ages.
- Diagnostic documentation distinguishes a retained `04/01` outcome, a live
  T4 stop event and the current NHK obstruction flag. It records the reported
  model-specific history differences from #64 without assuming universal timing.

Gate polling, command priority and position animation keep their existing timing.
Last successful update remains a deliberate timestamp heartbeat. Protocol events
also retain their event receipt timestamps.

## Updating and ordinary-use checks

Select **v0.9.0rc5** in HACS and restart Home Assistant. Keep your existing
controller settings, credentials and calibration. Entity IDs and config-entry
schema are unchanged.

If an automation or template uses the removed entity metadata attributes listed
above, update it. Full acquisition evidence remains available in the downloaded
integration diagnostics; these fields are no longer a per-entity ticking clock.

While the gate is idle, check that Module permission, Controller menu permissions
and Controller automation state no longer fill history merely because their
read ages increase. Genuine stale/available transitions should still appear.
During ordinary use, real movement and configuration changes should still be
reported. No extra movement, obstruction, relearning or force-setting test is
needed to verify this release.

This release does not establish the origin of previously observed force-setting
changes or solve physical force-limiter stops. Existing unsupported parameter
transports and unverified per-motor writes remain unavailable.
