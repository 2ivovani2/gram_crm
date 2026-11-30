# Gramly UX contract

## Navigation

- Mini App primary navigation is **Главная, Приветствие, База, Рассылки, Ещё**.
- Главная shows one next step: connect a bot, connect a channel, create a greeting or review the running result.
- Secondary destinations live under Ещё. Deep links may open the relevant secondary destination directly.
- Owner bot is a compact command centre: open Gramly, bots, video learning, subscription, support and the public site.

## State and feedback

- Every asynchronous region has loading, empty, error and retry states. Existing content remains usable when optional analytics fails.
- Draft editors always expose saved, saving, unsaved and conflict states. A `409` preserves local edits and offers a reload of the server revision.
- Destructive or ownership-changing actions show their concrete impact before confirmation and create a security audit event.
- User messages sent to owner-bot input states are deleted after success and after recoverable errors when the original message is not needed for retry.

## Compatibility

- Chain content has one shared draft per welcome/farewell flow. Both bot and Mini App compare its revision before applying staged edits. Legacy mutation APIs require `If-Match` or `expected_revision`; stale writes return 409.
- Returning to the Mini App refreshes a clean editor. If local edits exist, a server revision change shows the existing conflict/reload state and preserves input. Publication checks the revision shown in its confirmation.

- Existing Telegram entities, media, keyboards and unknown payload fields survive read-edit-save cycles.
- Legacy help, tips and Telegraph onboarding are hidden and no longer scheduled. Their stored rows remain untouched during the compatibility release.
- Video learning and support remain available in owner bot, Mini App, admin and the public landing.

## Channel approval

- Approval is configured per channel under **Ещё → Боты и каналы → Приём заявок**; no global switch is shown.
- New channels start with manual approval. Enabling defaults to new requests; including manual backlog is explicit.
- Delay starts at the original Telegram request timestamp. Changing it affects future requests; scheduled requests retain their snapshot.
- Disabling cancels only unstarted approval operations in that channel, preserving greetings and the saved delay.
- Missing invite rights prevents enabling; rights can be checked again. Revision conflicts preserve input and offer a reload.

## Admin visibility and billing

- All authenticated Hello administrators can view View account status. Session uploads,
  account changes and alert-recipient changes remain limited to View operators.
- The View API returns `can_manage`; the UI hides unavailable mutation controls.
  Loading or access errors never imply the account pool is empty.
- **Оплаты и инвойсы** is the payment ledger; **Настройки тарифов** configures pricing
  and links to paid invoices. A failed ledger request preserves existing rows and
  shows an error with retry instead of an empty financial history.
- Hosted checkout follows method → tariff/amount → immutable invoice. External copy and
  separate internal product ledgers follow `docs/implementation/payment-gateways-20261125.md`.
  Circles payment analytics reuses `AdminSectionPanel`, the native filter selects and
  the existing scrollable table. Provider/method filters stay in the URL; they only
  filter prepared snapshots. Missing fee, merchant receipt or coverage remains unknown,
  and RUB, USD and Stars are never combined into one total.

## Shared welcome advertising

- Hello-admin advertising reuses the template message editor: one logical message, at most three files, URL buttons and Telegram entities.
- One library message is selected independently of the global toggle. The toggle applies to Free and Business and starts disabled.
- New welcome deliveries snapshot the selected message and links. Edits, selection changes and disabling do not change queued operations.
- Advertising is hidden from customer previews and follows only successful client welcome operations. Its failure does not make the client greeting unsuccessful.
- Each creative stores a 0–180 day delay, snapshotted with the message and started after the final successful client send. Album buttons accompany a following text message without detaching media.
- Statistics describe deliveries and tracked button transitions, never reads. Editor conflicts preserve local changes.
- The global send switch remains visible above both library and editor. Create/edit opens a focused editor; successful save returns to the library without selecting or enabling the message. Back uses the existing unsaved-change dialog.

