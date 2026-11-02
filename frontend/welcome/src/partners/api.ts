export type Bot = {
  id: number;
  telegram_id: number;
  username: string;
  title: string;
  status: string;
  program_id: number;
  program_name: string;
  revision: number;
  last_error_code: string | null;
  owner_id?: number;
};
export type Program = {
  id: number;
  slug: string;
  name: string;
  description: string;
  instructions?: string;
  category: { slug: string; name: string };
  is_available: boolean;
  revision: number;
  owner_share_bps?: number;
};
export type Session = {
  owner: {
    id: number;
    telegram_id: number;
    first_name: string;
    username: string;
  };
  csrf_token: string;
  is_test: true;
};
export type Totals = {
  sales_count: number;
  sales_usd: string;
  owner_income_usd: string;
  conversion_percent: string | null;
  started_users: number;
  buyers: number;
};
export type Dashboard = {
  is_test: true;
  currency: string;
  period: { date_from: string; date_to: string; timezone: string };
  today: Totals;
  totals: Totals;
  balance: { available_usd: string; reserved_usd: string };
  series: Array<{
    date: string;
    sales_usd: string;
    owner_income_usd: string;
    conversion_percent: string | null;
  }>;
  bots_count: number;
};
export type Sale = {
  id: number;
  created_at: string;
  bot_id: number;
  bot_title: string;
  program_name: string;
  buyer_username: string | null;
  gross_usd: string;
  gateway_fee_usd: string;
  owner_income_usd: string;
  platform_income_usd: string;
  status: string;
  is_test: boolean;
};
export type Payout = {
  id: number;
  created_at: string;
  amount_usd: string;
  status: string;
  is_test: boolean;
};
export type FAQ = {
  id: number;
  question: string;
  answer: string;
  revision: number;
};
export type Content = {
  id: number;
  title: string;
  media_id: string;
  preview_url: string;
  state: string;
  sort_order: number;
  revision: number;
};
export type Media = {
  id: string;
  preview_url: string;
  size_bytes: number;
  content_type: string;
};
export type Page<T> = {
  items: T[];
  total: number;
  page: number;
  page_size: number;
};
export type Summary = {
  is_test: true;
  owners_count: number;
  bots_count: number;
  active_bots_count: number;
  sales_count: number;
  sales_usd: string;
  owner_income_usd: string;
  platform_income_usd: string;
  pending_payouts: number;
  queue_depth: number;
};
export type Owner = {
  id: number;
  telegram_id: number;
  first_name: string;
  username: string;
  bots_count: number;
};

export class PartnersError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}
export function mutationKey() {
  return crypto.randomUUID();
}
export async function partnersApi<T>(
  path: string,
  options: RequestInit = {},
  admin = false,
): Promise<T> {
  const headers = new Headers(options.headers);
  const mutation = options.method && !["GET", "HEAD"].includes(options.method);
  if (options.body && !(options.body instanceof FormData))
    headers.set("Content-Type", "application/json");
  if (mutation) {
    if (admin) headers.set("X-Gramly-Admin-Request", "1");
    else
      headers.set(
        "X-CSRF-Token",
        document.cookie
          .split(";")
          .map((v) => v.trim())
          .find((v) => v.startsWith("gramly_partners_csrf="))
          ?.slice("gramly_partners_csrf=".length) || "",
      );
    if (!headers.has("Idempotency-Key"))
      throw new Error("Для операции нужен ключ повтора");
  }
  const controller = new AbortController();
  const timeout = window.setTimeout(
    () => controller.abort(),
    options.body instanceof FormData ? 120000 : 12000,
  );
  const abort = () => controller.abort();
  options.signal?.addEventListener("abort", abort, { once: true });
  try {
    const response = await fetch(
      `${admin ? "/api/admin/v1/partners" : "/api/v1"}${path}`,
      {
        ...options,
        headers,
        credentials: "same-origin",
        signal: controller.signal,
      },
    );
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new PartnersError(
        response.status,
        typeof body.detail === "string"
          ? body.detail
          : `Запрос не выполнен (${response.status})`,
      );
    }
    return response.status === 204 ? ({} as T) : await response.json();
  } catch (error) {
    if (controller.signal.aborted && !options.signal?.aborted)
      throw new PartnersError(
        408,
        "Ответ задерживается. Повторите действие: повторная заявка не будет создана.",
      );
    throw error;
  } finally {
    clearTimeout(timeout);
    options.signal?.removeEventListener("abort", abort);
  }
}
export const usd = (value: string) =>
  new Intl.NumberFormat("ru-RU", { style: "currency", currency: "USD" }).format(
    Number(value),
  );
export const date = (value: string) =>
  new Intl.DateTimeFormat("ru-RU", {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: "Europe/Moscow",
  }).format(new Date(value));
export const statusText: Record<string, string> = {
  active: "Работает",
  connecting: "Подключается",
  paused: "На паузе",
  error: "Нужно внимание",
  detaching: "Отключается",
  detached: "Отключён",
  requested: "Заявка принята",
  processing: "Обрабатывается",
  paid: "Завершено",
  rejected: "Отклонено",
  pending: "Ожидает подтверждения",
  confirmed: "Подтверждено",
  draft: "Черновик",
  published: "Опубликовано",
  archived: "В архиве",
};
