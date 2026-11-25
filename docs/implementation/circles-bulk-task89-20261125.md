# Task89: multi-file Circles upload

Scope: only “Загрузить несколько кружков” in Hello-admin. The existing single-file form, MIME/file-size/conversion contract, API routes and schema remain compatible. Base main: `9f3add4742b59833f036a7cc19e76c060983d9a0`.

## Implementation checklist

- [x] Each File becomes a selected editable row; readonly filename and separate title initialized without extension.
- [x] Default author above queue and per-row override; unpublished author cannot publish a row. Author search is explicit, paginated and clearable.
- [x] Title and existing bold/italic/premium emoji editor; toolbar occupies its own column on desktop. The existing single-file rich-field contract remains the default.
- [x] Three required prices using existing positive/range/decimal rules; `content.edit` plus unchanged `pricing.manage` permission. Single-form optional prices are preserved.
- [x] Consecutive initial feed order, per-row order/state and draft default. All exact parameters are sent in one atomic create request.
- [x] Explicit common-field checkboxes; apply all eligible or checked rows only after confirmation. Unrelated row overrides survive; formatting cannot transfer an emoji ID to another fallback glyph.
- [x] Selected-row upload, inline validation and independent success/error states. Valid rows continue while invalid rows remain editable; first invalid row is revealed even on another page.
- [x] Queued file removal before its upload starts; completed rows and unresolved save payloads are locked.
- [x] Separate stable upload/save keys; media ID checkpoint immediately after upload; frozen save body persisted before sending; successful rows never retried.
- [x] Interrupted or ambiguous saves reconcile the original body/key, including after a later permission rejection. Existing server receipts have no expiry, advisory transaction lock protects replay, and Clip media ID is unique.
- [x] Account-scoped IndexedDB binary buffers (portable to WebKit; sequential read/write of one file at a time) and synchronous localStorage metadata journal. Restores settings, selection, original bytes, status/results, stable keys and IDs before any upload and after partial upload.
- [x] Explicit unavailable/quota/corrupt/missing-file errors block network work. Account-keyed component instances and Web Locks separate accounts and prevent simultaneous package writers.
- [x] Confirmed leave/reload retains unfinished package. Definitively rejected media files can be explicitly excluded, retaining their row/bytes; unresolved saves cannot. Only confirmed close of a fully processed package deletes its browser-local files/settings; server content/history is untouched.

## Validation

- Partners API: 21 new contract tests passed on a newly owned isolated PostgreSQL16 (`task89_bulk_test`), plus 30 unique existing media/text/team/admin cases. The local PostgreSQL was stopped afterward. Ruff passed.
- Full Welcome TypeScript check and Welcome production build passed. Existing size warning on the unrelated main bundle remains.
- Full local CI-equivalent frontend partition passed: 139 production-bundle cases plus 9 source cases (148 total). Cross-browser core checks passed 30/30 across Chromium, Firefox and WebKit.
- Browser: three storage tests cover actual bytes after reload, account envelopes, synchronous metadata/no blob rewrite, late IndexedDB abort, quota and missing/corrupt/unsupported storage.
- Browser: two model tests cover selective fields, strict common sort, consecutive order, emoji fallback safety, frozen body and corrupted/duplicate-key packages.
- UI checks cover exact rich field/three-price/order/state payloads, mixed valid/invalid pages, publication from author entry, main entry retry-only-errors, confirmed leave, reload, uncertain save → 403 → replay with unchanged key/body, storage failure and account changes.
- Responsive/keyboard checks: 390, 430 and 1440px under both OS color-scheme preferences, no document overflow, 44px toolbar buttons and checkbox labels. Admin intentionally keeps its established paper workspace in both preferences. Screenshots reviewed; desktop overflow stays inside the table, mobile uses row cards.
- CI explicitly includes all three new specs; the strict partition lists every case exactly once (139 production + 9 source = 148). Both model cases run against source; all UI/storage cases support the production preview. Strict premium UI audit: zero findings. Canonical owners and persistence behavior are recorded in UX-CONTRACT.md.

## Limits and release

Recovery is local to the same browser and SSO account; clearing browser data or using another device cannot restore local bytes. A denied/quota-exhausted browser explicitly blocks sending rather than claiming recovery. No cross-device temporary-upload service or new background collector is introduced.

No production writes, uploads, payments, financial grants, migrations or synthetic traffic were performed for Task89. Frontend release and ordinary upload confirmation remain the lead agent's next step after review/CI. API/runtime/schema changes are unnecessary.