### Canonical UI Map — advertising and template editing

| Capability | Canonical owner | Source of truth | Allowed variants | Verification |
|---|---|---|---|---|
| Form | `ChainComposer`, `RichEditor`, `DelayField` and shared media/keyboard controls | Existing template editor | chain / advertising (one logical message with up to three files, delay after welcome) | welcome-admin-advertising.spec.js, welcome-admin-catalog.spec.js |
| Select/Listbox | Native HTML select | Existing template and keyboard editors | statistics period / keyboard action | browser keyboard and editor tests |
| CRUD | `adminApi`, revision checks and `ExitDialog` | Admin template workflow and API contracts | create / edit / conflict / leave | welcome-admin-advertising.spec.js and PostgreSQL conflict tests |
| Date | Native date/datetime-local input | Current scheduling API timezone contract | Platform calendar and geometry | Audience/admin keyboard and narrow tests |
| Scrollbar | Application styles.css and scoped marketing baseline | DESIGN.md runtime tokens | Global inherited base and stable table overflow | Computed-style browser checks |
| Toast | Existing app status and inline live regions | Current request state owners | success / error / stale / retry | Editor/audience/admin failure-path tests |

## Product overview

- Hello and View have separate snapshots, users and usage. A viewer never triggers analytics SQL.
- Product periods are 7/30/90 days with Minsk calendar boundaries. Technical history is 24h/7d.
- Failed refresh keeps the previous product and period visibly labelled. Missing data is not zero.
- View analysis history starts with instrumentation; worker retries do not create new requests.
- Dashboard charts expose labelled axes, keyboard values and a data table.

## Business periods and private service

- The existing subscription page owns period choice (30/90/180/360 days), fixed server prices and savings. Only monthly Stars auto-renews; longer periods are one-off and cancel the previous monthly renewal after verified payment.
- Business+ is an independent $15 / 7 day service, including all Business capabilities and full setup of the welcome bot and welcome chain by the manager. Crypto Pay renewal is manual; cancel stops notices and retains paid access. The same Business capabilities apply while either paid period is active.
- Invoices owns the Business+ tab, with server pagination and notification history. Failed reads retain previous rows; manager notification failures do not mean a failed payment.
- Native buttons/selects and current Lumen cards keep keyboard focus, existing themes and responsive layouts. Verified by welcome-subscriptions.spec.js on 390/1440 px and private_subscription_smoke.py against fake providers.

## Visual refresh contract

- Presentation changes preserve existing actions, draft guards, revisions, subscriptions and advertising dependencies.
- Public pricing is a safe projection of `/plans`, cached across replicas for five minutes. Cache failure never causes visitor-driven API fan-out; show the Telegram price fallback. Landing Business uses the requested $5 monthly presentation and the existing period discounts; final checkout amounts are confirmed in Telegram; Business+ is exactly $15 per seven days. Invoice currencies stay unchanged.
- Decorative landing motion pauses off screen and in hidden tabs; reduced motion leaves immediately readable static content.
- Admin and Mini App styles remain scoped. Loading, missing measurements, zero and stale data remain distinct; chart values are available by keyboard and in a table.
- Mini App initial theme and live changes follow Telegram; editor and Telegram chrome use the same palette.
- Owner subscription controls show a short term and server price. Detailed amount, discount and renewal terms are disclosed for the selected frozen purchase before payment.

## Explicit channel connections

- Connecting starts from a specific owned bot in owner bot or its Mini App card. Telegram's native channel picker returns exact IDs; multiple selections end with one confirmation of the exact list.
- Channel membership events never grant connection permission. Disconnect preserves history and cannot be undone by participant updates.
- Existing active connections are retained during migration; existing inactive connections stay disconnected. Customers can review and disconnect individual connections from the bot card.
- Source: `channel_connections.py`, migration `0057_explicit_channels`, and `test_explicit_channel_connections.py`. Native Telegram selection uses the existing durable owner action/reply workflow; confirmation and cancellation keep current screen signing and actor isolation.

