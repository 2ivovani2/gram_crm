# Three-day database history retention

The existing five-minute Welcome maintenance CronJob owns database cleanup. Its
`history_cleanup` gate stays disabled until the release checks below pass.
It never calls object storage cleanup. SQL is limited to two seconds, each
transaction to 2.5 seconds, one connection and 45 seconds per run, with at most
five batches per category. A failed guard or cleanup SQL stops further deletion
for that run. A zero batch or a timeout does not establish category completion.

Terminal chains, terminal jobs, completed inbox events, ordinary diagnostics and
Owner response bodies retain 72 hours. Compact receipts and technical audit keep
the existing 180-day retention. View retains its existing 7/14/30/90-day windows.
Uncertain sends, active dependencies, future timers, active jobs and source/job
disagreements remain protected. Missing chain/inbox completion timestamps stay
protected rather than expiring from creation time. Owner reply terminal transitions
are timestamped by a database trigger, including writes from the running old workers;
unknown historical completion stays protected. Account, payment, subscription and consent data
are outside this cleanup.

Contacts need 72 hours without activity, no bot start, personal dialog, consent,
unsubscribe or incoming foreign key. Eligibility is checked again after locking.
The HMAC registry and its exact counters are updated in the same transaction.
Contacts first seen within seven days remain necessary for the existing weekly
owner activity calculation, which deduplicates people across bots. Their deletion
waits for that calculation's window even when last activity is older than 72 hours.

## Release gate

1. Complete a fresh CNPG backup and prove that its end WAL was archived. Restore
   it with `infra/kubernetes/scripts/verify-cnpg-restore.sh` into the isolated
   PostgreSQL cluster. The reviewed temporary restore volume is 40 GiB. Save
   backup identity, restore readiness, schema checks and validation results in a
   permanent evidence folder. If cloud provisioning is unavailable, an explicitly
   authorized Mac restore may use a dedicated Docker volume and the exact production
   PostgreSQL/Barman images. Pass S3 credentials in memory, publish no ports and
   replay downloaded WAL with network disabled; delete the local copy after checks. An old `restore_verified` value is insufficient.
2. Independently reconcile every live contact with the existing HMAC registry
   and every registry counter with its registered entries, with bounded reads.
   Record only aggregate results. Restore `registry_verified` only after this
   passes; do not change the key or reset the registry to bypass a discrepancy.
3. On the restored data, check actual DELETE plans, FK and scheduler triggers
   using the maintenance planner settings and time limits. Verify atomic
   aggregates/receipts, rollback, retry and concurrent processing. Create an
   additional concurrent index only if these measurements establish its need.
   The production expired-job lease probe timed out at two seconds while using the
   broad status index; validate the small processing-lease index on the restored
   copy before applying it concurrently. Do not raise the guard timeout.
4. Pass all required CI checks and publish the exact checked revision as an
   immutable image. Change only the maintenance workload image for this release.
   Keep the existing CronJob suspended until the canary passes.
5. Set `history_cleanup.config.sweep_at` to a fixed UTC instant for the initial
   backlog. It is the frozen run time; the actual eligibility cutoff is 72 hours
   earlier. Enable only with the fresh restore and registry proofs attached.
6. Run the same image's `python -m gramly_welcome.maintenance --canary`. This
   selects one batch of at most ten rows per category (operation batches include
   their dependent-row budget). Keep the existing guards and time limits. Save
   per-category results, skipped reasons, cumulative counters and queue health.
   The 45-second limit can require another canary run to reach all categories.
7. After counters and queues agree, resume the existing five-minute CronJob.
   `operations_progress` and `flows_progress` advance independently through the terminal-flow retention index in
   bounded windows and commits with each delete. Protected windows cannot stop
   later chains; later full passes revisit remaining leaves and protected rows.
   `membership_progress` similarly bounds old membership dependency probes to
   500 rows before filtering and locking. It commits with deletion, advances
   through protected windows and wraps for another pass; a zero batch is not
   category exhaustion. A concurrent `(contact_id, channel_id)` departure-event
   index alone did not resolve the production timeout, so it is not accepted
   as proof of remediation.

## Evidence and completion

Store anonymized batch logs, guard failures, before/after numerical totals,
category sweep coverage and remaining eligible counts outside `/tmp`. Preserve
previous violations and missing evidence as limitations. Never copy contact
identities, payloads, infrastructure credentials or the HMAC key into these
artifacts or an automation prompt. Latency evidence includes the number of real
responses; an empty series does not establish the SLO.

After complete initial coverage and a bounded residual verification for every
allowed category, remove only `sweep_at` to move to rolling 72-hour retention.
Do not equate a cursor pass, an empty batch or a timeout with
exhaustion. Keep observing until all categories are confirmed exhausted and a
full 24 hours of healthy regular maintenance have elapsed after the final real
stage. Only then report completion and pause the existing observation automation.

Ordinary VACUUM may run sequentially on processed tables under load control.
Do not use VACUUM FULL, repacking or bulk index rebuilds. Deleted space becomes
reusable inside PostgreSQL; shrinking already allocated volume files or cost is
not a completion criterion.
