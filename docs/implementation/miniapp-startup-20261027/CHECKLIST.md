# Mini App startup hotfix ·27October2026

- [x] Check public pages, API/interactive error samples, launch URL and DNS.
- [x] Verify the reported payment separately without creating invoices or debiting funds.
- [x] Reproduce failed native readiness on released assets when external startup hosts are unavailable in Chromium and WebKit.
- [x] Serve the unchanged official Telegram SDK and OFL-licensed variable fonts as same-origin, content-hashed assets.
- [x] Add native-bridge sign-in regression and include the SDK suite in frontend CI.
- [x] Targeted checks:22 production-build browser cases and22 source-server cases, including8 CSRF cases; strict TypeScript and Welcome build passed.
- [ ] Exact-commit CI.
- [ ] Publish and deploy only the Welcome web image, keeping backend, data and staging unchanged.
- [ ] Verify deployed asset hashes, public page and anonymous auth gates; retain isolated native-bridge proof and report physical-device limits.

## Evidence and scope

The old build fails both browser native-ready/sign-in checks with telegram.org, fonts.googleapis.com and fonts.gstatic.com unavailable. A separate font-only reproduction failed in Chromium; WebKit did not reproduce that narrower condition. This establishes a software startup dependency, not proof of the client's exact network failure. The screenshot alone cannot distinguish an initial navigation failure from Telegram waiting for readiness.

No changes to payment arithmetic, ledger, renewal, authentication, Telegram init-data validation or permissions. No payments/messages are created by verification. Existing unrelated dirty checklists are preserved. Published assets retain version hashes; cached documents can still request the base image's old assets.

SDK and font source URLs, original hashes and font licenses are in frontend/welcome/src/vendor. Keep the8second SDK timeout and existing actionable retry screen. A successful browser/native-bridge simulation does not replace confirmation on the affected physical iPhone.