## USDT balance and renewals

- Owner bot exposes **Баланс · USDT**, separate from the referral balance in RUB. Top-ups start at 3 USDT, use exact two-decimal amounts and the existing Crypto Pay integration.
- History preserves pending, succeeded and failed operations with type filters and pagination. Confirmed journal entries and consent records are permanent; corrections append compensating entries.
- A purchase displays a server quote valid for 15 minutes and the renewal terms before confirmation. Debit and order are atomic; activation is idempotent. An accepted debit whose activation fails becomes an administrator review task and is never charged again.
- Wallet subscriptions default to renewal enabled on explicit purchase confirmation. First attempt is due at period end, retries are hourly, and the original deadline is period end plus 72 hours. Disabling preserves paid access and stops future attempts. An old consent replay cannot undo a later cancellation.
- Bot and Mini App show the same renewal setting. Other payment methods and administrator subscription changes cancel the previous wallet schedule. Business+ keeps its existing manager workflow.
- Elevated owner/Authentik administrators may adjust the wallet only after entering a reason and confirming the amount. A changed balance requires renewed confirmation. Internal compensation also reverses the original paid payment and referral commission; it does not send an external transfer or silently change paid access.

## Canonical UI Map — refreshed product surfaces

| Capability | Canonical owner | Source of truth | Allowed variants | Verification |
|---|---|---|---|---|
| Select/Listbox | Native HTML select | Existing editor and billing controls | OS-owned popup; labels and selected values follow Russian product copy | Welcome browser regression suites and open-popup keyboard checks |
| Date | Native HTML date/datetime-local input | Existing scheduling and admin filters | Platform-owned calendar and geometry; serialized values retain current API timezone contract | Audience/admin narrow and keyboard checks |
| Form | Lumen fields and existing submit handlers | API validation and inline messages | save / filter / financial review, all preserving entered data | Catalog, wallet and channel-approval tests |
| Scrollbar | Application styles.css / scoped marketing baseline | DESIGN.md runtime tokens | inherited base, stable table overflow | Desktop/mobile computed-style checks |
| Toast | Existing app status and inline live regions | Existing request state owners | success / error / stale / retry | Editor, audience and admin failure-path tests |
| CRUD | Existing API clients, revisions and ExitDialog | Domain contracts and shared draft revision checks | save / cancel / confirm / conflict / retry | Welcome browser regression suite |

The shared ExitDialog has a two-action confirmation variant as well as the existing unsaved-edit variant. Both focus the safe action first, contain keyboard focus, respect pending state and restore the trigger on close. Financial confirmation retains server validation, reason, amount and balance-revision checks. The native select/calendar choice preserves the established product behavior; the application does not claim to style the platform popup.

## Retired staging

Staging is not an active product contour. Its workloads default to zero, schedules stay suspended, KEDA is paused, and no HPA or shared production S3 credentials remain. A production-only release verifies this live retirement state instead of provisioning a new staging subscription. Data and encrypted historical records remain preserved. Reactivation requires a deliberate operator decision and separate storage credentials.


## Taskboard editor completion · 26 October 2026

- Business and Business+ allow 20 messages in welcome and farewell chains; Free allows 5. File limits remain 10/5. Downgrade preserves saved content and limits only newly scheduled delivery snapshots.
- A chain-wide Telegram button style is stored per version and overrides each button, including newly added buttons, in preview and delivery. Individual styles remain stored and become editable again when the common style is disabled.
- A Telegram preview stays visible after its own control response. Only the next accepted user action retires its messages; cleanup runs after that next response and never removes the new current preview. The preview has an explicit close action.
- Support is labelled «Поддержка и Обратная связь» and opens @gramlymanager from both owner bot and Mini App.
- CRM confirms the 2–3 day withdrawal processing window immediately after successful request creation, independently of accountant notification delivery; failed creation never promises a withdrawal.


