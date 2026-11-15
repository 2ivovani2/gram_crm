# GramlyPartners backend

Isolated FastAPI service with explicit public registration. Task88 includes content
bundles, durable allocation, SSO-only team administration, Crypto Pay
checkout and USDT payouts. Buyers can browse assigned bundles, purchase through
configured providers and retrieve verified purchases. Inactivity reminders have
persistent opt-out and are cancelled when stale or unavailable.
Crypto Pay defaults off until configuration and release checks pass; RUB remains a server-only mock.
New Stars checkout is removed; historical receipt/refund reconciliation is retained. View-credit packs,
a buyer wallet and reward tasks from the reference are not implemented in this
release; current prices buy complete bundles. Never label these missing flows ready.
No Hello settings, database singleton or financial models are imported.

## Run locally

Use a separate PostgreSQL database. Install `services/partners[dev]` and `ffmpeg`
(the image includes `ffprobe`). Configure only `PARTNERS_*` environment values:

- `DATABASE_URL`: asyncpg SQLAlchemy URL; pool defaults to 4, overflow is always 0.
- `TOKEN_ENCRYPTION_KEYS`: JSON object mapping versions to Fernet keys. Keep all
  versions needed to decrypt pending events and backups; never commit keys.
- `INTERFACE_BOT_TOKEN`, `INTERFACE_WEBHOOK_SECRET`, `INTERFACE_BOT_USERNAME`.
- `PILOT_OWNER_IDS`: JSON list of Telegram user IDs; empty means nobody can enter.
- `SUPER_ADMIN_TELEGRAM_ID`, `SUPER_ADMIN_SSO_USERNAME`: explicitly configured protected
  staff identity. Staff outside the owner allowlist can use Team, not owner APIs.
  SSO groups alone grant no Partners permission; staff bindings and capabilities are
  checked on every request. No first-login bootstrap is provided.
- `DEFAULT_LEDGER_MODE=test`: owner/admin display default; never changes a provider's
  trusted payment realm or converts existing test rows to real money.
- `PAYMENT_ENVIRONMENT=test`, `TELEGRAM_TEST_ENVIRONMENT=false`: Stars ingress is bound
  to the Telegram transport at durable admission. For Stars sandbox, explicitly use
  test transport and test-environment bot credentials. Never reuse live credentials
  in sandbox. Disabling new checkout does not stop processing existing receipts.
- `STARS_ENABLED=false`, `CRYPTO_PAY_ENABLED=false`: enable only after reviewed provider
  smoke tests, approved purchase terms and payment support are configured.
- `CRYPTO_PAY_API_TOKEN`, `CRYPTO_PAY_API_BASE_URL`: own Partners app; official testnet
  `https://testnet-pay.crypt.bot` or production `https://pay.crypt.bot`, matching the
  environment. Do not reuse Hello's keys. HMAC webhook path is `/webhooks/payments/crypto`.
- `PAYMENT_TERMS_URL`, `PAYMENT_SUPPORT_USERNAME`: customer terms and `/paysupport` contact.
  `PAYMENT_INVOICE_TTL_SECONDS=3600`, `PAYMENT_POLL_SECONDS=30` bound checkout lifetime.
- `LEGAL_DOCUMENTS_ENABLED=false`: set to true for the owner bot worker after the pages
  in `frontend/welcome/public/partners/` are publicly reachable. Enables the «Документы»
  screen, public `/help`, `/privacy` and `/terms`, and the @gramlysup support button.
- `MINI_APP_URL`, `PUBLIC_WEBHOOK_BASE_URL`: Partners HTTPS origin.
- `HELLO_REGISTRY_URL`, `HELLO_REGISTRY_SECRET`: authenticated ownership preflight.
- `HELLO_PRESSURE_URL`: internal Prometheus query endpoint for background throttling.
- `TRUSTED_PROXY_CIDRS`: JSON list of actual SSO proxy peer networks. No entries
  means all admin access is denied. Do not trust user-supplied forwarded addresses.
- `ADMIN_GROUPS`: JSON list of existing Hello administrator groups; defaults to
  `gramly-owners`, `authentik Admins`, `Business`, `Product`, `gramly-hello-admin`.
  Optional `ADMIN_GROUP` explicitly overrides that list with a single group.
- `ADMIN_ORIGIN`: defaults to `https://hello-admin.gramly.tech`.
- `ADMIN_PROXY_SECRET`: at least 32 characters, injected only by the authenticated
  hello-admin proxy as `X-Gramly-Partners-Admin-Secret`. Keep it in a separate
  secret, never frontend assets or the public Partners web deployment. Empty
  configuration fails closed even when the peer and SSO group are otherwise trusted.
