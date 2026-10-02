# Welcome high-throughput runtime

## Service objectives

The capacity gate is 43 new five-step flows per second for 60 minutes and a
ten-minute burst at 86 flows per second. Webhook p95/p99 must stay below
100/250 ms. Deadline-bound delivery p95/p99 must stay below 5/15 seconds, with
no committed inbox loss and no new expired join-request windows.

## Delivery isolation

The delivery executable supports `WELCOME_DELIVERY_LANES`. Production runs
three isolated pools:

- `urgent,standard`: greeting chains, join requests and activations; 16 actions
  per pod, 2–4 pods;
- `interactive`: subscriber and owner-triggered messages; 8 actions per pod,
  2 pods;
- `bulk`: broadcasts and channel rotation; 8 actions per pod, 0–1 pods.

The October 2026 advertising capacity ceiling also bounds inbox workers to
2–4 pods. With current pools (events 3, delivery 4, interactive/bulk 3 and
View 2 connections per pod, no overflow), these workers consume at most
39 server connections, versus 25 at the current 2/2/2/1/1 layout. Other
services and maintenance retain the remainder of PostgreSQL's 150 connection
budget. This is a conservative ceiling for the existing four 8 GiB nodes,
not validation of the 155,000 flows/hour objective. Recheck memory and pool
usage before raising it. Scaler failure falls back to two Hello workers;
View traffic is excluded from Hello's queue trigger.

View continuously refills four processing slots instead of waiting for a
whole batch. PostgreSQL claims only the first open update per actor, including
pending retries and expired leases. This preserves conversational order
across workers. A timed-out lease is explicitly requeued using the existing
bounded retry policy. External View work never holds a database connection.

Run `WELCOME_TEST_DATABASE_URL=... python ops/welcome/view_queue_load_test.py`
against a database ending in `_test` or `_staging`. The script creates and
removes its own schema, simulates external analysis latency, and checks 200
View updates alongside 1,000 Hello acknowledgements, timeout recovery,
expired leases, actor order and slot refill. It does not test Telegram
delivery throughput or grant a higher production SLO.

Each external action obtains and releases its own short database session. The
Telegram HTTP client pool is process-scoped, bounded and keyed by an opaque
token fingerprint. A hierarchical Valkey GCRA bucket enforces bot and chat
limits; bulk has a separate 20/s ceiling under the default 28/s bot ceiling so
urgent traffic always has headroom.

`delivery_job` is the durable migration boundary for the Streams dispatcher.
Database triggers dual-write all seven legacy queue types and keep their state
in sync. PostgreSQL remains authoritative. Valkey may only contain a job ID;
consumers must acquire the source lease in PostgreSQL before an external call.
The legacy claim path remains the rollback path until the Streams canary has
completed and drained.

## Dependency behaviour

- Telegram transient network/5xx failures feed a 30-second circuit. At least
  20 samples and 50% failures open it for 15 seconds; three probes close it.
- Telegram 429 establishes a distributed bot cooldown. 400/401/403 do not
  open the global circuit.
- Three consecutive Valkey errors open the local limiter circuit for five
  seconds. Work remains leased in PostgreSQL and is retried with jitter.
- A webhook is never acknowledged before the primary PostgreSQL commit. Strict
  synchronous replication to a standby is a separate release gate and is not
  active in the current two-instance production cluster.
- `delivery_job` terminal rows leave the hot table after seven days. Monthly
  history partitions are retained for approximately 180 days.

## Release gate

1. Apply the PgBouncer Pooler and synchronous-write setting while keeping the
   current two PostgreSQL instances and resource requests. Confirm both database
   instances plus three PgBouncer instances are healthy. Add a third PostgreSQL
   instance and larger node pool only after a measured capacity gate justifies
   the extra capacity and the cluster can schedule it.
2. Run migrations `0032` and `0033`; compare dispatchable rows in each legacy
   queue with `delivery_job` grouped by `source_kind`. A `join_request` with
   status `pending` awaits an external event and must not enter the job queue.
3. Deploy lane workers paused, verify rendered manifests and Prometheus targets,
   then enable urgent, interactive and bulk pools in that order.
4. Run `ops/welcome/load_test.py` for webhook ingestion. A five-step
   Telegram-compatible delivery load scenario at the rates above is still
   required before claiming the 155,000-flows-per-hour target.
5. Exercise Telegram 429/5xx, a 60-second Valkey outage, an S3 outage and a
   PostgreSQL switchover. Urgent work must recover without a retry storm.
6. Promote 5%, 10%, 50% and 100%. Stop promotion on SLO burn, an expired join
   window, dual-write drift or a circuit that remains open.

The initial release uses the legacy PostgreSQL consumer with isolated worker
pools. The Streams relay stays disabled; enabling a Streams consumer, the
third database replica and the target throughput are separate gated steps.

As of 2026-09-23, this initial release is live. Production has two PostgreSQL
instances with `minSyncReplicas=0`; the PgBouncer Pooler is not applied. The
working delivery path still claims legacy PostgreSQL queues, while
`delivery_job` is shadow state. Migration `0033` removed waiting join requests
from that state. The 155,000-flows-per-hour target and RPO=0 have not been
validated or enabled. The four existing VKE nodes were sufficient for this
stage; later capacity changes require the load and chaos gates above.

Rollback disables the new lane deployments and restores the original combined
worker configuration. Source rows and inbox events remain intact, so rollback
does not require reversing migration `0032`.