## Scenarios and external setup requests

- **Ещё → Сценарии** owns four triggers: private text, connected-channel join request, actual membership and idle1min–180days. The same chain editor owns the message body. Normal welcome/farewell chains remain separate. New configured events replace remaining steps, preserving already sent messages; `/stop` cancels timers and steps.
- **Ещё → Настройка приветок** owns outgoing/incoming requests. Creating shows selected bots and username before confirmation. No-bot users enter the existing Telegram connection flow and return to request creation. All plans may use it for free.
- Delegate content is isolated from published versions and the owner's ordinary drafts. The only editable resources are request-mapped chains; the restricted response omits auto-approval controls. Closing immediately rejects edits, uploads and cached save replays. Closed comparisons use frozen history, never future live content.
- The owner reviews the entire submitted package before atomic acceptance. The action pins package revision and current configuration; a conflict preserves input and requires another comparison. Ordinary owner drafts remain and need an explicit comparison before publication.
- History shows role, timestamp, immutable comments and status/access events. Full closed content lasts30days; compact audit90days. Active timers and referenced media are protected from routine cleanup.
- New screens reuse PageIntro, DetailStrip, WorkspaceIcon, DelayField, ChainComposer/ChainPreview, FlowDialog and ExitDialog. Native selects/checkboxes retain keyboard behavior, Telegram light/dark tokens and200ms motion with static reduced-motion states. ScenarioRecipe adapts the21st Trigger to Action presentation to actual trigger, channel/idle interval and chain name in both saved cards and the live form preview. Controls, validation and API contracts keep their existing owners. Timeline and Edit Tool remain in the backlog.

### Canonical UI Map — scenarios and setup requests

| Capability | Canonical owner | Source of truth | Allowed variants | Verification |
|---|---|---|---|---|
| Form | `ScenarioFields`, `DelayField`, shared chain composer | Existing Gramly editor | scenario event / request-isolated chain | welcome-content-workspaces.spec.js, test_scenarios_postgres.py |
| Select/Listbox | Native HTML select and checkbox | Existing Mini App controls | bot, channel, trigger, included content | keyboard and390px light/dark browser tests |
| CRUD | `api`, revision/idempotency checks, `ExitDialog` | Setup/scenario APIs and existing editor | create, isolated edit, compare, return, accept, revoke | test_setup_requests_postgres.py and browser regression |
| Toast | Inline live regions and existing composer error/notice | Current request state | pending, saved, stale, retry | Browser failure paths |

### Scenario recipe presentation

`ScenarioRecipe` in `scenarios.tsx` is the canonical read-only When/Then view. It renders all four event types using the actual channel title or inactivity interval and the current scenario name; unknown channels are explicitly unavailable. Form changes update the preview without saving or dispatching. Empty/loading/error, paused state, availability reason, revision conflicts and destructive confirmation retain their current behavior. Semantic Telegram colors, wrapped Russian labels and reduced motion apply in both themes.


## Owner bot message and receipt contract · 28 October 2026

- Product screens use the existing Premium Emoji theme, bold heading, short paragraphs and ordinary blockquotes for instructions/terms. Important prices, results and renewal consent remain expanded. Customer-authored chain content/previews are preserved.
- Actions are inline. The sole agreed reply-keyboard exception is Telegram request_chat with the channel premium icon. On leaving selection, the keyboard and known picker messages are removed after the replacement screen is delivered.
- Wallet navigation is a read-only route. Old notification buttons may open balance/history/subscription; financial mutations still require the current consumed screen token.
- One permanent Gramly receipt per successful wallet operation or direct payment. Telegram's own Stars service receipt remains. Creation notices are suppressed, immediate intermediate UI stays in one control message, temporary review/expiry messages are retired on navigation.
- Financial notices carry receipt_key/event/temporary metadata in existing JSON. Same-receipt claims are ordered; known durable message IDs are edited. Temporary status IDs are replaced only after a new permanent receipt is confirmed, so concurrent navigation cleanup cannot delete a promoted receipt. Initial sends persist a sending marker and unknown outcomes are not blindly replayed. No database migration or monetary contract changes.
- A confirmed receipt retires only its matching invoice control, serialised with owner actions. A late payment never deletes a different open section. Message deletion follows delivery/commit and retains bounded retry intent; old messages without known IDs or outside Telegram deletion limits cannot be recovered from chat history.
- The existing notification queue also owns subscription reminders and legacy album completion notices. Author-written notification entities retain UTF-16 offsets and links. Decoration fallback leaves readable content and actions.
- Validation: test_owner_message_contract, test_owner_receipts_postgres, wallet/private billing, owner reliability/preview cleanup and notification lease regression suites. Physical iOS/Android rendering remains separately recorded and is never inferred from mocked Telegram calls.

