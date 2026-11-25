from __future__ import annotations

import html
import uuid
from decimal import Decimal
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy import select

from . import wallet
from .config import get_settings
from .crypto_pay import CryptoPayClient, CryptoPayError
from .db import independent_session
from .finance import FinanceError
from .models import Owner, WalletAccount, WalletRenewal

router = Router(name="wallet")


class TopUpState(StatesGroup):
    amount = State()


def client() -> CryptoPayClient:
    settings = get_settings()
    return CryptoPayClient(settings.crypto_pay_api_token, settings.crypto_pay_api_base_url)


def markup(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    from .owner_bot import owner_button
    return InlineKeyboardMarkup(inline_keyboard=[[owner_button(text=label, callback_data=data) for label, data in row] for row in rows])


async def send(message: Message, text: str, rows: list[list[tuple[str, str]]], *, operation_key: str | None = None) -> None:
    from .owner_bot import owner_answer
    await owner_answer(message, text, reply_markup=markup(rows), operation_key=operation_key)


@router.callback_query(F.data == "menu:wallet")
async def dashboard(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    from .owner_bot import _callback_message
    await state.clear()
    async with independent_session() as session:
        balance = await session.get(WalletAccount, owner.id)
        renewals = list((await session.scalars(select(WalletRenewal).where(WalletRenewal.owner_id == owner.id))).all())
    rows = [[("Пополнить", "wallet:topup"), ("История операций", "wallet:history:all:0")]]
    for row in renewals:
        rows.append([(f"{row.offer} · автопродление {'Вкл.' if row.enabled else 'Выкл.'}", f"wallet:renew:{row.offer}:{int(not row.enabled)}")])
    rows.extend([[("Подписка", "menu:subscription")], [("Главное меню", "menu:home")]])
    await send(_callback_message(callback), f"<b>Баланс: {balance.balance if balance else Decimal(0):.2f} USDT</b>\n\nДля оплаты услуг и подписок. Партнёрский баланс RUB учитывается отдельно.", rows)
    await callback.answer()


@router.callback_query(F.data.in_({"wallet:topup", "wallet:amounts"}))
async def top_up_menu(callback: CallbackQuery) -> None:
    from .owner_bot import _callback_message
    if callback.data == "wallet:topup":
        from .gateway_ui import topup_methods
        await topup_methods(callback)
        return
    values = []
    for raw in get_settings().wallet_quick_amounts.split(","):
        try:
            value = wallet.money(raw, top_up=True)
        except FinanceError:
            continue
        if value not in values:
            values.append(value)
    rows = [[(f"{value:.2f} USDT", f"wallet:add:{value:.2f}")] for value in values[:8]]
    rows.extend([[("Ввести сумму вручную", "wallet:manual")], [("К балансу", "menu:wallet")]])
    await send(_callback_message(callback), "<b>Пополнить баланс</b>\n\n<blockquote>От 3 USDT. Укажите сумму с точностью до двух знаков после запятой.</blockquote>", rows)
    await callback.answer()


@router.callback_query(F.data == "wallet:manual")
async def manual(callback: CallbackQuery, state: FSMContext) -> None:
    from .owner_bot import _callback_message
    await state.set_state(TopUpState.amount)
    await state.update_data(gateway_method=None)
    await send(_callback_message(callback), "<b>Своя сумма пополнения</b>\n\n<blockquote>Введите сумму от 3 USDT, например <code>3,50</code>.</blockquote>", [[("Отмена", "menu:wallet")]])
    await callback.answer()


async def invoice(message: Message, owner: Owner, raw: str, key: str) -> bool:
    from .owner_bot import owner_answer, owner_button
    try:
        async with independent_session() as session:
            op = await wallet.create_top_up(session, owner.id, raw, key, client())
    except (FinanceError, CryptoPayError) as exc:
        await send(message, html.escape(str(exc)), [[("К пополнению", "wallet:topup")]])
        return False
    if not op.invoice_url:
        await send(message, f"Создание счёта №{op.id} пока не подтверждено. Операция сохранена и передана на проверку; повторно платить не нужно.", [[("История", "wallet:history:all:0")]], operation_key=f"wallet:{op.id}")
    else:
        await owner_answer(message, f"<b>Счёт на пополнение</b>\n\nСумма: <b>{op.amount:.2f} USDT</b>\n\n<blockquote>Счёт действует 15 минут. Баланс пополнится после подтверждения оплаты.</blockquote>", operation_key=f"wallet:{op.id}", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [owner_button(text="Оплатить в Crypto Pay", url=op.invoice_url)],
            [owner_button(text="История", callback_data="wallet:history:all:0"), owner_button(text="К балансу", callback_data="menu:wallet")],
        ]))
    return True


@router.callback_query(F.data.startswith("wallet:add:"))
async def add(callback: CallbackQuery, owner: Owner) -> None:
    from .owner_bot import _callback_message
    await callback.answer("Готовлю счёт…")
    await invoice(_callback_message(callback), owner, (callback.data or "").split(":")[2], f"topup:{callback.id}")


