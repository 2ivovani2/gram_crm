# Circles conversion update · 30 November 2026

The existing trial offer prioritises view packs, and the shared method list puts SBP first. One trial remains a one-minute delivery, never permanent ownership. Opened paid-view clips are available in «Мои кружки»; order history stays in «Мои покупки».

`PARTNERS_CIRCLES_CONVERSION_ENABLED` defaults to false. Apply additive migration 0024 before starting new code, deploy API/worker/collector/web, then update existing Stars view-pack prices with `ops/partners/apply_conversion_prices.py --apply` and enable the flag. The tool defaults to a read-only preview and requires all four published packs; it changes no invoices or other prices. Approved prices: 10→7, 20→13, 100→65, 1000→600 Stars.

The existing bounded collector persists a Decimal trial quality score `(likes+2)/(likes+dislikes+4)`, reaction count and versioned snapshot. Selection uses indexed order by descending quality, descending evidence and ascending clip ID. Category/author, publication and prior-access checks remain runtime guards. Legacy ranking remains a fallback until a complete new score snapshot exists.

Idle marketing uses a customer row lock and atomic outbox/reservation commit. Thirty minutes after last activity, at most one reservation within a rolling 24 hours is allowed. Legacy daily and unversioned queued marketing are rejected at delivery after activation. New activity, opt-out, transport activation, delivery block, reservation identity and target eligibility are checked before send. Unknown transport results consume the reservation. Financial/referral messages use separate existing paths. A stale backlog does not get backfilled.

The existing analytics activation response gains optional `conversion_v2`: version, first observed tracking time, mature 24h/168h cohorts, immature counts, independent action counts, all-path purchase/repeat-purchase ratios and net paid nominal per new account in separate currencies. Creation emits a version marker only for new accounts. Trial view-pack and bundle CTAs are separate; current trial reaction actions have distinct kinds. No historical events are invented. The old report fields and API permission remain compatible.

Presentation reuses the existing AdminSectionPanel, AdminMetricCard, Empty, Russian number formatting and coverage gate. No new design tokens or dependencies. 21st search was inspected; existing project components are the smaller complete solution. 21st review reports no changed-file findings. The full Premium audit reports a pre-existing textarea ownership finding in the unchanged referrals screen; it is outside this patch.

Verification and release evidence: output/circles-conversion-20261130/checklist.md and release-proof.json when released. No real payments, grants, paid views or device playback are used as synthetic production checks. Before/after cohorts cannot establish causation for each simultaneous change.
