"""One paid access, followed by durable cosmetic dice/text/video delivery."""
from datetime import timedelta
from json import dumps
from uuid import uuid4

from sqlalchemy import case, func, or_, select

from .circles_models import Author, Clip, ClipAccess, Customer, RandomSpin
from .models import Outbox, utcnow

ACTIVE = ("dice", "text", "video")
WAIT_SECONDS = 4


def return_buttons(user, settings):
    return [[("Случайный кружок", "notice:random", "random", "primary")]] if (
        settings.circles_random_enabled and settings.circles_direct_sales and user.screen.get("random_return")) else []


def available(user):
    from .circles_bot import visible
    return select(Clip).join(Author).where(*visible(), ~select(ClipAccess.clip_id).where(
        ClipAccess.customer_id == user.id, ClipAccess.clip_id == Clip.id).exists())


async def open_random(session, settings, keyring, user, ticket=None):
    from .circles_bot import send, shop

    if not settings.circles_random_enabled or not settings.circles_direct_sales:
        send(session, keyring, user.telegram_id, "Случайный кружок пока недоступен.")
        return
    prior = await session.get(RandomSpin, ticket) if ticket else None
    active = await session.scalar(select(RandomSpin).where(RandomSpin.customer_id == user.id,
                                                          RandomSpin.stage.in_(ACTIVE)).limit(1))
    if active or prior and prior.customer_id == user.id:
        spin = active or prior
        rows = [] if spin.stage in ACTIVE else [[("Получить выбранный кружок", f"clip:{spin.clip_id}")]]
        send(session, keyring, user.telegram_id, "Прокрутка уже запущена. Дождитесь результата." if spin.stage in ACTIVE
             else "Этот кружок уже открыт. Повторное получение бесплатно.", rows)
        return
    if ticket and ticket != user.screen.get("random_confirm"):
        send(session, keyring, user.telegram_id, "Подтверждение устарело. Откройте случайный кружок заново.",
             [[("Случайный кружок", "random")]])
        return
    clip = await session.scalar(available(user).order_by(func.random()).limit(1).with_for_update(of=Clip))
    if clip is None:
        user.screen = {**user.screen, "random_return": False, "random_confirm": None}
        send(session, keyring, user.telegram_id, "Вы уже открыли все доступные кружки. Загляните позже — появятся новые.")
        return
    if not user.views:
        user.screen = {**user.screen, "random_return": True, "random_confirm": None}
        await shop(session, keyring, user, "views", direct=True, stars=settings.circles_stars_checkout_enabled,
                   note="Для случайного кружка нужен 1 просмотр с баланса. После пополнения вернитесь к подтверждению.")
        return
    if not ticket:
        from .circles_analytics import stage
        stage(session, user, "random_confirm")
        nonce = uuid4().hex
        user.screen = {**user.screen, "random_confirm": nonce, "random_return": False}
        send(session, keyring, user.telegram_id, "Открыть случайный кружок за 1 просмотр?",
             [[("Крутить за 1 просмотр", f"spin:{nonce}", "random", "success")], [("Отмена", "randomcancel")]])
        return
    user.views -= 1
    from .circles_analytics import stage
    stage(session, user, "spin", key="spin:" + ticket, clip_id=clip.id, author_id=clip.author_id)
    user.qualified_at = user.qualified_at or utcnow()
    user.screen = {**user.screen, "random_confirm": None, "random_return": False, "random_clip": clip.id}
    session.add(ClipAccess(customer_id=user.id, clip_id=clip.id))
    # Access is durable before external I/O; history retries never spend a second view.
    dice = Outbox(chat_id=user.telegram_id, method="sendDice",
                  payload_ciphertext=keyring.encrypt(dumps({"chat_id": user.telegram_id, "emoji": "🎰"})))
    session.add(dice)
    await session.flush()
    session.add(RandomSpin(id=ticket, customer_id=user.id, clip_id=clip.id, dice_outbox_id=dice.id))
    send(session, keyring, user.telegram_id, "Выбираем случайный кружок…")