@router.message(TopUpState.amount, ~F.successful_payment)
async def receive_amount(message: Message, owner: Owner, state: FSMContext) -> None:
    method = (await state.get_data()).get("gateway_method")
    key = f"topup-message:{message.chat.id}:{message.message_id}"
    if method:
        from .gateway_ui import make_topup
        success = await make_topup(message, owner, message.text or "", method, key)
    else:
        success = await invoice(message, owner, message.text or "", key)
    if success:
        await state.clear()


@router.callback_query(F.data.startswith("wallet:history:"))
async def show_history(callback: CallbackQuery, owner: Owner) -> None:
    from .owner_bot import _callback_message
    _, _, filter_by, raw_page = (callback.data or "").split(":")
    page = int(raw_page)
    async with independent_session() as session:
        items = await wallet.history(session, owner.id, filter_by, page)
    labels = {"pending": "В обработке", "succeeded": "Успешно", "failed": "Неуспешно", "reversed": "Отменено"}
    kinds = {"top_up": "Пополнение", "subscription_charge": "Списание", "service_charge": "Списание", "admin_adjustment": "Корректировка", "refund": "Возврат", "reversal": "Компенсация"}
    lines = ["<b>История операций · USDT</b>"]
    for op in items[:10]:
        date = op.created_at.astimezone(ZoneInfo("Europe/Minsk")).strftime("%d.%m %H:%M")
        review = " · на проверке администрации" if op.activation == "review" or op.error.startswith("invoice_creation") else ""
        lines.append(f"{date} (Минск) · {kinds[op.kind]} · {labels[op.status]}{review}\n<b>{op.amount:+.2f} USDT</b> · {html.escape(op.description)}\n<code>{op.id}</code>")
    if not items:
        lines.append("Операций пока нет.")
    rows = [[("Все", "wallet:history:all:0"), ("Пополнения", "wallet:history:topups:0"), ("Списания", "wallet:history:charges:0")]]
    nav = []
    if page:
        nav.append(("Назад", f"wallet:history:{filter_by}:{page-1}"))
    if len(items) > 10:
        nav.append(("Дальше", f"wallet:history:{filter_by}:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([("К балансу", "menu:wallet")])
    await send(_callback_message(callback), "\n\n".join(lines), rows)
    await callback.answer()


@router.callback_query(F.data.startswith("wallet:quote:"))
async def purchase_quote(callback: CallbackQuery, owner: Owner) -> None:
    from .owner_bot import _callback_message
    _, _, offer, months = (callback.data or "").split(":")
    await callback.answer("Рассчитываю стоимость…")
    try:
        async with independent_session() as session:
            op = await wallet.quote(session, owner.id, int(months), offer, f"quote:{callback.id}", client())
        await send(_callback_message(callback), f"<b>{html.escape(op.description)}</b>\nСтоимость: <b>{-op.amount:.2f} USDT</b>\nКурс: 1 USDT = {op.snapshot['rate']} RUB. Котировка действует 15 минут.\n\n<blockquote>Подтверждая покупку, вы включаете автопродление с баланса по действующей цене. Его можно отключить в меню подписки; оплаченный срок сохранится. При нехватке средств — повторы раз в час до 72 часов после окончания периода.</blockquote>", [[("Подтвердить оплату", f"wallet:pay:{op.id}")], [("Отмена", "menu:subscription")]], operation_key=f"wallet:{op.id}")
    except (FinanceError, CryptoPayError, ValueError) as exc:
        await send(_callback_message(callback), html.escape(str(exc)), [[("К подписке", "menu:subscription")]])


@router.callback_query(F.data.startswith("wallet:pay:"))
async def purchase(callback: CallbackQuery, owner: Owner) -> None:
    from .owner_bot import _callback_message
    try:
        async with independent_session() as session:
            op = await wallet.pay(session, owner.id, uuid.UUID((callback.data or "").split(":")[2]))
        if op.activation == "active":
            from .owner_bot import subscription_menu
            await subscription_menu(_callback_message(callback), owner)
            await callback.answer()
            return
        text = ("Операция компенсирована. Подробности — в истории баланса." if op.activation == "compensated" else
            "Платёж принят и передан администрации на проверку. Повторное списание не требуется." if op.status == "succeeded" else
            "Недостаточно средств. Пополните баланс и оформите покупку снова." if op.error == "insufficient_funds" else
            "Котировка истекла или продление отменено. Откройте подписку заново.")
        await send(_callback_message(callback), text, [[("Баланс", "menu:wallet"), ("Подписка", "menu:subscription")]], operation_key=f"wallet:{op.id}")
    except (FinanceError, ValueError) as exc:
        await send(_callback_message(callback), html.escape(str(exc)), [[("К балансу", "menu:wallet")]])
    await callback.answer()


@router.callback_query(F.data.startswith("wallet:renew:"))
async def renewal(callback: CallbackQuery, owner: Owner, state: FSMContext) -> None:
    _, _, offer, enabled = (callback.data or "").split(":")
    try:
        async with independent_session() as session:
            await wallet.toggle_renewal(session, owner.id, offer, enabled == "1", f"bot:{callback.id}")
        await dashboard(callback, owner, state)
    except FinanceError as exc:
        await callback.answer(str(exc), show_alert=True)
