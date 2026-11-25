# cisPay / BigPay24 — checklist

Base: Forgejo main `0f39e03f50b67f3c56c94fd6b601331f07ef25dc`.
No production application/schema changes or real payments have been made.

- [x] Read public provider schemas; confirm currencies, signatures, fees and unknown-create limitations.
- [x] Confirm separate product ledgers, customer-paid fees and seven-hour preference with fallback.
- [x] Shared provider clients, routing, immutable quotes and tests.
- [x] Compatible database migrations and durable processing in both services.
- [x] Hello subscription/wallet menus and Circles purchase menus.
- [x] Remove manual SBP checkout; retain support and admin grants.
- [x] Extend bounded Circles financial snapshots and analytics UI.
- [x] Local API/runtime/browser checks.
- [ ] Green CI for the exact release revision.
- [x] BigPay sandbox checks; cisPay has no sandbox available for this account.
- [ ] Verify production baseline; release disabled; verify replicas; enable verified methods.
- [ ] Observe ordinary traffic for at least 30 minutes.

Secrets must not be committed. Provider contracts: https://api.cispay.app/openapi.json and
https://bigpay24.com/docs (Swagger schema in `/docs/swagger-ui-init.js`).
All new provider descriptions: «Пополнение баланса Gramly». Product/purpose remain accurate internally.
No common wallet, payout integration, new recurring charges or historical financial rewrites.

## Implementation and release controls

Shared package `gramly-gateways` is installed together with each service. Independent
checkout, signed-hint and verified-event tables live in each product database.
Authenticated payment evidence commits before fulfillment; the next leased tick
applies the existing product grant atomically and only once. Ambiguous creation
never switches provider or creates another BigPay invoice. Existing known invoices
continue verification when new checkouts are disabled. Native expiry/retention does
not touch hosted records. Refunds never create a negative views balance.

Runtime settings use the existing `WELCOME_` / `PARTNERS_` prefixes:
`GATEWAYS_ENABLED`, `GATEWAY_TEST`, `GATEWAY_METHODS` (JSON list),
`GATEWAY_ROTATION_EPOCH` (same fixed aware UTC time in both services),
`GATEWAY_CISPAY_SHOP_ID`, `GATEWAY_CISPAY_API_KEY`, `GATEWAY_BIGPAY_API_KEY`,
`GATEWAY_RELAY_SECRET`. Hello also sets `GATEWAY_RELAY_URL` to the internal
Partners receiver. Keys belong only in runtime secrets. Production uses the live
BigPay key and `GATEWAY_TEST=false`; test keys are never installed into live bots.

The public cisPay webhook is `/api/v1/payments/cispay/webhook` on Hello. It
checks the original-body HMAC, shop and environment, then persists only a sanitized
hint. Circles hints are relayed durably with a separate shared HMAC secret. Hints
only wake authenticated status polling; their amount/status never grant access.
BigPay has no invented webhook signature: only authenticated `COMPLETED` grants.

Customer-paid fees are checked before invoice creation. On 25 November the cisPay
store API confirmed active SBP (6%) and crypto (2%), both with 100% customer share,
after saving the setting in its merchant UI. Russian cards remain inactive and
must stay excluded from enabled methods until the merchant enables them.

BigPay sandbox: SBP base 50 RUB became 54 RUB after rail binding; Stripe base
5 USD became 6 USD. Both reached `COMPLETED` with the test API. Stripe's sandbox
returned a non-navigable placeholder instead of a usable checkout URL; the live
URL allowlist remains strict. Live Stripe checkout and real customer fulfillment
are not proven by these sandbox results. No live invoice/payment was created.

## Verification so far

- Final added migration chains applied on fresh local UTF-8 databases.
- Shared SDK/HMAC contracts: 31 passed; targeted Circles gateway + shared checks: 40 passed.
- Targeted Hello billing/wallet/admin/owner/gateway regressions: 82 passed.
- Final broad runs: Circles core 362 passed, one opt-in load check skipped;
  Hello 1216 passed, one opt-in check skipped. The subsequent late-hint and production
  owner-detail compatibility checks passed with 31 targeted API/gateway regressions.
  CI is still pending.
- Strict Welcome mypy: 239 source/test files passed. Ruff passed before final additions;
  final lint rerun pending. Welcome build and TypeScript passed.
- Chromium analytics: 12 passed, including 390/430/1440 widths, currency isolation,
  URL filters/reload, missing snapshots, errors/retry, partial coverage and hidden-tab polling.
