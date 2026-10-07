# Bounded history retention

The additive retention release leaves `history_cleanup.enabled=false`. The stable
HMAC key counts Telegram bot/contact pairs without retaining Telegram user IDs in
the compact registry. Detailed contacts remain while they provide a live dialog,
subscription state or an unfinished dependency. Delivery counters combine live
rows and permanent numeric daily bins. Replay receipts have a separate lifetime.

Only run the operator against a completed, exact-revision production release:

```sh
python infra/kubernetes/scripts/verify-welcome-retention.py seed \
  --revision "$RETENTION_REVISION" --kubeconfig "$RETENTION_KUBECONFIG"
```

Repeat `seed` until its aggregate response reports `complete=true`. Each invocation
uses at most five batches of 1,000, one direct-primary connection without overflow,
SQL timeout two seconds, transaction budget 2.5 seconds and total runtime 45 seconds.
Maintenance is paused during the operator Job and its previous suspension state is
restored only after the Job has finished. Unknown Job outcomes leave it suspended.
The existing maintenance resource budget is preserved.

Then repeat the following until `complete=true`:

```sh
python infra/kubernetes/scripts/verify-welcome-retention.py verify \
  --revision "$RETENTION_REVISION" --kubeconfig "$RETENTION_KUBECONFIG" \
  --restore-proof /private/tmp/gramly-retention-restore-verify.log
```

Verification walks existing contacts by primary key in the same bounded batches,
checks HMAC membership and compares exact per-bot registry counters. It stores only
an aggregate checkpoint in the existing FeatureFlag. A successful isolated restore
proof is required; large restored-table row estimates are explicitly estimates.
This proves restoration and reference validity, not uninterrupted production failover.

Enabling is a separate operator action after the full verification:

```sh
python infra/kubernetes/scripts/verify-welcome-retention.py enable \
  --revision "$RETENTION_REVISION" --kubeconfig "$RETENTION_KUBECONFIG"
```

The operator fences immutable API/worker images and old contact-writer pods, and
requires current latency, queues, diagnostics, expired-lease checks and a streaming
replica within five seconds, measured by fresh CNPG metrics. Missing metrics fail closed; the operator
never grants broad monitoring privileges. Maintenance checks those guards again
while running. No Telegram sends or queue processing are invoked by these gates.

Use `disable` with the same arguments to close the gate. This prevents subsequent
retention batches; a batch which has already committed is permanent. Do not roll
back to receipt-unaware images after any archive/cleanup has committed. The release
operator permits image rollback only before cleanup and leaves additive tables and
the stable HMAC key intact.

Job results and external operator records contain aggregates only. They never
include recipient lists, Telegram IDs, HMAC digests/keys, DSNs or message payloads.
The operator records each proof/enable/disable as a security audit event.
