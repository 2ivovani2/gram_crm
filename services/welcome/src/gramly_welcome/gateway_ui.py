from decimal import ROUND_HALF_UP, Decimal

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from gramly_gateways import GatewayError
from gramly_gateways.runtime import available
from sqlalchemy import select

from .billing_offers import BUSINESS_DISCOUNTS, business_quote
from .commercial import feature_flag_enabled, payment_method_ready
from .config import get_settings
from .crypto_pay import CryptoPayClient, CryptoPayError
from .db import independent_session
from .finance import FinanceError
from .models import Owner, Plan

router = Router(name="hosted-payment-ui")
METHODS = {"sbp": "СБП · ₽", "card": "Карта РФ · ₽", "stripe": "Карта Stripe · USD",
           "cashcrypto": "Криптовалюта · USD"}


def method_buttons(*, stars: bool, crypto: bool, offer: str = "business", wallet: bool = True) -> list[list[InlineKeyboardButton]]:
    from .owner_bot import owner_button
    rows = []
    for key, label in [("stars", "Telegram Stars"), ("crypto", "Crypto Pay"), *METHODS.items()]:
        enabled = (stars and offer == "business" if key == "stars" else crypto if key == "crypto"
                   else available(get_settings(), key))
        if enabled:
            rows.append([owner_button(text=label, callback_data=f"paymethod:{offer}:{key}")])
    if wallet:
        rows.append([owner_button(text="С баланса USDT", callback_data=f"paymethod:{offer}:wallet")])
    return rows


@router.callback_query(F.data == "paymethods:private_weekly")
async def private_methods(callback: CallbackQuery) -> None:
    from aiogram.types import InlineKeyboardMarkup

    from .owner_bot import _callback_message, owner_answer, owner_button
    async with independent_session() as session:
        plan = await session.scalar(select(Plan).where(Plan.slug == "business"))
        crypto = plan is not None and payment_method_ready(plan, "crypto_pay") and await feature_flag_enabled(session, "crypto_pay_bot_checkout")
    rows = method_buttons(stars=False, crypto=crypto, offer="private_weekly", wallet=bool(crypto))
    rows.append([owner_button(text="Назад", callback_data="menu:subscription")])
    await owner_answer(_callback_message(callback), "Business+ · выберите способ оплаты.", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("paymethod:"))
async def periods(callback: CallbackQuery, owner: Owner) -> None:
    from aiogram.types import InlineKeyboardMarkup

    from .owner_bot import _callback_message, owner_answer, owner_button
    _, offer, method = (callback.data or "").split(":")
    if offer not in {"business", "private_weekly"} or method not in {*METHODS, "stars", "crypto", "wallet"}:
        await callback.answer("Неизвестный способ оплаты")
        return
    await callback.answer("Готовлю тарифы…")
    settings = get_settings()
    async with independent_session() as session:
        plan = await session.scalar(select(Plan).where(Plan.slug == "business"))
        star_ready = plan is not None and payment_method_ready(plan, "telegram_stars") and await feature_flag_enabled(session, "telegram_stars_checkout")
        crypto_ready = plan is not None and payment_method_ready(plan, "crypto_pay") and await feature_flag_enabled(session, "crypto_pay_bot_checkout")
        if not plan:
            return
        quotes = [(months, business_quote(plan, months)) for months in BUSINESS_DISCOUNTS]
    allowed = (star_ready and offer == "business" if method == "stars" else crypto_ready
               if method in {"crypto", "wallet"} else available(settings, method))
    rows = []
    if allowed:
        client = CryptoPayClient(settings.crypto_pay_api_token, settings.crypto_pay_api_base_url)
        rate = Decimal(0)
        if method in METHODS and (offer == "private_weekly" or method in {"stripe", "cashcrypto"}):
            try:
                rate = await client.usd_rub_rate()
            except (CryptoPayError, ArithmeticError):
                allowed = False
        for months, quote in quotes:
            if not allowed:
                break
            if offer == "private_weekly" and months != 1:
                continue
            label = "Business+ · 7 дней" if offer == "private_weekly" else f"Business · {months} мес."
            route = ""
            if method == "stars":
                label += f" · {quote['xtr']} Stars"
                route = f"pay:stars:{months}"
            elif method == "crypto":
                label += " · 15 USD" if offer == "private_weekly" else f" · {quote['rub']} ₽"
                route = "pay:private" if offer == "private_weekly" else f"pay:crypto:{months}"
            elif method == "wallet":
                label += " · рассчитать в USDT"
                route = f"wallet:quote:{offer}:{months}"
            else:
                currency = "RUB" if method in {"sbp", "card"} else "USD"
                try:
                    if offer == "private_weekly":
                        price = Decimal(15) if currency == "USD" else Decimal(15) * rate
                    else:
                        price = Decimal(quote["rub"]) if currency == "RUB" else Decimal(quote["rub"]) / rate
                    price = price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                except (GatewayError, CryptoPayError, ArithmeticError):
                    continue
                if method == "card" and price < 50:
                    continue
                label += f" · {price:.2f} {currency} + комиссия"
                route = f"gwsub:{offer}:{method}:{months}"
            rows.append([owner_button(text=label, callback_data=route)])
    rows.append([owner_button(text="Назад", callback_data="menu:subscription")])
    text = "Выберите тариф." if len(rows) > 1 else "Тарифы этого способа пока недоступны. Выберите другой способ оплаты."
    if method in METHODS:
        text += "\nКомиссия платёжного сервиса оплачивается отдельно. Итог — на странице оплаты."
    await owner_answer(_callback_message(callback), text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("gwsub:"))
