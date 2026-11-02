import { expect } from "@playwright/test";
import { origin, setup, pageOf, bot, dashboard } from "./partners-fixtures.js";
const mediaIds = [
  "550e8400-e29b-41d4-a716-446655440041",
  "550e8400-e29b-41d4-a716-446655440042",
];
const bundle = {
  id: 12,
  title: "Комплект <для проверки> с длинным названием и двумя видео",
  description: "Описание комплекта",
  media_id: mediaIds[0],
  media_ids: mediaIds,
  preview_url: `/api/v1/team/media/${mediaIds[0]}`,
  preview_urls: mediaIds.map((x) => `/api/v1/team/media/${x}`),
  publication_version: 1,
  price_usd: "5.00",
  state: "draft",
  sort_order: 0,
  revision: 1,
};
async function team(
  page,
  {
    permissions = ["content.view"],
    superAdmin = false,
    theme = "dark",
    handler,
    mode = "test",
  } = {},
) {
  const seen = [];
  const identity = {
    owner_allowed: false,
    permissions,
    is_super_admin: superAdmin,
    ledger_mode: mode,
  };
  await setup(page, {
    theme,
    session: identity,
    routeOverride: async (r, path) => {
      seen.push(path);
      if (handler && (await handler(r, path))) return true;
      if (path === "/session") {
        await r.fulfill({ json: identity });
        return true;
      }
      if (path === "/team/bots") {
        await r.fulfill({ json: pageOf([bot]) });
        return true;
      }
      if (path === "/team/catalog") {
        await r.fulfill({ json: pageOf([bundle]) });
        return true;
      }
      if (path === "/team/assignments") {
        await r.fulfill({
          json: pageOf([
            {
              id: 1,
              instance_id: 8,
              bot_id: 7,
              bot_title: bot.title,
              bundle_id: 12,
              bundle_title: bundle.title,
              cycle_key: "activation",
              assigned_at: "2026-11-03T09:00:00Z",
              revoked_at: null,
            },
          ]),
        });
        return true;
      }
      if (path === "/team/cycles") {
        await r.fulfill({
          json: pageOf([
            {
              id: 1,
              instance_id: 8,
              bot_id: 7,
              cycle_key: "activation",
              target: 15,
              assigned: 4,
              deficit: 11,
              status: "pending",
            },
          ]),
        });
        return true;
      }
      if (path === "/team/notifications") {
        await r.fulfill({
          json: pageOf([
            {
              id: 1,
              kind: "forced_repeat",
              created_at: "2026-11-03T10:00:00Z",
              message: "Повтор комплекта: нужно больше нового контента.",
              details: {
                uses: 2,
                deficit: 11,
                recommended_new: 11,
                private_financial_extra: "must not render",
              },
            },
          ]),
        });
        return true;
      }
      if (path.startsWith("/team/")) {
        await r.fulfill({ json: null });
        return true;
      }
      return false;
    },
  });
  await expect(
    page.getByRole("heading", { name: "Рабочее пространство", exact: true }),
  ).toBeVisible();
  return { seen, identity };
}
const nav = (page) => page.getByRole("navigation", { name: "Разделы команды" });

export { team, bundle, mediaIds, nav };
