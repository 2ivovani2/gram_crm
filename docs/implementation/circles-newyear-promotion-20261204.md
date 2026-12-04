# Circles: New Year author bundle + random gift

## Agreed contract

Current RUB/USD prices stay unchanged; Stars offers remain hidden. Every eligible new author-bundle invoice saves its promotion ID, version, realm, bot and promise. Each paid bundle gives one random other sellable bundle from the entire catalogue; already purchased/gifted or fully opened bundles are excluded. Contents are fixed at allocation; future publications are not included. No gifts for view packs, contacts, manual grants or historical invoices. No advertised deadline: manual switch-off.

Gift obligations use a unique source order, survive disabling new offers, and allocate under the customer lock. No synthetic paid order or referral commission is created for the gift. Issued access survives notification failure. Exhaustion keeps an explicit waiting obligation. Refunds use the existing access-review workflow; issued/independently obtained access is not deleted automatically. Gift receipt buttons work with an existing active screen.

Marketing reuses the durable campaigns/outbox pipeline and 1 attempt/s shared policy lock. One launch audience, then at least 12 real hours between promotion attempts; normal recurring quotas/idle checks remain. Purchasers are suppressed from promotion reminders, but can purchase again manually. News preempts queued promotion reminders. No paused-bot reset or mass synthetic messages.

## Findings and coverage

Prepared financial snapshot 4 December 14:30 Moscow: 241 paid orders, of which 221 views, 19 individual clips/contacts, one author bundle. 45 bundle invoices. Author catalogue: 22 eligible authors, 171 published clips, median 6, 17 authors at most 10 clips; current bundle RUB prices include 500 and 745. This makes bundles expensive relative to views/contact; owner explicitly retained prices.

Bounded authoritative order diagnosis at 2026-12-04T12:23:03Z: bundle orders include 36 expired (21 SBP, 6 Stripe, 4 hosted crypto, 5 Crypto Pay), 10 cancelled (7 SBP, 1 hosted crypto, 2 Crypto Pay), 8 pending historical Stars without invoice IDs, 1 paid SBP. These are not 46 proven technical gateway failures. No historical invoices changed. Behavioral coverage has gaps; do not infer a complete causal funnel.

## Implementation and limits

Migration 0030 is additive. `circles_promotions_enabled` defaults false. Deploy migration and all compatible roles before enabling the flag/config. Reports read prepared snapshots only. Promotion financial/fulfillment changes drain in bounded batches through the existing 15-minute, single-connection collector under SQL500ms/lock50ms/run30s limits. Events use the existing best-effort buffer; financial promises remain durable. Currency and coverage boundaries are preserved. Settled referral ledger entries, not estimated floating FX, supply USDT accounting.

Admin reuses Gramly's existing Creator Dashboard/Data Table adaptations and rich editor. 21st search inspected 4 December; no new dependencies or paid generation. Existing licenses remain in /licenses/circles-21st.txt. Settings preserve drafts on errors, version conflicts prevent overwrites. Config audit reads only bounded primary-key windows from the existing admin audit.

## Verification checklist

- [x] Additive migration tested on isolated Unicode PostgreSQL; old rows/financial history preserved.
- [x] Initial full server suite: 701 passed, 197 skipped; no production traffic generated.
- [x] Additional direct checkout, stale quotes, cross-realm ownership, repeat gifts and external premium emoji tests.
- [x] Isolated ABBA load: 1000 samples/mode, p95 off 10.757ms / on 9.665ms, ratio0.8985, pool overflow0.
- [x] TypeScript, initial admin build, scoped 21st review0 findings.
- [x] 45 focused promotion/shared contracts passed; final UI build, TypeScript, lint and 21st review0 findings. Full CI remains a separate gate.
- [x] 27 Chrome/Firefox/WebKit layout cases at390/430/1440; no root overflow. Chrome error/draft and successful-save paths checked.
- [ ] Circles/shared CI green; other product CI is not a release gate for this change.
- [ ] Publish immutable role images, migrate, deploy disabled, verify replicas and source hashes.
- [ ] Enable promotion + notices only after readiness; preserve Stars/prices/payment settings.
- [ ] At least30 minutes of ordinary traffic observations; do not synthesize payments, gifts, paid views or Telegram messages.

Increasing revenue is a hypothesis; compare mature daily/weekly cohorts and view-pack displacement. Native user flow and actual purchase conversion require ordinary traffic after release.
