# Obstruction state and recovery

The NHK `Obstruct` field is optional in the decompiled Welcome STATUS and CHANGE
models. A missing field is not an explicit clear and is not a new intervention.
Controller diagnostic codes and sampled limiter levels are separate evidence.

The integration retains three states: known clear, known obstruction and unknown.
An ordinary DMP poll with no fresh NHK observation preserves the known value.
After event-stream loss or a new connection, the old obstruction baseline is
invalidated and the next eligible poll may read a fresh NHK STATUS baseline.
That baseline does not generate an obstruction event by itself.

Fresh obstruction fields from startup and periodic NHK reads pass through the
same ordered observation reducer as live events. The merge explicitly declares
the field, its register and capture time while retaining DMP movement and encoder
values. An event received during the poll wins before the controller accepts the
result as its event-deduplication baseline. A retained true flag is not counted
again because a poll or reconnection happened.

A failed baseline read does not create an immediate retry loop on each DMP poll.
The existing extended-status cadence provides another opportunity. If a later
response still omits `Obstruct`, the integration keeps the previous observation
or remains unknown after session loss. It never substitutes false to make an
unavailable sensor appear healthy.

RC3 corrects three paths found while investigating issue #42: one-time seeding
not rearmed after event loss, a seeded value omitted from explicit field metadata,
and periodic NHK reads whose obstruction value was not applied. Eight regression
cases cover recovery to both values, periodic observation to both values, omitted
fields, a newer live event racing a poll, recovery after a failed seed, and a
connection change detected before polling. Connection changes are reconciled
before taking the poll token, so that reset cannot invalidate its own new baseline.

These are software reproductions. They do not establish which path occurred on
the reporter's MC824H without a matching timestamp and diagnostic capture. Existing
native INFO scaling, unknown per-motor layouts, all-zero history uncertainty and
model-specific hardware limits are unchanged.