- Long announcements split into durable notification parts before the first Telegram call, using the existing sequence ordering. Each part keeps UTF-16-safe text/entities and its own delivery ID; the final part keeps the action link. Reclaim does not enqueue the parts again. Unknown legacy first sends remain unchanged and are never blindly replayed. Financial receipts remain one message.

## Audience collection and optional captcha (1 November)

- Bot owners choose whether captcha is required. With captcha off, known collected contacts remain eligible for audience lists, export and broadcasts without an invented personal-start requirement; blocked/dead contacts and recorded historical opt-outs remain excluded. Telegram delivery results remain authoritative.
- Captcha is an owner-editable plain-text message (1–1000 characters) and a single confirmation button (1–64 characters). Settings are isolated per bot, owned/CSRF checked, idempotent and revision checked. Saving applies to future challenges; queued old challenges keep their snapshot but are cancelled if no longer required.
- Join applicants see the configured captcha only when enabled. With captcha off, no activation prompt is created; temporary greetings contain only steps fitting Telegram's existing message window. No interaction fabricates persistent private-dialog evidence.
- A valid owner-configured welcome subscribe button confirms registration without adding a second captcha. Confirmation tokens remain bound to bot and contact, expire, and are idempotent.
- The built-in /stop and /subscribe command/callback flow and its automatic messages are removed. Existing blocked/dead and historical opt-out records are preserved.
- Captcha editing reuses Lumen inputs, the existing API client/live status, theme tokens and ExitDialog. Failed/stale saves preserve input, leaving dirty settings is guarded, and preview renders user text without HTML interpretation.

## GramlyPartners

- GramlyPartners has its own session, CSRF cookie, API, financial records and purple product scope. Hello referrals are a different product feature.
- The owner cabinet contains Home, Statistics, My Bots, Sales, Payouts and FAQ. Mobile primary navigation is Home, Statistics, My Bots and More; desktop lists all six.
- Real and test operations use separate ledgers and are labelled explicitly. Crypto Pay is available in the real product; Stars is unavailable for new purchases. A failed request never displays a successful payment or zero balance in place of missing data.
- Native date and select controls deliberately use the operating system popup. The application does not promise custom calendar or select-popup geometry.
- Conflicting edits retain input and offer loading of the current revision. Ambiguous mutation retries retain the same idempotency key for the unchanged payload.

### Canonical UI Map — GramlyPartners

| Capability | Canonical owner | Source of truth | Allowed variants | Verification |
|---|---|---|---|---|
| Select/Listbox | Native HTML select | Partners API and existing editor conventions | bot, graph grouping, programme, material state | partners.spec.js |
| Date | Native HTML date input | Partners period contract, Europe/Moscow reports | inclusive from/to dates; OS-owned popup | partners.spec.js |
| Form | Lumen Button and labelled native fields | GramlyPartners contract | owner payout / admin settings / upload | partners.spec.js |
| CRUD | Partners API client, useMutation and Confirm | Revision and idempotency contract | create / edit / conflict / leave | partners.spec.js and Partners API tests |

