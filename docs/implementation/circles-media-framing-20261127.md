# Circles media preview and manual framing · 27 November 2026

Scope: Partners media API and the existing Hello-admin single/bulk upload forms.
No schema migration, existing-media rewrite, bot rollout or financial change.
The user authorized production release after local checks without waiting for CI.

- [x] Reproduce Safari/WebKit failure against the original endpoint with a synthetic MP4.
- [x] Implement authenticated HEAD and single byte ranges, private/no-store headers and bounded S3 range reads.
- [x] Verify the same MP4 plays to completion in WebKit against the fixed endpoint (3 seconds, no media error).
- [x] Reuse the existing upload, form, Button, confirmation, draft and permission owners.
- [x] Add a shared original-file crop preview with circular guide, drag and keyboard sliders.
- [x] Apply framing to both single uploads and individual bulk rows; keep original files and restore crop metadata.
- [x] Include validated crop coordinates in upload idempotency; freeze bulk framing once an attempt starts.
- [x] Keep upload concurrency, size/time/codec limits, cancellation and closed database sessions during media I/O.
- [x] Verify 70 local API/media tests, TypeScript and production frontend build.
- [ ] Record final cross-browser checks and production source proofs in the release evidence directory.

Geometry: x/y are fractions of available movement; zoom is 1–4. Selection follows the
browser's oriented video. Encoding crops to even pixels (up to 2 px rounding), then
uses the existing square H.264/yuv420p/AAC pipeline, maximum 640 px and 60 seconds.
Anamorphic input is rejected for manual framing rather than silently cropping the
wrong region. Unsupported browser codecs retain automatic server preparation.
Only one bulk-row original is decoded at a time. Already uploaded source objects
are preserved. Manual framing applies to new uploads, not published clips in place.

Design: DESIGN.md palette and admin token adapter remain unchanged. The shared
crop editor consumes existing control tokens; no new library or alternate form kit.
Local static premium audit found one pre-existing textarea rule in the referral
payout form, outside this change; its evidence remains separate from these checks.

Coverage limits: WebKit is a Safari-engine check, not a physical iPhone check.
Production checks must not upload user data, create catalog entries or spend views.
