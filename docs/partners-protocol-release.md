# Partners owner protocol release

The release uses two images from the same final, tested source revision and Dockerfile.
The standard image bakes `PARTNERS_OWNER_UI_ENABLED=true`; the bridge image bakes
`false` using the single fixed build argument. This is an operational transition,
not an admin or customer setting. CI asserts the tracked ARG/ENV relationship and
uses temporary copies of that recipe through the existing build-only proxy. The
standard copy appends an effective-environment assertion for true; the bridge copy
appends explicit `ENV PARTNERS_OWNER_UI_ENABLED=false` and an assertion for false.
CI does not use `docker run` or publish images. The release build uses the fixed
build argument instead, then inspects the immutable built image ID before writing
a successful receipt containing those build arguments.

## Compatibility boundary

The original `8d5f686a` worker cannot consume `renderOwnerScreen` or decode `ui:*`
callbacks. Worker readiness is not a barrier: queue processing starts before the
readiness probe. Never mix that binary with modern writers.

A fresh owner on the bridge receives legacy `sendMessage` screens and raw callbacks,
without new `OwnerState.data.ui`. Existing modern state remains modern even with the
flag disabled, and readers always handle render intents and revision-bound callbacks.
Async onboarding/configure results and retry/error notices follow the same rule.
The bridge therefore remains a compatible fallback after modern screens exist.

## Release order

1. Before the first bridge rollout, verify there are no persisted modern UI states
   and no render intents. If either exists, stop and design a non-overlapping
   transition; setting the bridge flag to false does not downgrade existing owners.
2. Keep the required-channel gate disabled while any original worker remains.
   Keep webhook API admission and PostgreSQL available throughout the worker rollout.
3. Roll every original worker to the bridge image. Verify the image of every worker,
   including terminating pods; no original process may remain before the next step.
4. Once only dual readers run, the required-channel gate may be enabled. Raw bridge
   subscription rechecks force membership refresh and return to the menu safely.
5. Roll from bridge to the standard image. Mixed bridge/standard workers are compatible.
   Retain the bridge digest and both build receipts with the same source revision.

Read-only preflight queries (the first rollout requires both counts to be zero):

```sql
SELECT count(*) FROM partners_owner_state
WHERE coalesce(data->'ui', '{}'::jsonb) <> '{}'::jsonb;
SELECT count(*) FROM partners_outbox
WHERE method = 'renderOwnerScreen' AND status IN ('pending', 'processing');
```

Do not truncate queues, reset leases, clear UI state or change `unknown` sends to
`pending`. Webhooks commit the durable event before returning success. Queued inputs
continue after restart; uncertain non-idempotent sends retain their no-blind-replay rule.
Old raw connection buttons can require opening the current menu after full-mode
activation; modern stale-form guards remain in force.

## Shutdown and rollback

SIGTERM/SIGINT stop new top-level ticks and lane claims. A claim also rechecks stop
before marking a row processing. A tick entered before the signal is admitted work;
its internal financial/domain steps retain their existing transaction and reconciliation
semantics. Idle sleeps wake immediately. Clients and the database engine close after
admitted work completes.

After 80 seconds, the worker warns and continues draining; it does not cancel an
uncertain financial request for a clean exit. Kubernetes' existing 90-second process
grace is the host limit. Completion within that limit is best-effort unless every
provider and SQL bound is proven. Forced termination preserves leases and unknown
outcomes for normal reconciliation.

After any modern screen has been emitted, never roll the worker back to `8d5f686a`:
Telegram buttons and persisted state survive an empty render queue. Use the compatible
bridge image or a forward fix. Reverting API/web layers needs their own contract checks;
it does not make an old worker compatible.