## Bot connection handoff and setup selection

- Home, greeting and bot-list connection actions use the owner bot's explicit `add_bot` start payload. The same token-entry state serves this payload and the existing `bot:add` callback; stale input states are cleared first.
- Owner-chat handoffs open the exact Telegram deep link and close the Mini App. Reopening reads the current bot list from the server. Existing unsaved captcha changes keep the shared exit guard.
- Catalog, channel and setup handoffs preserve their `catalog_<id>`, `connect_<bot_id>` and `setup_create` continuation payloads. Tokens stay in the existing owner-bot connection flow.
- Setup bot selection uses a persistent text label, an explicit selected count and a separate Continue action; its meaning never depends on a decorative emoji surviving formatting. A stale or unavailable bot cannot silently enter a new selection.


## Partners access and navigation · 4 November 2026

- Hello-admin SSO admission grants all ordinary Partners business actions, including previously unmapped staff. Individual staff grants and the permission matrix are retired; the existing trusted proxy, identity/group validation and mutation origin checks remain authoritative. Old staff rows and audits are preserved. Public `/api/v1/team/*` and retired member-management endpoints stay unavailable.
- Telegram Mini App sessions never grant administrative access. The news-channel check gates owner resources, with an explicit channel link, retry/recheck, and a recoverable temporarily-unavailable state. A structured required-channel response immediately returns the owner to the check screen. It does not block SSO administrators or accepted payment processing.
- Admin section, Partners panel/ledger, primary list filters/pages and owner/invoice detail IDs are URL state. Back and reload restore the selection. Dirty editors retain the existing leave confirmation. Financial mode changes reset affected list pagination, never merge ledgers, and retain action audit and idempotency.
- Search is server-side across the complete filtered dataset. Optional empty dates are omitted, dates are inclusive in Europe/Moscow for Partners, and applying filters resets the page. Late reads cannot overwrite a newer query. Loading, failed, empty and previous data remain distinct.
- Returning focus/visibility and completed mutations refresh mounted Partners resources. Only connecting/detaching/processing/pending lists use bounded polling: at most six 15-second attempts, paused while hidden. No permanent polling or synthetic traffic is introduced.
- Demonstrations on the public landing are local examples. They never contact Telegram or financial APIs. Every product retains a real configured entry link; missing configuration has a readable fallback.

## Circles manual view grants

- In Hello-admin, a customer detail offers a published view pack or a positive custom view quantity after an administrator confirms receipt of an external payment. The confirmation names the recipient, Telegram ID and quantity; it does not claim to verify a bank transaction.
- Trusted SSO, mutation origin and `access.manage` protect issuance. Test/live recipients must match the bot transport. Credits, idempotency receipt, immutable administrator audit and notification enqueue commit together; identical retries never issue twice. Manual grants remain separate from provider-confirmed orders and revenue totals.
- The customer receives a separate transactional receipt with the granted quantity and watch/balance buttons. Opting out of reminders does not suppress this receipt. A known blocked recipient keeps the credit without attempting delivery. The admin shows queued/sent/unknown/failed notification states from the existing outbox, never infers delivery from a credit.
- The form reuses native selects, Lumen Button, `useMutation`, `Confirm`, existing inline errors/status and dirty-navigation guard. Failed/ambiguous retries preserve input and the request key. Success stays on the customer detail, updates the balance and reloads only its history.

## Circles random clip

- The main menu offers one random unopened clip for one balance view after explicit confirmation. Trial views are excluded; the category filter does not apply. With no eligible clips, nothing is charged. The native slot result is cosmetic and never changes access or grants a prize.
- Balance debit, selected access and one durable spin commit together under the customer lock. Confirmation tokens are single-use; only one active spin per customer is allowed. Delivery retries reuse the selected access without charging again.
- Native Telegram dice stays separate from the interactive screen. A durable outbox message becomes due four seconds after Telegram acknowledges the dice, followed by the clip and a repeat-confirmation button. This is a fixed delay, not evidence of client animation completion. Unknown dice outcomes are never replayed; failed cosmetic delivery does not suppress the selected clip.
- With no balance, the existing shop is opened. A Stars or manual-grant receipt offers a return to confirmation, never automatic spending. Cancel/main-menu clears the return intent. New starts are feature-gated independently of draining accepted operations; technical retention keeps spin/access history and may detach expired outbox references.

