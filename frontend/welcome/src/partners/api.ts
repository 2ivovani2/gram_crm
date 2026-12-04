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
  instance_id?: number | null;
  assigned_bundles?: number;
  pending_bundles?: number;
  next_cycle_at?: string | null;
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
  is_test: boolean;
  owner_allowed: boolean;
  permissions: string[];
  is_super_admin: boolean;
  ledger_mode: LedgerMode;
};
export type LedgerMode = "test" | "live";
export type ApiScope = boolean;
export type TeamAccess = { permissions: string[]; is_super_admin: boolean };
export type TeamIdentity = TeamAccess & {
  username?: string;
  telegram_id?: number;
  owner_allowed: boolean;
  ledger_mode: LedgerMode;
  circles_enabled?: boolean;
};
export const allowed = (access: TeamAccess, permission: string | string[]) =>
  access.is_super_admin ||
  (Array.isArray(permission)
    ? permission.some((p) => access.permissions.includes(p))
    : access.permissions.includes(permission));
export type Totals = {
  sales_count: number;
  sales_usd: string;
  owner_income_usd: string;
  conversion_percent: string | null;
  started_users: number;
  buyers: number;
  stars_equivalent_usd?: string;
};
export type Dashboard = {
  collected_at?: string | null;
  stale?: boolean;
  is_test: boolean;
  currency: string;
  period: { date_from: string; date_to: string; timezone: string };
  today: Totals;
  totals: Totals;
  balance: {
    available_usd: string;
    reserved_usd: string;
    stars_equivalent_usd?: string;
  };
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
  gateway_fee_usd: string | null;
  owner_income_usd: string;
  platform_income_usd: string;
  status: string;
  is_test: boolean;
  provider: string;
  original_currency: string;
  original_amount: string;
  valuation_kind: "actual_usd" | "stars_estimate" | "test";
  rate_snapshot: Record<string, string | number>;
};
export type Payout = {
  id: number;
  recipient_telegram_id: number | null;
  created_at: string;
  amount_usd: string;
  status: string;
  is_test: boolean;
  provider: string;
  original_currency: string;
  original_amount: string | null;
  valuation_kind: "actual_usd" | "stars_estimate" | "test";
  rate_snapshot: Record<string, string | number>;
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
  description: string;
  media_ids: string[];
  preview_urls: string[];
  publication_version: number;
  price_usd: string | null;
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
  collected_at?: string | null;
  stale?: boolean;
  is_test: boolean;
  owners_count: number;
  bots_count: number;
  active_bots_count: number;
  sales_count: number;
  sales_usd: string;
  owner_income_usd: string;
  platform_income_usd: string;
  pending_payouts: number;
  queue_depth: number;
  stars_equivalent_usd?: string;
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
  admin: ApiScope = false,
  timeoutMs?: number,
): Promise<T> {
  const headers = new Headers(options.headers);
  const mutation = options.method && !["GET", "HEAD"].includes(options.method);
  if (options.body && !(options.body instanceof FormData))
    headers.set("Content-Type", "application/json");
  if (mutation) {
    if (admin === true) headers.set("X-Gramly-Admin-Request", "1");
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
    timeoutMs ?? (options.body instanceof FormData ? 120000 : 12000),
  );
  const abort = () => controller.abort();
  options.signal?.addEventListener("abort", abort, { once: true });
  if(options.signal?.aborted)controller.abort();
  try {
    const response = await fetch(
      `${admin === true ? "/api/admin/v1/partners" : "/api/v1"}${path}`,
      {
        ...options,
        headers,
        credentials: "same-origin",
        ...(admin === true ? {redirect: "manual" as const} : {}),
        signal: controller.signal,
      },
    );
    if (admin === true && (response.type === "opaqueredirect" || response.status === 401)) {
      if (path !== "/session") window.dispatchEvent(new Event("gramly:partners-admin-expired"));
      throw new PartnersError(401, "Сессия админки истекла. Войдите в соседней вкладке и повторите действие.");
    }
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      if (!admin && response.status === 403 && body.detail?.code === "required_channel") {
        window.dispatchEvent(new CustomEvent("gramly:partners-gate", {detail:body.detail}));
      }
      throw new PartnersError(
        response.status,
        typeof body.detail === "string"
          ? body.detail
          : body.detail?.message || `Запрос не выполнен (${response.status})`,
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
  approved: "Одобрена",
  unknown: "Сверяем с провайдером",
  paid: "Завершено",
  rejected: "Отклонено",
  pending: "Ожидает подтверждения",
  confirmed: "Подтверждено",
  draft: "Черновик",
  published: "Опубликовано",
  archived: "В архиве",
};

export type Assignment = {
  id: number;
  instance_id: number;
  bot_id: number;
  bot_title: string;
  bundle_id: number;
  bundle_title: string;
  cycle_key: string;
  assigned_at: string;
  revoked_at: string | null;
};
export type Cycle = {
  id: number;
  instance_id: number;
  bot_id: number;
  bot_title?: string;
  cycle_key: string;
  target: number;
  assigned: number;
  deficit: number;
  status: string;
};
export type TeamNotification = {
  id: number;
  kind: string;
  created_at: string;
  message: string;
  details: Record<string, unknown>;
};
export type FinanceSettings = {
  revision: number;
  minimum_payout_usd: string;
  payment_environment: LedgerMode;
  crypto_pay_enabled: boolean;
};
export const valuationLabel = (kind: string) =>
  kind === "stars_estimate"
    ? "Расчётный эквивалент USD"
    : kind === "test"
      ? "Тестовые суммы"
      : kind === "actual_usd"
        ? "Фактические USD"
        : "Тип оценки не указан";
export function decimalAtLeast(value: string, minimumCents: number) {
  if (!/^\d+(\.\d{1,2})?$/.test(value)) return false;
  const [whole, fraction = ""] = value.split(".");
  return (
    BigInt(whole) * 100n + BigInt(fraction.padEnd(2, "0")) >=
    BigInt(minimumCents)
  );
}