- `S3_ENDPOINT_URL`, `S3_REGION_NAME`, `S3_BUCKET_NAME`, `S3_ACCESS_KEY_ID`,
  `S3_SECRET_ACCESS_KEY`: a dedicated bucket/credentials, never Hello's bucket.
- `REQUIRE_SYNCHRONOUS_COMMIT=true`: production gate for synchronous replication.

After provisioning the separate database:

```sh
cd services/partners
alembic upgrade head
python -m gramly_partners.main
# Another process, using the same Partners configuration:
python -m gramly_partners.worker
```

Run with proxy-header rewriting **disabled**. Admin API trusts Authentik identity
headers only from configured immediate peers; public routes must not expose the
admin API. Every admin write also requires the configured Origin, the
`X-Gramly-Admin-Request: 1` header, group membership and an Idempotency-Key.
Read and write admin requests both require the independent proxy secret.

API contracts are in `docs/gramlypartners-contract.md`. Money is represented as
USD decimal strings at the API boundary and integer cents in PostgreSQL. Mock
sales snapshot the program and revenue split; payouts reserve available funds
under an owner row lock. A database trigger makes the ledger append-only.

## Task88 operations

`docs/gramlypartners-task88-contract.md` describes the extended API. Team and SSO
admin use the same handlers, CSRF/proxy proof and per-action capability checks.
Published bundles have immutable ordered media; archive/delete revokes the current
publication. The initial/monthly cycle targets 15 distinct bundles per instance;
partial allocations remain durable deficits. Paused instances retain their stock
without receiving new allocations. Background allocation yields to Hello.

`create_order` is a server-only integration helper with an idempotency key and a
snapshot of the buyer, instance, bundle, price and revenue shares. New checkout is
Crypto Pay only. Use the existing Hello application as requested: prefix invoices
with `gramlypartners:<UUID>`, retain Hello's provider webhook and deploy its verified
prefix ACK before enabling Partners invoices. Partners polls only its own invoice
IDs; it must not take over the shared callback or copy provider credentials into web
assets or staging.

Payment receipts are committed before processing and separated by the trusted realm.
Verified payment records a sale, append-only ledger credit and purchase event in one
transaction. The buyer consumer grants access and queues the whole purchased bundle;
S3 delivery revalidates the buyer, current instance and publication. Historical Stars
receipts, valuation snapshots and refunds remain supported; no new Stars rate or
checkout is offered.

Net 75% goes to the owner; no second platform fee is taken on withdrawal. Minimum
real payout is 10 USD, reserved under a lock and approved by an operator. Crypto Pay
transfers must be explicitly enabled in the provider's application. Unknown transfer
results retain the reservation and reconcile by constant spend_id/getTransfers.
Disabling checkout stops new orders, not pending receipts, refunds or reconciliation.
Do not switch transport or credentials as a kill switch.

RUB mock is super-admin-only and never funds live balance. Test and live history
are displayed separately. Provider/receipt mismatches and excess payments remain
recorded for refund or operator reconciliation; never replay a raw webhook manually.
Configure terms and support before live use. Crypto checkout for Telegram digital
goods conflicts with Telegram's published Stars-only rules; the chosen integration
retains this platform-policy risk.

## Verification

Use an isolated database whose name includes `_test`; the suite refuses to
truncate anything else. `ffmpeg`/`ffprobe` exercise real MP4 validation. Object
storage is substituted in tests; no Telegram or payment provider is contacted.

```sh
PYTHONPATH=services/partners/src \
PARTNERS_TEST_DATABASE_URL=postgresql+asyncpg://test@127.0.0.1:5432/gramly_partners_test \
python -m pytest services/partners/tests -q --ignore=services/partners/tests/test_content.py --ignore=services/partners/tests/test_payments.py
python -m ruff check services/partners
```

Run `test_content.py` and `test_payments.py` in their own separate disposable
databases: their fixtures create/drop metadata. The latter additionally requires
`PARTNERS_PAYMENTS_TEST_DATABASE_URL`. CI creates these two databases explicitly.
`ops/partners/check_legacy_upgrade.py` checks 0002→0003 using only a newly created
local/CI `gramly_partners_migration_test`, and drops that database afterwards.

The initial migration seeds the closed-pilot `circles` program and FAQ. Its
downgrade intentionally refuses to delete financial history: roll back the
application image that understands the task88 schema, preserving financial data.
Do not roll back to a mock-only image after enabling real payments. Staging load, actual S3/Telegram and
backup recovery must pass before production enablement.

