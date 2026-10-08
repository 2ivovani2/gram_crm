# Automatic client-bot audience

A private incoming message (including `/start`) establishes durable personal-dialog access.
An accepted persistent-write activation also establishes access. Join requests, outgoing
greetings and arbitrary callback queries do not. Captcha is off by default. Owners can
require the existing emoji captcha for new people using the switch in each bot's card.

The shared audience predicate requires an active bot, a started personal dialog, known
reachability and no opt-out/block. `/stop` and the unsubscribe button persist across
messages and repeated `/start`; `/subscribe` explicitly resumes broadcasts. A legacy
captcha created before an opt-out cannot undo it. Contacts and evidence stay scoped
to the bot through ownership transfers.

The switch's UTC cutover preserves previously available personal dialogs and existing
captcha confirmations. New personal starts, subscribe links, `/subscribe`, and write
activations after the cutover require a successful captcha before broadcast eligibility.
Disabling immediately removes that extra requirement. Repeated enabled requests preserve
the cutover; a later off-to-on transition establishes a new one. The API counter, CSV,
dashboard, recipient snapshot and worker recheck use the same availability predicate.

## Release order

1. Preserve plan rotation settings in the operator snapshot and set only `rotation=false`.
   Drain or terminally close pending rotation; do not alter greeting/broadcast workers.
2. Require green CI for the exact revision. Publish backend/web images to a verified
   private Docker Hub repository with distinct immutable tags and deploy by digest.
3. Apply migrations through `0046_audience` in staging, then verify without Telegram
   credentials or uploads. The separate unfinished private-View branch is excluded.
4. Apply the additive schema in production. Roll event consumers first, then run
   `python -m gramly_welcome.audience_backfill` (read-only preview) and repeat with
   `--apply`. It commits at most 50 contacts per transaction with 2s SQL/1s lock limits.
   Known evidence is read in 50-contact batches; private messages are checked in fixed
   500-event primary-key windows, avoiding repeated full inbox scans per contact.
5. Roll bulk delivery, API, owner UI and web. Preserve replicas, resources, worker lanes
   and immutable images of unrelated services. Verify owner-scoped counts, healthy pods,
   continued greeting delivery and zero new rotation sends.

The backfill accepts existing explicit consent, a personal-start captcha, verified write
activation or a retained incoming private message. It never invents consent and never
clears an opt-out. Callback-only historical flags with no evidence remain unavailable;
a subsequent private message establishes access normally.

Rotation scheduling/sending additionally requires the explicit `rotation_sending` feature
flag. Missing/disabled means paused. Keep it disabled during rollback; do not restore the
saved entitlement until rotation is deliberately released again.

Rollback uses the recorded previous image digests. Keep the additive schema and evidence
column in place, and leave rotation disabled. Do not delete history or reset subscriptions.
