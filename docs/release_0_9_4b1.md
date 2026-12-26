# 0.9.4b1

This beta builds on stable 0.9.3. It targets the startup wait in #99 and the
individual motor preparation failure reported in #38.

## Home Assistant startup

Optional Nice runtime jobs now use Home Assistant's background-task API. Slow
setting discovery, diagnostic reads, controller configuration and motor telemetry
can continue without holding HA's startup completion barrier. Their executor
reads are also excluded from that barrier. The integration still owns these jobs
and cancels/drains them on unload; their first execution is not eager.

The initial authenticated connection and essential first refresh are still
awaited. An unresponsive module can therefore still delay entry setup. This beta
does not claim to resolve the module hangs reported in #98.

## Individual motor covers

A slow administrator/menu refresh could leave the stationary position samples
older than the two-second feedback limit before the first movement pulse. The
integration now refreshes the menu, reserves the authenticated movement route,
then obtains two fresh stationary samples from each motor before starting.

Both motors are sampled independently. Movement during preparation, stale
feedback, a changed session, changed limits or changed decoding metadata still
reject the request. A failed preflight waits for both readers to finish before
releasing ownership. Dispatch diagnostics now distinguish an expired command
from expired selected-motor or peer feedback.

The two-second feedback limit, three-second progress limit, sixty-second travel
limit, 400 ms command repeats, bounded outstanding requests and native Stop
behavior are unchanged. No force, learned endpoint or calibration value is
modified by this update.

## What to check

Install 0.9.4b1 through HACS and restart Home Assistant. For #99, compare startup
time and the bootstrap task list. Optional Nice reads should no longer appear as
jobs holding startup open; report initial integration setup time separately.

For #38, only with the gate visible and the area clear, try a short individual
motor movement and Stop. Verify the other leaf stays stationary. Start with one
motor, then test the other separately if the first behaves correctly. Do not
change force settings or rerun learning for this comparison. If a request fails,
record the time and timezone and download sanitized integration diagnostics
promptly, especially the motor_control failure detail and timing fields.

Scripted-controller tests reproduce a menu delay longer than the feedback limit,
delayed replies on the real transport stack, cancellation, stale samples, peer
read failure, pending acknowledgements and Stop priority. Physical behavior on
an MC824H still needs confirmation. Stable 0.9.3 remains available for rollback.