async def subscription(callback: CallbackQuery, owner: Owner) -> None:
    from .gateways import create
    from .owner_bot import _callback_message, owner_answer
    await callback.answer("Готовлю счёт…")
    try:
        _, offer, method, months = (callback.data or "").split(":")
        await create(owner.id, method, key="subscription:" + callback.id, months=int(months), offer=offer)
        text = "Счёт готовится. Ссылка на оплату появится отдельным сообщением; комиссия будет показана кассой."
    except (GatewayError, CryptoPayError, FinanceError, ValueError, ArithmeticError):
        text = "Не удалось подготовить счёт. Откройте подписку и выберите способ оплаты заново."
    await owner_answer(_callback_message(callback), text)


async def topup_methods(callback: CallbackQuery) -> None:
    from aiogram.types import InlineKeyboardMarkup

    from .owner_bot import _callback_message, owner_answer, owner_button
    rows = [[owner_button(text="Crypto Pay · USDT", callback_data="wallet:amounts")]]
    rows += [[owner_button(text=label, callback_data="gwtop:" + method)] for method, label in METHODS.items()
             if available(get_settings(), method)]
    rows.append([owner_button(text="К балансу", callback_data="menu:wallet")])
    await owner_answer(_callback_message(callback), "Выберите способ пополнения баланса Gramly.",
                       reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


@router.callback_query(F.data.startswith("gwtop:"))
async def topup_amounts(callback: CallbackQuery) -> None:
    from aiogram.types import InlineKeyboardMarkup

    from .owner_bot import _callback_message, owner_answer, owner_button
    from .wallet import money
    method = (callback.data or "").split(":")[-1]
    if method not in METHODS or not available(get_settings(), method):
        await callback.answer("Способ оплаты недоступен")
        return
    rows = []
    for raw in get_settings().wallet_quick_amounts.split(",")[:8]:
        try:
            value = money(raw, top_up=True)
        except FinanceError:
            continue
        rows.append([owner_button(text=f"Зачислить {value:.2f} USDT", callback_data=f"gwadd:{method}:{value:.2f}")])
    rows += [[owner_button(text="Своя сумма", callback_data=f"gwmanual:{method}")],
             [owner_button(text="Другой способ оплаты", callback_data="wallet:topup")]]
    await owner_answer(_callback_message(callback), "Выберите сумму зачисления в USDT.\n"
        "Стоимость в валюте оплаты и комиссия будут показаны до оплаты; сумма зачисления фиксируется в счёте.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await callback.answer()


async def make_topup(message: Message, owner: Owner, raw: str, method: str, key: str) -> bool:
    from .gateways import create
    from .owner_bot import owner_answer
    try:
        await create(owner.id, method, key=key, top_up=raw)
    except (GatewayError, CryptoPayError, FinanceError, ValueError, ArithmeticError):
        await owner_answer(message, "Не удалось рассчитать пополнение. Проверьте сумму или выберите другой способ оплаты.")
        return False
    await owner_answer(message, "Счёт готовится. Ссылка с итоговой суммой оплаты появится отдельным сообщением.")
    return True


@router.callback_query(F.data.startswith("gwadd:"))
async def topup(callback: CallbackQuery, owner: Owner) -> None:
    from .owner_bot import _callback_message
    _, method, raw = (callback.data or "").split(":")
    await callback.answer("Готовлю счёт…")
    await make_topup(_callback_message(callback), owner, raw, method, "topup:" + callback.id)


@router.callback_query(F.data.startswith("gwmanual:"))
async def manual(callback: CallbackQuery, state: FSMContext) -> None:
    from .owner_bot import _callback_message, owner_answer
    from .wallet_bot import TopUpState
    method = (callback.data or "").split(":")[-1]
    if method not in METHODS or not available(get_settings(), method):
        await callback.answer("Способ оплаты недоступен")
        return
    await state.set_state(TopUpState.amount)
    await state.update_data(gateway_method=method)
    await owner_answer(_callback_message(callback), "Введите сумму зачисления от 3 USDT, например 3,50.")
    await callback.answer()