- Frontend-design-premium strict static audit: no findings. Real device/payment/native
  Telegram rendering and 30-minute production observation remain unverified.

Analytics reads ready snapshots only. It counts the creation cohort in Moscow days;
unsettled conversion, missing fee/merchant facts and quantiles below 20 observations
remain unknown. Manual grants are not revenue. RUB, USD and Stars stay separate.
The incremental collector retains its existing SQL/connection/time limits.

Both ready replicas of each affected role were checked for installed source hashes.
Role-specific older modules are expected; unchanged runtime files must remain inherited.
The API's existing owner-detail usage/paid-total fields were absent from main and are
preserved in this branch with a regression assertion. No other unrelated source is
to be replaced during a role-specific release.

First PR279 CI attempt stopped before tests: new Python cache validation rejected
the runner's shared writable `/root/.cache`. Each Python job now creates a private
temporary XDG/pip cache before setup-python; shared permissions are not relaxed.
The separately isolated legacy content suite also exposed a fixture clock mismatch:
it scheduled work at the real date but drained at a fixed November20 clock. The
fixture now freezes both operations consistently; all18 cases pass. Production
content allocation code is unchanged.

The next CI run exposed another real-time test dependency: the one-second
per-chat limit elapsed while the slow runner prepared its fixture. Both the
worker clock and queued timestamp are now fixed; all13 media-cache tests pass.
CI installs the shared package as a normal typed wheel so mypy can resolve it.
New aiogram versions return BotFullInfo from getMe; the connection flow normalizes
the four existing identity fields to User for its unchanged repository contract.
All15 owner connection tests pass, including the normalized identity assertion.
Final Ruff and whitespace checks pass. Production rollout remains gated on CI.

Owner actions hold an outer transaction even when a helper closes its own session.
Hosted-price FX now comes only from an in-process snapshot refreshed by a separate
owner-worker coroutine every60 seconds; rates older than120 seconds fail closed.
Neither tariff rendering nor quote creation calls the exchange-rate API. USDT/USD
is still taken from the provider, never assumed equal. Six cache/quote tests and
the six gateway financial regressions pass; strict mypy covers241 files. The
refresher adds no SQL connections or tables and remains idle while gateways are off.

An isolated PostgreSQL plan check with20,000 synthetic fulfilled payments found
the idle queue scanning all20,000 historical rows (444 shared blocks,2.889ms).
The queue index now contains only active/unapplied operations and orders by
environment,due time,ID: the same check read2 blocks with no historical rows
(0.007ms). This is a synthetic plan comparison, not a production latency claim.
The original additive migration creates this index with the new empty tables;
no production history is reindexed. A schema regression keeps its predicate in
sync with the worker's active states, retaining paid-but-unapplied recovery.

CI completed the application/financial suites, then caught a manifest-rendering
regression: the new Welcome billing egress rule retained its production name in
staging output. The renderer now gives it the same staging suffix as its existing
shared-namespace rules. This is an offline rendering correction; staging stays off.

Fault-path financial verification found that a paid checkout under fulfillment
review was omitted from money totals. Facts now retain product status separately
from authenticated payment status. A bounded primary-key read of at most two
immutable events supplies payment/refund evidence and service confirmation time.
Financial changes are queued with new evidence, never on unchanged pending polls.
A refund product correction runs inside a savepoint, so a business rejection rolls
back its partial effects while the verified refund and review marker still commit.
Legacy facts without a service-confirmation timestamp keep that latency unknown;
period reports with missing payment timestamps are partial. The admin caption
explains that paid purchases can still require fulfillment review.

Latest fault-path checks:27 targeted cash/analytics tests and44 shared/Hello/FX
tests passed; the preceding full Circles core run passed368 tests with one opt-in
load check skipped. The fresh legacy upgrade preserved old finances, media and
immutable journal protection. Strict mypy covered241 files, Ruff passed, Welcome
build/TypeScript passed, and all12 Chromium analytics checks passed again.

All seven application/browser/infrastructure/security checks passed on92b4d5d.
The final image job exhausted Node's default heap at about384MiB during the
Welcome Vite build. The Docker build step now gives Node a512MiB heap within
the existing CI proxy's768MiB/0.5CPU limit. A classic container build with those
exact limits and the CI loopback-only API alias passed, including nginx-t.
No running-service resources changed. The final source revision must still
pass all required CI checks before any application rollout or migration.
