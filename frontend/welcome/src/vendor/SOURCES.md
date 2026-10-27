# Local startup assets

Telegram WebApp SDK: unchanged official script from https://telegram.org/js/telegram-web-app.js?63, retrieved27October2026. SHA256124bdff7ba3fe86c8ba5143467afec21e020405e74abdb92cfdda6c0ee3b5908. Kept as a separate Vite-hashed script; it initializes the original Telegram bridge. No authentication or payment validation is moved into the client.

Manrope and Onest variable fonts: official Google Fonts source. Both use SIL Open Font License1.1; retain the adjacent OFL notices. Full fonts include Cyrillic. Their local CSS uses font-display:swap, so font downloads cannot block the essential interface. Exact source URLs and hashes are recorded in font-sources.json.

The app no longer waits on telegram.org, fonts.googleapis.com or fonts.gstatic.com to initialize. Refresh vendored files deliberately, preserving provenance and regression checks.
