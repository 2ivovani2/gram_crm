# Client inbox priority rollout

1. Apply migration 0069 (online partial indexes); verify both indexes are valid.
2. Roll API producers first: client events now store the subscriber's actor ID.
3. After all old API pods have drained, backfill actor IDs only for active client
   inbox rows (pending/retry/processing), in bounded committed batches. Use
   `inbox_policy.client_actor_id`; do not overwrite existing IDs or touch payloads,
   leases, receipts, attempts or scheduled times. Verify no identifiable active
   client actor remains NULL before enabling priority consumers.
4. Roll event consumers. New joins/callbacks/private messages get priority;
   same-user events retain update order. FIFO slots and every fourth claim keep
   membership updates progressing. Shared channel locks retain the configuration
   fence while allowing different subscribers to proceed concurrently.
5. Roll delivery consumers: approvals use at most a quarter of worker slots,
   leaving room for new greetings. Include the bot-scoped single-media file-ID cache and
   external-stage timings. Watch urgent lag, expired windows, inbox age and I/O
   stages. Never replay ambiguous Telegram sends.

Rollback consumers before producers; keep the compatible indexes and actor IDs.
No business delays or existing delivery snapshots change.

`welcome_external_stage_duration_seconds` separates storage wait, download and
Telegram request time. The download budget is checked between streaming reads;
socket timeouts/provider retries can exceed that budget. It is not an end-to-end
latency guarantee. Cancellation retains the thread's slot and temporary file
until its I/O ends. Cache entries last one hour per process; a restart is cold.
