# Circles payment messages

- [x] Read all invoice creation/reopening and common fulfillment paths (Crypto Pay, Stars, hosted gateways).
- [x] Keep the external provider descriptor unchanged; use «Счёт» in bot messages.
- [x] Reuse verified emoji and HTML/Unicode fallback; distinguish Crypto Pay, hosted crypto and Stripe.
- [x] Track delivered invoice message IDs on the order with an additive nullable column.
- [x] Delete all tracked links only after verified payment, before the success receipt, using durable outbox dependencies.
- [x] Preserve the pending/review link; keep grants independent of message deletion. Strip buttons if Telegram refuses deletion.
- [x] Keep financial messages outside ordinary screen replacement and preserve random-circle return buttons.
- [x] Local Partners suite: 389 passed, 195 optional-environment skips; Ruff and diff checks passed.
- [ ] Exact-commit CI.
- [ ] Apply bounded migration and update only Circles API and worker; verify both replicas' actual imported source.
- [ ] Observe ordinary traffic for at least 30 minutes; no real payment/invoice is generated for verification.

Old delivered invoice messages have no retained Telegram message ID and cannot be retroactively located. Telegram may refuse deletion (for example after its time limit); the existing cleanup fallback removes payment buttons when possible. Ambiguous invoice-send results remain unknown and are not resent. Styling changes never confirm or grant a payment.