async def tick(sessions, settings, keyring):
    if not settings.circles_enabled:
        return False
    current = case((RandomSpin.stage == "dice", RandomSpin.dice_outbox_id),
                   (RandomSpin.stage == "text", RandomSpin.text_outbox_id), else_=RandomSpin.video_outbox_id)
    async with sessions() as session, session.begin():
        session.info["transport_settings"] = settings
        candidates = (await session.execute(select(RandomSpin.id, RandomSpin.customer_id).join(Customer)
            .outerjoin(Outbox, Outbox.id == current).where(RandomSpin.stage.in_(ACTIVE),
                Customer.is_test == (settings.payment_environment == "test"),
                or_(Customer.interface_bot_id == settings.interface_bot_id,
                    Customer.interface_bot_id.is_(None) if settings.interface_bot_id == settings.legacy_interface_bot_id else False),
                or_(Outbox.id.is_(None), Outbox.status.not_in(("pending", "processing"))))
            .order_by(RandomSpin.created_at, RandomSpin.id).limit(20))).all()
        for identifier, customer_id in candidates:
            # All spin writers acquire the customer first, including confirmation callbacks.
            user = await session.scalar(select(Customer).where(Customer.id == customer_id).with_for_update(skip_locked=True))
            if user is None:
                continue
            spin = await session.get(RandomSpin, identifier)
            if spin.stage not in ACTIVE:
                continue
            from .interface_transport import activated, origin
            if origin(settings, spin) != settings.interface_bot_id:
                if not activated(settings, user):
                    continue
                # Access was granted before dice. Replace only a definitely unsent continuation.
                rows = [await session.get(Outbox, ident) for ident in (spin.dice_outbox_id, spin.text_outbox_id, spin.video_outbox_id) if ident]
                if spin.stage == "video" and rows and rows[-1].status == "sent":
                    spin.stage = "done"
                    return True
                if any(row and row.status in {"processing", "unknown"} for row in rows):
                    spin.stage = "unknown"
                    return True
                spin.interface_bot_id = settings.interface_bot_id
                spin.stage = "text"
                spin.text_outbox_id = None
                session.info["transport_settings"] = settings
                return True
            field = {"dice": "dice_outbox_id", "text": "text_outbox_id", "video": "video_outbox_id"}[spin.stage]
            item = await session.get(Outbox, getattr(spin, field)) if getattr(spin, field) else None
            if item and item.status in {"pending", "processing"}:
                continue
            if spin.stage == "dice":
                spin.reveal_at = ((item.sent_at or utcnow()) + timedelta(seconds=WAIT_SECONDS)
                                  if item is None or item.status in {"sent", "unknown"} else utcnow())
                text = Outbox(chat_id=user.telegram_id, method="sendMessage", due_at=spin.reveal_at,
                              payload_ciphertext=keyring.encrypt(dumps({"chat_id": user.telegram_id,
                                  "text": "Ваш случайный кружок готов"})))
                session.add(text)
                await session.flush()
                spin.text_outbox_id, spin.stage = text.id, "text"
            elif spin.stage == "text":
                from .circles_bot import view
                request = {"customer": user, "settings": settings, "force_send": True, "random_operation": spin.id}
                session.info["circles_analytics_enabled"] = settings.circles_analytics_enabled
                session.info["circles_screen"] = request
                try:
                    await view(session, keyring, user, spin.clip_id, direct=settings.circles_direct_sales,
                               stars=settings.circles_stars_checkout_enabled)
                finally:
                    session.info.pop("circles_screen", None)
                await session.flush()
                user.screen = {**user.screen, "pending": {"id": request["row"].id, "action": "random_result"}}
                spin.video_outbox_id, spin.stage = request["row"].id, "video"
            else:
                spin.stage = "done" if item and item.status == "sent" else "unknown" if item and item.status == "unknown" else "failed"
            return True
    return False