## Circles checkout and trial views

- New direct-store customers receive one trial view once when the single-trial policy is enabled. Existing trial and purchased balances are preserved; repeated starts never refill them. Random clips still consume only the purchased balance.
- Every checkout starts with a payment-method choice, then shows only that method's available prices. Stars and Crypto Pay are independent gates; missing prices are hidden. SBP, Stripe and hosted cryptocurrency methods create immutable provider invoices. Manual grants remain separate. The external descriptor is «Пополнение баланса Gramly»; Circles bot copy says «Счёт».
- Existing invoices retain their original currency, price and purchase snapshot. Changing the method never cancels or reprices an active invoice. Replayed payment events and clicks cannot grant twice.
- Transactional receipt buttons open a fresh interactive screen below the receipt when the previous control message is elsewhere. Receipts remain separate from navigation.

## Circles analytics

- Analytics is a staff-only `analytics.view` capability with independent live/test snapshots and Moscow calendar periods. HTTP reads never start aggregation. Period and analytics screen stay in the URL; hidden tabs do not poll.
- Behavior events are best effort after business commit. Explicit gaps, source clocks, collection clocks and cohort maturity remain visible. Missing observations are unknown; incomplete windows never confirm conversion or retention. A full comparison period is required for previous-period deltas.
- Accepted display requests, unique user/clip pairs, delivered Telegram messages, prepaid access and device playback are different concepts. Random-result delivery is tied to its operation, not later history replays. No client playback claim is made.
- Payment summaries are cached incremental facts from authoritative orders and manual-grant receipts, with immutable currencies and idempotent corrections. Partial reconciliation hides monetary totals; cached old totals are dated. Purchase rows remain current. Sources: circles_analytics_collect.py, circles_admin.py and docs/implementation/circles-analytics-20261120.md.

## Circles bulk upload (Task89)

- Only the multi-file panel changes. Each file has its readonly filename and separate editable title, existing rich-text/emoji editor, author, three required prices, feed order and publication state. New titles use filenames without extensions; new rows start as drafts with consecutive sort values. Single-file upload, conversion, size limits and server permissions are unchanged.
- The default author applies to new files. Shared settings change only explicitly checked fields and only all eligible rows or checked rows, as selected in the confirmation. Existing row overrides survive unrelated bulk changes. Completed or uncertain-save rows are locked.
- All three prices require the existing `pricing.manage` capability, in addition to `content.edit`; the bulk panel never expands permissions. Invalid rows remain editable with field errors while valid selected rows proceed independently.
- Before network work, actual File bytes are committed to account-scoped IndexedDB as binary buffers, one file at a time, and sanitized metadata is journalled in localStorage. Every row retains separate upload/save keys, media and clip IDs. Saves with an uncertain outcome keep their original frozen body/key across reload and temporary auth failures. Existing server idempotency receipts have no expiry; clip media IDs are unique.
- Returning or confirming leave restores the same unfinished package in the same browser and SSO account. This is browser-local recovery, not a cross-device upload service. Storage unavailability, quota exhaustion and missing blobs block sending and never claim recovery succeeded. Web Locks prevent concurrent editing of one account package in two tabs.
- Pending files can be removed before their upload starts. A definitively rejected media file may be explicitly confirmed as excluded, preserving its row and bytes. Unknown save outcomes cannot be excluded. Only an explicit confirmed close after all rows are saved or explicitly excluded removes its temporary browser copy; navigation/reload never deletes it or server content.

### Canonical UI Map — bulk upload

