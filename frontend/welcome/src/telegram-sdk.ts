/** Keep Telegram startup on the same origin as the Mini App. */
export async function loadTelegramSdk(timeoutMs = 8000): Promise<void> {
  if (window.Telegram?.WebApp) return;
  const parameters = new URLSearchParams(location.hash.slice(1));
  if (!parameters.has("tgWebAppData") && !parameters.has("tgWebAppVersion")) return;
  await new Promise<void>((resolve, reject) => {
    const script = document.createElement("script");
    let settled = false;
    const finish = (error?: Error) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      script.onload = null;
      script.onerror = null;
      if (error) { script.remove(); reject(error); } else resolve();
    };
    const unavailable = () => new Error("Не удалось подключиться к Telegram. Проверьте соединение и повторите запуск Mini App. Ваши настройки сохранены.");
    const timer = window.setTimeout(() => finish(unavailable()), timeoutMs);
    script.async = true;
    script.src = new URL("./vendor/telegram-web-app.js", import.meta.url).href;
    script.onload = () => finish(window.Telegram?.WebApp ? undefined : unavailable());
    script.onerror = () => finish(unavailable());
    document.head.append(script);
  });
}
