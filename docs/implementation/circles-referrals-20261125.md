# Circles referrals · 25 November 2026

## Contract

One immutable inviter from first start, one level. Payments confirmed after the configured UTC launch epoch create durable obligations in the purchase transaction, independently of optional analytics. Gifts and manual grants never create commission. All native payment currencies stay immutable. USDT is integer micro-units; 65% is rounded down and Gramly receives the exact remainder. No inviter means 100% Gramly. RUB/USD use fresh Crypto Pay USDT cross rates at valuation; missing rates leave a durable valuation task. Stars use a snapshotted, versioned 0.013 USD reward rate. Holds are 7 days, 21 for Stars. No historic payment backfill.

## Payout workflow

USDT TRC20, chosen amount worth at least 1500 RUB at request acceptance, snapshot fresh up to 5 minutes. Gramly pays the network fee. Address is Base58Check validated and encrypted with the existing keyring. One active request and atomic wallet reserve. requested -> processing -> paid, requested -> rejected, processing -> review; review can become paid or be released only after an explicit SSO confirmation that no external transfer exists and an audit reason. Wallet and payout locks, revision guards, idempotent action receipts and unique transaction hashes guard repeats. Manual confirmation is not blockchain verification.

Refunds append proportional cumulative reversals; no unrelated view/access debit. Requested payouts affected by a refund cancel and release; processing ones stay reserved for review. Already paid reversals become debt covered by future earnings, never someone else’s liability. Financial notices use the existing bot-scoped outbox; unknown delivery outcomes are not replayed. Operator capability binds only to a freshly verified permanent Telegram ID, never username alone.

Each positively valued referral payment also enqueues one financial notification to its inviter in the same transaction as the commission. It shows the native base amount, exact 65% USDT earning, Moscow availability time and the durable cabinet button, without the buyer's profile or closed purchase content. Unknown FX delays the notification instead of inventing an amount; retries and two replicas cannot enqueue it twice. Reminder opt-out does not suppress financial receipts. A fully refunded payment valued only afterwards sends no misleading positive earning notice.

## UI owners

Bot: circles_screen, existing verified emoji catalogue and Unicode fallback; receipts stay separate. Admin: existing Lumen Button, native selects/inputs, Confirm, useMutation/useResource, AdminSectionPanel/MetricCard/Segmented and current 21st-adapted ChartContainer/Recharts. No new dependency or generated component. Palette and fonts unchanged. Operational lists use bounded server paging, URL state and independent loading/error/empty/retry states. Financial actions are pessimistic and preserve draft on errors.

## Collection and release

Every ledger entry appends the existing durable finance journal. The existing 15-minute collector consumes at most its normal 100 changes, marks entries reported transactionally and updates indexed daily/all-time aggregates. No page-triggered aggregation or operational history scans. Existing one connection, 500ms statement/50ms lock/30s run bounds and Hello overload gate remain. Referral money is never written by the lossy behavior buffer. Financial maturations use the separate bounded worker task sharing the existing pool, at most 20 obligations per 10 seconds; rate refresh at most once per minute per replica and never in user transactions.

New admin endpoints: GET /circles/referrals, /circles/referrals/entries, /circles/referral-payouts, /circles/referral-payouts/{id}; POST /circles/referral-payouts/{id}/actions. analytics.view reads; payouts.manage required for private destination detail and mutation, with existing trusted SSO/origin guards. GET /circles/analytics/referrals reads only prepared 7/30/90-day snapshots. Seven-day payer conversion uses mature observed recruitment cohorts; pre-program invitations are excluded from its denominator. Amounts in native currencies remain separate from USDT valuation, unknown merchant fees are not zero-cost proof, and retained share is not net profit.

Apply additive 0021 migration, release compatible API/worker/collector with referrals disabled, then admin. Verify both replicas and source hashes, fresh rates and designated operator start/getChat identity before activation. Disabling new referral obligations keeps pending valuations, maturations, payouts and corrections operable. Preserve all ledger/unknown/retention/backups. No real payment or payout smoke tests. Follow ordinary traffic for at least 30 minutes; first cohort results require time to mature.

## Validation checklist

- [x] Exact arithmetic and USDT/RUB/USD/Stars valuation, missing rates and hold periods.
- [x] Immutable inviter, original trials and no pre-launch backfill.
- [x] Concurrent reservation, duplicate obligations, cumulative refunds and post-payout debt.
- [x] Manual payout/return/review state transitions and incremental report idempotency.
- [x] Core API/runtime: 460 passed, 1 opt-in skip; isolated legacy protocols: 202 passed; final referral/worker pipeline: 38 passed. Real SSO routing/origin/idempotency tested. Local build, strict TypeScript and Ruff passed.
- [x] CLI browser: financial draft and 409 error retained inside confirmation; Escape and unsaved-navigation protection; no page overflow at 390/430/1440 px for payouts and dashboard.
- [x] Identical isolated analytics load, 1000 actions per mode: p95 5.839 -> 5.971 ms (1.0225 ratio); with referrals enabled: 5.307 -> 5.763 ms (1.0860 ratio), both below 1.10. Main pool4/no overflow, writer/collector one connection each; no real Telegram network. The first pre-optimization run was 1.1056 and failed unchanged gate.
- [ ] Exact revision CI, additive migration and source-verified release.
- [ ] Operator enrollment, activation and 30-minute ordinary observation.
