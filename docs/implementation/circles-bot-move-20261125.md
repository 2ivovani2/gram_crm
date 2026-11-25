# Circles bot transport migration

The product database and object storage remain in place. Customer Telegram IDs,
paid/trial balances, access, reactions, referrals, preferences and financial
history do not change. Native Telegram chats stay with their original bot.

## Runtime contract

- An additive `0020_interface_transport` migration records interface bot identity
  on inbox/outbox/orders/spins. Historical null identities resolve only to
  `PARTNERS_RETIRED_INTERFACE_BOT_ID` once configured, never the current token.
- `Customer` remains the active chat projection. `CustomerBotState` archives the
  predecessor screen and delivery state on first contact with the new bot.
  Business/customer identity stays shared. Activation does not grant new trials.
- New ingress is `/webhooks/interfaces/{telegram_bot_id}` with its own header
  secret. `/webhooks/owner` keeps the predecessor secret for verified old
  payment events; normal predecessor updates are acknowledged without replies.
- The retired credential is used only for technical pre-checkout responses for
  existing invoices. Old messages/deletions are cancelled. Verified paid receipts
  not yet attempted are rebuilt once for the new chat; they wait in
  `waiting_start` until the customer initiates it. Unknown sends remain unknown.
- Invoice cleanup is scoped to its original bot. Media cache scopes already
  include token and Telegram environment, so old `file_id` values remain isolated.
- New orders cannot reopen predecessor invoices. Old provider-bound and ambiguous
  payments keep reconciliation and idempotent fulfillment. Gateway epoch and
  currencies stay unchanged; there is no shared-wallet conversion.

## Release checklist

- [x] Rebased release work on Forgejo main including task 89.
- [x] Main local API/runtime suite: 414 passed, 1 environment-dependent skip.
- [x] Operations self-checks: 25 passed; offline recovery configuration validated.
- [x] Regressions cover balance/access preservation, bot-scoped dedup, old-chat
  silence, delayed receipt, original-bot Stars/refunds and paid random operations.
- [x] Six isolated protocol suites: 202 passed. Legacy migration retry check preserved records.
- [ ] Exact-source CI and immutable images.
- [ ] Fresh completed backup and final archived WAL.
- [ ] Compatible API and worker rollout while old bot remains active.
- [x] Required subscription temporarily disabled by user request on all four current replicas.
- [ ] New bot profile reconciliation; channel rights only required if subscription is reenabled.
- [ ] Switch API/worker credentials; verify both replicas' imported source.
- [ ] Ordinary new `/start`, predecessor silence and 30-minute observation.

Configure the retired bot ID, token and original webhook secret together before
switching the active credential. Keep the predecessor financial listener; do not
revoke its token or drop queued Telegram updates. Do not roll back by replacing
only the active token: preserve and route already accepted new-bot operations.

No real payment, manual grant or paid view is generated for production validation.
A fresh first media send may be slower until normal traffic fills the new cache.
