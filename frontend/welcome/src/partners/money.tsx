import React from "react";
import { Payout, Sale, valuationLabel } from "./api";
export const hasHistoricalStars = (amount?: string): amount is string => amount !== undefined && /[1-9]/.test(amount);
export function MoneySource({ value }: { value: Sale | Payout }) {
  const rates: Array<[string, string]> = [
    ["net_usd_per_star", "Нетто USD за Star"],
    ["paid_usd_rate", "USD за единицу платежа"],
    ["fee_usd_rate", "USD за единицу комиссии"],
    ["usdt_usd_rate", "USD за USDT"],
    ["usd_rub_rate", "RUB за USD"],
  ];
  return (
    <div className="partners-money-source">
      {"amount_usd" in value && (
        <small>
          {value.recipient_telegram_id == null
            ? "Получатель не указан"
            : `Telegram ID получателя: ${value.recipient_telegram_id}`}
        </small>
      )}
      <small>
        {valuationLabel(value.valuation_kind)}
        {value.provider ? ` · ${value.provider}` : ""}
      </small>
      {value.original_amount ? (
        <small>
          Исходная сумма: {value.original_amount}{" "}
          {value.original_currency === "XTR"
            ? "Stars"
            : value.original_currency}
        </small>
      ) : (
        value.original_currency && (
          <small>
            Сумма в {value.original_currency} ещё не определена провайдером.
          </small>
        )
      )}
      {rates.map(([key, label]) =>
        value.rate_snapshot?.[key] !== undefined ? (
          <small key={key}>
            {label}: {String(value.rate_snapshot[key])}
          </small>
        ) : null,
      )}
    </div>
  );
}
