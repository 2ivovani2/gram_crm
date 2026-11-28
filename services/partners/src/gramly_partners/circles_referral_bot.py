"""Referral cabinet and the designated payout operator's inline workflow."""
from decimal import Decimal
from html import escape
from urllib.parse import quote
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select

from . import circles_referrals as finance
from .circles_models import Customer
from .circles_referral_models import ReferralEntry, ReferralPayout, ReferralSale
from .circles_ui import emoji

PAGE = 10
STATUSES = {"requested": "Ожидает обработки", "processing": "В обработке", "review": "На сверке",
            "paid": "Выплачено", "rejected": "Отклонено", "cancelled": "Отменено после возврата"}


async def input_route(session, settings, keyring, user, text, callback, command):
    if not callback and command.startswith("/"):
        user.screen = {**user.screen, "referral_input": None}
        return None
    if not callback and user.screen.get("referral_input"):
        return "refinput", [text]
    return None


def state(user, value):
    user.screen = {**user.screen, "referral_input": value}


async def route(session, settings, keyring, user, action, args):
    from .circles_bot import send
    def show(title, detail, rows=()):
        send(session, keyring, user.telegram_id, f"{emoji('invite')} <b>{title}</b>\n\n{detail}", rows)
    if not settings.circles_referrals_enabled and not settings.circles_referrals_started_at and action not in {"refadmin", "refinput"}:
        show("Реферальная программа", "Программа временно недоступна. Начисления и заявки сохранены.")
        return
    try:
        if action == "refadmin":
            await admin_route(session, settings, keyring, user, args)
            return
        if action in {"referrals", "invite"}:
            state(user, None)
            owner = await finance.wallet(session, user.id)
            amounts = finance.wallet_json(owner)
            invited = await session.scalar(select(func.count()).select_from(Customer).where(Customer.inviter_id == user.id,
                Customer.is_test == user.is_test))
            paid = await session.scalar(select(func.count(func.distinct(ReferralSale.customer_id))).where(
                ReferralSale.inviter_id == user.id, ReferralSale.is_test == user.is_test))
            waiting = await session.scalar(select(ReferralSale.order_id).where(ReferralSale.inviter_id == user.id,
                ReferralSale.stage == "valuation").limit(1))
            username = settings.interface_bot_username.lstrip("@")
            link = f"https://t.me/{username}?start=ref_{user.id}"
            share = "https://t.me/share/url?url=" + quote(link, safe="") + "&text=" + quote("Присоединяйся к Кружочкам", safe="")
            rows = [[("Поделиться ссылкой", share, "invite", "primary")],
                [("Оплаты рефералов", "refpayments:0"), ("История", "refhistory:0")],
                [("Вывести USDT", "refwithdraw", "balance", "success")]]
            if not username:
                rows.pop(0)
            if user.telegram_id == settings.circles_referral_admin_id:
                rows.append([("Заявки на вывод", "refadmin:list:0", "balance", None)])
            debt = f"\nКорректировка к покрытию: <b>{amounts['debt']} USDT</b>" if amounts["debt"] != "0" else ""
            valuation = "\nЕсть оплаты, ожидающие валютного расчёта. Они пока не включены в суммы USDT." if waiting else ""
            paused = "<b>Новые начисления приостановлены.</b> Баланс и заявки сохранены.\n\n" if not settings.circles_referrals_enabled else ""
            show("Реферальная программа · 80%", paused + f"Приглашайте друзей и получайте <b>80% базовой стоимости их покупок</b>.\n\n"
                f"{emoji('balance')} Доступно: <b>{amounts['available']} USDT</b>\n"
                f"Ожидает: <b>{amounts['pending']} USDT</b>\nВ заявках: <b>{amounts['reserved']} USDT</b>\n"
                f"Заработано с учётом возвратов: <b>{amounts['earned']} USDT</b>\nВыплачено: <b>{amounts['paid']} USDT</b>{debt}{valuation}\n\n"
                f"Приглашено: <b>{invited}</b> · оплатили: <b>{paid}</b>\n\nВаша ссылка:\n<code>{escape(link) if username else 'Пока недоступна'}</code>\n\n"
                "<blockquote>Заработок доступен через 7 дней, по Stars — через 21 день. Вывод от эквивалента 1500 ₽ в USDT TRC20. Комиссию сети платит Gramly. Возвраты корректируют заработок.</blockquote>", rows)
        elif action in {"refpayments", "refhistory"}:
            page = min(int(args[0]), 999) if args and args[0].isdigit() else 0
            lines = []
            if action == "refpayments":
                items = list(await session.scalars(select(ReferralSale).where(ReferralSale.inviter_id == user.id,
                    ReferralSale.is_test == user.is_test).order_by(ReferralSale.paid_at.desc(), ReferralSale.order_id)
                    .offset(page * PAGE).limit(PAGE + 1)))
                for item in items[:PAGE]:
                    value = str(item.base_amount) if item.currency == "XTR" else format(Decimal(item.base_amount) / 100, ".2f")
                    earned = "Ожидает расчёта" if item.commission_micro is None else finance.money(
                        item.commission_micro - item.commission_micro * item.refunded_amount // item.base_amount) + " USDT"
                    # A stable opaque reference never reveals the buyer's Telegram identity.
                    import hashlib
                    alias = hashlib.sha256(f"{user.id}:{item.customer_id}".encode()).hexdigest()[:6]
                    lines.append(f"<b>Реферал №{alias}</b> · {item.paid_at:%d.%m.%Y}\n{value} {item.currency} → <b>{earned}</b>")
            else:
                items = list(await session.scalars(select(ReferralEntry).where(ReferralEntry.customer_id == user.id,
                    ReferralEntry.is_test == user.is_test).order_by(ReferralEntry.id.desc()).offset(page * PAGE).limit(PAGE + 1)))
                labels = {"commission": "Начисление", "available": "Доступно для вывода", "refund": "Возврат покупки",
                    "requested": "Создана заявка", "paid": "Выплачено", "rejected": "Заявка отклонена", "cancelled": "Заявка отменена", "audit": "Обновление заявки"}
                for item in items[:PAGE]:
                    change = item.paid_delta or item.reserved_delta or item.pending_delta or item.balance_delta
                    lines.append(f"{item.at:%d.%m.%Y %H:%M} UTC · {labels.get(item.kind, item.kind)}\n<b>{finance.money(change)} USDT</b>")
            rows = [[("Реферальная программа", "referrals")]]
            pager = []
            if page:
                pager.append(("Назад", f"{action}:{page - 1}"))
            if len(items) > PAGE:
                pager.append(("Далее", f"{action}:{page + 1}"))
            if pager:
                rows.insert(0, pager)
            show("Оплаты рефералов" if action == "refpayments" else "История заработка", "\n\n".join(lines) or "Здесь пока пусто.", rows)
        elif action == "refwithdraw":
            owner = await finance.wallet(session, user.id)
            rates = await finance.fresh_rate(session, user.is_test)
            if not rates:
                raise HTTPException(409, "Курс временно недоступен. Баланс сохранён; повторите позже")
            state(user, {"step": "amount", "token": uuid4().hex})
            show("Вывод USDT · TRC20", f"Доступно: <b>{finance.money(max(0, owner.balance - owner.reserved))} USDT</b>.\n"
                f"Минимум: эквивалент <b>1500 ₽</b>.\nКурс: <b>{escape(rates['RUB'])} ₽ за USDT</b>.\n\nВведите сумму USDT. Комиссию сети платит Gramly.", [[("Отмена", "referrals")]])
        elif action == "refinput":
            draft = dict(user.screen.get("referral_input") or {})
            value = args[0] if args else ""
            if draft.get("step", "").startswith("admin"):
                await admin_input(session, settings, keyring, user, draft, value)
            elif draft.get("step") == "amount":
                amount = finance.micro(value)
                owner = await finance.wallet(session, user.id)
                rates = await finance.fresh_rate(session, user.is_test)
                if not rates or Decimal(amount) / finance.MICRO * Decimal(rates["RUB"]) < 1500:
                    raise HTTPException(422, "Сумма должна быть не меньше эквивалента 1500 ₽ по свежему курсу")
                if amount > owner.balance - owner.reserved:
                    raise HTTPException(422, "Сумма превышает доступный баланс")
                state(user, {**draft, "step": "address", "amount": amount})
                show("Адрес для выплаты", "Отправьте адрес кошелька <b>USDT TRC20</b>. Адрес другой сети не подходит.", [[("Отмена", "referrals")]])
            elif draft.get("step") == "address":
                if not finance.address_valid(value):
                    raise HTTPException(422, "Проверьте адрес USDT TRC20 и отправьте его снова")
                owner = await finance.wallet(session, user.id)
                state(user, {**draft, "step": "confirm", "address": keyring.encrypt(value), "revision": owner.revision})
                show("Подтвердите вывод", f"Сумма: <b>{finance.money(draft['amount'])} USDT</b>\nСеть: <b>TRC20</b>\n"
                    f"Адрес: <code>{value}</code>\n\nВы получите всю сумму; комиссию оплачивает Gramly.",
                    [[("Создать заявку", f"refconfirm:{draft['token']}", "balance", "success")], [("Отмена", "referrals")]])
        elif action == "refconfirm":
            draft = user.screen.get("referral_input") or {}
            if draft.get("step") != "confirm" or args != [draft.get("token")]:
                raise HTTPException(409, "Подтверждение устарело. Откройте раздел вывода заново")
            await finance.request_payout(session, settings, keyring, user, draft["amount"],
                keyring.decrypt(draft["address"]), draft["token"], draft["revision"])
            state(user, None)
            show("Заявка создана", "Сумма зарезервирована. Результат обработки придёт отдельным уведомлением.", [[("Реферальная программа", "referrals")]])
    except HTTPException as exc:
        show("Не удалось выполнить действие", escape(str(exc.detail)), [[("Реферальная программа", "referrals")]])


async def admin_route(session, settings, keyring, user, args):
    from .circles_bot import send
    if user.telegram_id != settings.circles_referral_admin_id:
        raise HTTPException(403, "Нет доступа к выплатам")
    if args[:1] == ["list"]:
        page = min(int(args[1]), 999) if len(args) > 1 and args[1].isdigit() else 0
        items = list(await session.scalars(select(ReferralPayout).where(ReferralPayout.is_test == user.is_test,
            ReferralPayout.status.in_(finance.ACTIVE)).order_by(ReferralPayout.created_at).offset(page * PAGE).limit(PAGE + 1)))
        rows = [[(f"{finance.money(row.amount_micro)} USDT · {STATUSES[row.status]}", f"refadmin:o:{row.id}:{row.revision}")] for row in items[:PAGE]]
        if len(items) > PAGE:
            rows.append([("Далее", f"refadmin:list:{page + 1}")])
        if page:
            rows.append([("Назад", f"refadmin:list:{page - 1}")])
        send(session, keyring, user.telegram_id, "<b>Заявки на вывод</b>\n\n" + ("Выберите заявку." if items else "Активных заявок нет."), rows)
        return
    if len(args) != 3 or not args[2].isdigit():
        return
    action, ident, version = args
    row = await session.get(ReferralPayout, ident)
    if not row or row.is_test != user.is_test:
        raise HTTPException(404, "Заявка не найдена")
    if action == "t":
        row = await finance.payout_action(session, settings, keyring, ident, "take", int(version), actor=f"telegram:{user.telegram_id}")
    elif action in {"r", "p", "v"}:
        if row.revision != int(version):
            raise HTTPException(409, "Заявка изменилась. Откройте её заново")
        state(user, {"step": "admin:" + action, "id": ident, "revision": row.revision})
        prompt = "Отправьте hash транзакции TRON и комиссию в USDT через пробел." if action == "p" else "Укажите причину."
        send(session, keyring, user.telegram_id, prompt, [[("Отмена", "refadmin:list:0")]])
        return
    elif action == "c":
        draft = user.screen.get("referral_input") or {}
        if draft.get("step") != "admin:confirm" or draft.get("id") != ident or draft.get("revision") != int(version):
            raise HTTPException(409, "Подтверждение устарело")
        row = await finance.payout_action(session, settings, keyring, ident, draft["action"], int(version),
            actor=f"telegram:{user.telegram_id}", reason=draft.get("reason", ""), tx_hash=draft.get("tx_hash"), fee_micro=draft.get("fee", 0))
        state(user, None)
    buttons = []
    if row.status == "requested":
        buttons = [[("Взять в работу", f"refadmin:t:{ident}:{row.revision}")], [("Отклонить", f"refadmin:r:{ident}:{row.revision}")]]
    elif row.status in {"processing", "review"}:
        buttons = [[("Подтвердить выплату", f"refadmin:p:{ident}:{row.revision}")]]
        if row.status == "processing":
            buttons.append([("На сверку", f"refadmin:v:{ident}:{row.revision}")])
    send(session, keyring, user.telegram_id, f"<b>{STATUSES[row.status]}</b>\n<code>{row.id}</code>\n"
        f"<b>{finance.money(row.amount_micro)} USDT · TRC20</b>\n<code>{keyring.decrypt(row.address_ciphertext)}</code>",
        [*buttons, [("Все заявки", "refadmin:list:0")]])


async def admin_input(session, settings, keyring, user, draft, value):
    from .circles_bot import send
    if user.telegram_id != settings.circles_referral_admin_id:
        raise HTTPException(403, "Нет доступа к выплатам")
    action = draft["step"].partition(":")[2]
    if action == "p":
        parts = value.split()
        if len(parts) != 2 or not finance.re.fullmatch(r"[a-fA-F0-9]{64}", parts[0]):
            raise HTTPException(422, "Отправьте hash из 64 символов и комиссию USDT через пробел")
        draft.update(action="paid", tx_hash=parts[0].lower(), fee=finance.micro(parts[1], zero=True))
        detail = f"Транзакция: <code>{draft['tx_hash']}</code>\nКомиссия Gramly: <b>{finance.money(draft['fee'])} USDT</b>"
    elif action in {"r", "v"} and 3 <= len(value.strip()) <= 512:
        draft.update(action="reject" if action == "r" else "review", reason=value.strip())
        detail = escape(value.strip())
    else:
        raise HTTPException(422, "Введите причину длиной от 3 до 512 символов")
    state(user, {**draft, "step": "admin:confirm"})
    send(session, keyring, user.telegram_id, "<b>Подтвердите действие по заявке</b>\n\n" + detail,
        [[("Подтвердить", f"refadmin:c:{draft['id']}:{draft['revision']}")], [("Отмена", "refadmin:list:0")]])