| Capability | Canonical owner | Source of truth | Allowed variants | Verification |
|---|---|---|---|---|
| Form | Existing `CirclesRichField`, labelled native inputs/selects and Lumen Button | `circles-bulk-model.ts` and existing ClipInput/API validation | controlled bulk title with portalled formatting toolbar; single editor unchanged | circles-bulk-upload.spec.js, circles-bulk-model.spec.js |
| Table Selection | Native checkbox and one `CirclesBulkUpload` selection model | persisted per-row selection, all/checked scope | desktop scrollable table / mobile cards, 20-row pages | circles-bulk-upload.spec.js |
| CRUD | Existing partnersApi and Confirm | atomic idempotent create plus durable per-row upload/save keys | explicit apply, upload, retry and completed-package close | test_circles_bulk_contract.py, circles-bulk-storage.spec.js |
| Scrollbar | Native overflow in the bulk table region | admin token adapter and existing page layout | desktop local horizontal scroll; mobile cards | 390/430/1440 screenshots and keyboard checks |

## Circles referrals · 25 November 2026

- One immutable inviter, one level, 65% of confirmed base tariff to the inviter; Gramly retains the exact remainder and pays its own merchant/network costs. Gifts/manual grants never generate money. An enabled UTC epoch excludes historical payments. USDT accounting uses exact micro-units, snapshotted FX and versioned Stars reward value; unavailable FX means pending valuation, not zero earnings.
- Earnings hold 7 days, Stars 21. A chosen withdrawal must be worth at least 1500 RUB at acceptance, in USDT TRC20. Amount, destination and FX are confirmed before atomic reservation; only one active request. Operator identity is a verified permanent Telegram ID. Actual transfers are manual, require a transaction reference and remain distinct from automatic blockchain verification.
- Refunds append compensating entries. Pending requests can cancel; in-flight transfers remain reserved for review. Paid reversals are covered by future earnings. Disabling new commissions preserves history, payout processing and outstanding financial obligations.
- Bot navigation uses circles_screen and verified emoji with fallback. Hello-admin reuses native fields/selects, Lumen Button, Confirm, useMutation/useResource, server pagination and URL state. Error/conflict keeps the financial draft; the confirmation dialog itself exposes the failure. No optimistic money or extra UI kit.
- Staff referral lists read indexed financial state; analytics reads only prepared snapshots. The existing bounded collector consumes durable financial changes once, reads at most 90 daily aggregates once per realm and derives all periods in memory. Monetary gaps, stale FX, missing merchant costs and immature cohorts stay explicit. Source native currencies and USDT equivalents remain separate. Details and validation: docs/implementation/circles-referrals-20261125.md.


## Circles conversion update · 30 November 2026

- The conversion rollout flag preserves the previous behavior until the additive schema and all components are ready. Available checkout methods appear SBP, Stars, Crypto Pay, then the remaining existing methods. Existing invoices retain their immutable quote.
- The trial offer makes view packs the primary next step; the author bundle remains secondary when available. A trial is delivered once, expires after one minute and never appears in permanent history. Opened paid-view clips are replayed through «Мои кружки»; «Мои покупки» is the order history.
- Trial selection reads a prepared indexed quality score `(likes + 2) / (likes + dislikes + 4)`, then reaction count and stable clip ID. Runtime does not scan reactions; collector timeouts retain the prior complete ranking.
- Marketing is one idle notice after 30 minutes, with an atomic rolling 24-hour reservation. New activity, opt-out, delivery restrictions, outdated policy and changed eligibility are checked again before sending. Periodic marketing is disabled; financial/referral deliveries keep their existing owners.
- The version-2 report covers observed new accounts marked at creation, with separate mature 24-hour and 7-day windows. Purchase conversion is independent of the post-trial CTA; action counts are not presented as a sequential funnel. Currencies stay separate, refunds reduce amounts, and missing coverage or immature windows never become a false zero.
