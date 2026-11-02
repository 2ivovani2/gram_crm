# GramlyPartners backend

Isolated, allowlisted pilot. All sales, ledger entries and payouts are test-only;
the database rejects real-money rows. Buyer checkout/content delivery are not
implemented by this release. No Hello settings, database singleton or financial
models are imported.

## Run locally

Use a separate PostgreSQL database. Install `services/partners[dev]` and `ffmpeg`
(the image includes `ffprobe`). Configure only `PARTNERS_*` environment values:

- `DATABASE_URL`: asyncpg SQLAlchemy URL; pool defaults to 4, overflow is always 0.
- `TOKEN_ENCRYPTION_KEYS`: JSON object mapping versions to Fernet keys. Keep all
  versions needed to decrypt pending events and backups; never commit keys.
- `INTERFACE_BOT_TOKEN`, `INTERFACE_WEBHOOK_SECRET`, `INTERFACE_BOT_USERNAME`.
- `PILOT_OWNER_IDS`: JSON list of Telegram user IDs; empty means nobody can enter.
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

## Verification

Use an isolated database whose name includes `_test`; the suite refuses to
truncate anything else. `ffmpeg`/`ffprobe` exercise real MP4 validation. Object
storage is substituted in tests; no Telegram or payment provider is contacted.

```sh
PYTHONPATH=services/partners/src \
PARTNERS_TEST_DATABASE_URL=postgresql+asyncpg://test@127.0.0.1:5432/gramly_partners_test \
python -m pytest services/partners/tests -q
python -m ruff check services/partners
```

The initial migration seeds the closed-pilot `circles` program and FAQ. Its
downgrade intentionally refuses to delete financial history: roll back the
application image, preserving the schema. Staging load, actual S3/Telegram and
backup recovery must pass before production enablement.
