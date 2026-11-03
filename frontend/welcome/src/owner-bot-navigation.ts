export function openOwnerBotFlow(username: string, payload: string): void {
  const url = `https://t.me/${username}?start=${encodeURIComponent(payload)}`;
  const tg = window.Telegram?.WebApp;
  if (tg?.openTelegramLink) {
    try {
      tg.openTelegramLink(url);
      // Telegram 7+ keeps Mini Apps open; this flow continues in the owner chat.
      tg.close();
      return;
    } catch { /* Fall back when the native bridge is unavailable. */ }
  }
  window.location.href = url;
}