## Database maintenance and statistics

Workers remove technical history in indexed batches of at most1000, each in its own
transaction (2s SQL /100ms lock timeout): done Inbox receipts after180days, sent or
cancelled Outbox after30days, WebSession more than1day past expiry. Active, dead,
unknown and financial records are retained. Backlogs get another batch after1s;
empty queues are checked after60s. Cleanup yields to Hello and exposes progress.

Active diagnostics run separately from delivery. Historical dead/unknown counts use
one shared300s snapshot. Owner/admin aggregates use30s snapshots, one nonblocking
refresh slot across replicas and a2s whole-query budget; failures retain matching
old values with measurement time and a stale indicator. Different filters never
reuse a mismatching payload. Financial balance and payout validation remain fresh.
Client connections force custom PostgreSQL plans, preserving partial-index choices.
`ops/partners/check_queue_plans.py` is a guarded finite local rehearsal, not a
production-capacity benchmark.

Migrations0004–0008 add buyer access, reminder deduplication, maintenance indexes,
report snapshots and conditional replacement of untouched test-only seed text.
Rollback uses compatible images; financial/access history is never downgraded away.

## «Кружочки»

1. On an isolated database, apply Alembic revision `0009`. Configure a separate Telegram
   test identity and Crypto Pay testnet through the deployment secret store
   (`PARTNERS_PAYMENT_ENVIRONMENT=test`, `PARTNERS_TELEGRAM_TEST_ENVIRONMENT=true`,
   `PARTNERS_CRYPTO_PAY_API_BASE_URL=https://testnet-pay.crypt.bot`). Set the configured
   bot username, payment terms URL and purchase support contact.
2. Enable `PARTNERS_CIRCLES_ENABLED` and exercise an admin MP4 upload, published author and
   package, testnet invoice, paid credit and Telegram video note. Check a repeated invoice
   event and video open, author reveal, task reward, the profile notification toggle and
   old buyer access. Trial
   purchases stay separate from live purchase totals. The five view packs start as drafts.
3. Before the live cutover, check the open orders, payouts and grants in the admin purchase
   archive. Apply `0009` before starting the new image. For catalogue preparation, use
   `PARTNERS_CIRCLES_ADMIN_ENABLED=true`. Publish only reviewed content and priced packs.
4. Publish the storefront privacy and terms pages under `/partners/circles/` before updating
   the bot. Start storefront mode with `PARTNERS_CIRCLES_CHECKOUT_ENABLED=false`. With the existing
   bot token and its current username, apply the profile through
   `python -m gramly_partners.webhook_admin --apply --avatar /app/assets/circles-avatar.png`.
   Register `circles-play.tgs` and `circles-new.tgs` in Telegram and configure
   `PARTNERS_CIRCLES_STICKER_FILE_ID` and `PARTNERS_CIRCLES_DIGEST_STICKER_FILE_ID`.
   Verify the profile, menu, delivery and history before enabling checkout and Crypto Pay.
5. To suspend sales, turn `PARTNERS_CIRCLES_CHECKOUT_ENABLED` off and keep the worker and
   provider reconciliation running. Previously issued buyer rights, refunds and payouts
   stay in the existing ledger. The migration retains history and has no destructive downgrade.


### Direct purchases

- Run the isolated database suite and the existing migration rehearsal through revision
  0010. Exercise both payment flows in Crypto Pay testnet, then verify an actual
  Telegram photo card, its replacement and access from purchase history.
- Apply 0010 before starting new API or worker images. Publish and check both static
  documents first. Start the API and worker with direct sales, direct checkout and
  reactivation disabled. Verify legacy payment reconciliation and readiness.
- Enable PARTNERS_CIRCLES_DIRECT_SALES for the new catalogue and three trial views.
  Reconcile the bot command list. Enable PARTNERS_CIRCLES_DIRECT_CHECKOUT_ENABLED only
  after verifying the test purchase and approved commercial configuration.
- Enable PARTNERS_CIRCLES_REACTIVATION_ENABLED separately. Configure the text and
  cadence in Hello-admin and explicitly enable the campaign there. Trial browsing,
  paid access, and payment settlement do not depend on reactivation.
- To pause new sales, disable PARTNERS_CIRCLES_DIRECT_CHECKOUT_ENABLED. Keep direct
  sales enabled so purchase history and already granted access remain visible.
  Keep reconciliation running. Reverting the schema would remove purchased rights.
