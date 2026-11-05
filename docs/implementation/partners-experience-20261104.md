# Partners experience and shared service performance

This change starts at the verified production-equivalent `2fc165e3` checkout. It preserves the neighbouring unpublished Hello H1/media work. Hello and Partners have equal business priority; the old CRM application is unchanged.

## Flow map

| Entry and action | API / durable handler | Expected result |
|---|---|---|
| Owner `/start`, menu | owner webhook → owner lane → renderOwnerScreen | One confirmed text anchor; retire the previous anchor only after acknowledgement |
| Program, connect, cancel | `/api/v1/programs`, revision-bound owner callbacks | Available program; current form only; processed input is deleted |
| Token accepted | owner → onboarding lane → configure event | Immediate received/checking screen, then a request-correlated verified connection result |
| Old buttons / late A while connecting B | UI revision / onboarding request ID | Preserve the newer screen and its controls |
| FAQ / long program | owner section_pages / `/api/v1/faq` | Pages inside the existing screen |
| Subscription / explicit recheck | `/api/v1/required-channel[/check]`, same native gate | Same channel as Hello; 60s positive cache, 15min error grace; latest check wins |
| Hello / View / cabinet | ordinary URL buttons / Mini App button | Correct Telegram product; Partners cabinet retains Mini App behavior |
| Bots pause/resume/switch/detach | owner/admin actions → shared apply_bot_action | Owner isolation, revision409, durable lifecycle operation |
| Dashboard / sales / payouts | owner APIs with required-channel check | Separate live/test ledgers and exact decimal amounts |
| New payout / accepted payment | gated new request / existing durable payment worker | Existing accepted money/content/payout events continue independently of owner subscription |
| Admin entry | verified Hello-admin SSO proxy | Equal regular capabilities; Telegram owner sessions remain unprivileged |
| Staff / mock sales | removed member routes / protected mock predicate | Members404; historical rows/audit retained; mock UI hidden and restricted |
| Lists, filters, page, detail | server filters + URL state | Search across every page; correct count, Moscow inclusive dates, Back/reload/direct link |
| Catalog media | short receipt check → idempotent S3 → canonical mutate | No open DB transaction over S3; stable retry, immutable accepted media, safe unknown result |
| Mini App return / visibility / mutation | authoritative resource refresh | Fresh state; polling only for bounded transitional states |

## Performance changes

Owner, reply, operation, required media and payment lanes are bounded independently. Owner/reply have reserved HTTP capacity. Optional work yields to critical queues of either product. Claims and finalization are short; external Telegram/S3 work does not retain a database transaction. Lease fencing, per-chat FIFO and unknown-send handling remain mandatory.

Hello-admin owner aggregates use8SQL for25owners. Partners bot summaries use4SQL for25bots; catalog media uses3SQL for25items. Neither change modifies financial arithmetic or stored data.

The shared dashboard separates webhook, first owner response, completion, urgent delivery, queues, external operations, DB and memory. Targets are original rolling5m webhook p99 strictly below250ms; ordinary first owner response p95≤2s/p99≤5s; urgent delivery p95≤5s/p99≤15s. Telegram timeouts/429 remain visible and retries remain inside end-to-end delay. Missing samples are unknown.

The public landing has three real-product demonstrations, existing Cubigator artwork and all14lessons. Existing Lumen and project-owned21st adaptations are reused. No additional UI runtime or WebSocket was added.

## Release and limits

Publish only the exact checked commit after CI. Hello runtime capsules copy only each role’s reviewed modules onto that role’s independently verified immutable base. API and urgent delivery retain the completed urgent captcha release; owner and notifications preserve their separate bases. Source/ABI compatibility and every inherited package path must be verified before building. Unpublished neighbouring media/H1 changes are excluded. Roll out observability, backend/auth/owner behavior, then interfaces and reviewed resource changes. Capture immutable old/new digests and source hashes; do not migrate or replay unknown financial operations.

Use ordinary traffic for at least24hours after release. Local mocks are not native Telegram/SSO/payment proof. Full webhook recovery still requires the calibrated original120estimates plus independently fresh ingress proof and the existing policy. No load benchmark, new paid node, staging start or real test payment/payout is part of this release.

Memory evidence is separate: a fixed delivery cohort grew resident memory, but causal attribution is unproven; PostgreSQL reached a high working-set peak without observed OOM. New process cohorts and short-lived View jobs lack full history. Retention controllers, WAL/backups, PVCs, financial history and dead/unknown operations are preserved. Cleanup is limited to proven unused task artifacts and caches; a Docker reclaimable estimate is not deletion authority.
