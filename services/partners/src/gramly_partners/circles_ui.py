"""Telegram keyboard and emoji for the buyer storefront."""

LEGAL_DOCUMENTS = {
    "/privacy": ("Политика конфиденциальности", "https://partners.gramly.tech/partners/circles/privacy.html"),
    "/terms": ("Пользовательское соглашение", "https://partners.gramly.tech/partners/circles/terms.html"),
}


def legal_document_links(command: str | None = None) -> str:
    documents = (LEGAL_DOCUMENTS[command],) if command else LEGAL_DOCUMENTS.values()
    return "\n".join(f'<a href="{url}">{title}</a>' for title, url in documents)


MENU = (
    (("Смотреть кружки", "next", "watch", "success"),),
    (("Анкеты", "authors:0"), ("Лента", "feed")),
    (("Профиль", "profile"), ("Магазин", "shop:views:0")),
)
REPLY_ACTIONS = {
    "Смотреть кружки": "next", "Смотреть анкеты": "authors:0", "Профиль": "profile",
    "Лента": "feed", "Задания": "tasks:0", "Мои покупки": "purchases:0", "Магазин": "shop:views:0",
}
MENU_ACTIONS = {label.casefold(): action for label, action in REPLY_ACTIONS.items()}

# Navigation uses NewsEmoji, reactions use MemeEmoji, and the welcome uses MickeyMouseEmoji.
# IDs and their original Unicode content were verified with getStickerSet.
EMOJI: dict[str, tuple[str, str]] = {
    "watch": ("5264919878082509254", "▶️"),
    "authors": ("5460795800101594035", "🗣️"),
    "profile": ("5461117441612462242", "🙂"),
    "feed": ("5341715473882955310", "⚙️"),
    "tasks": ("5206607081334906820", "✔️"),
    "shop": ("5229064374403998351", "🛍"),
    "next": ("5416117059207572332", "➡️"),
    "like": ("5219872564569972166", "👍"),
    "dislike": ("5352687672215225461", "👎"),
    "notice": ("5458603043203327669", "🔔"),
    "welcome": ("5402498632739996967", "👋"),
    "video": ("5348125953090403204", "▶️"),
    "see": ("5210956306952758910", "👀"),
    "react": ("5443038326535759644", "💬"),
    "down": ("5447183459602669338", "🔽"),
    "invite": ("5271604874419647061", "🔗"),
    "close": ("5210952531676504517", "❌"),
    "info": ("5334544901428229844", "ℹ️"),
    "purchases": ("5427168083074628963", "💎"),
    "support": ("5253742260054409879", "✉️"),
    "balance": ("5409048419211682843", "💵"),
    "lock": ("5296369303661067030", "🔒"),
    "open": ("5440621591387980068", "🔜"),
    "menu": ("5416041192905265756", "🏠"),
    "stars": ("5438496463044752972", "⭐️"),
    "random": ("5915833712368424979", "🎰"),  # Verified animated DMJSlotMachine2 icon.

}
ACTION_ICONS = {
    "next": "next", "author": "authors", "authors": "authors", "reveal": "authors",
    "more": "video", "like": "like", "dislike": "dislike", "clip": "video", "history": "see",
    "profile": "profile", "feed": "feed", "tasks": "tasks", "task": "lock", "claim": "tasks",
    "shop": "shop", "purchases": "purchases", "reveals": "authors", "invite": "invite",
    "notices": "notice", "on": "notice", "off": "close", "close": "close", "support": "support",
    "faq": "info", "rules": "info", "reminder": "open", "menu": "menu", "trialbuy": "purchases",
    "random": "random", "spin": "random", "randomcancel": "close",
    "referrals": "invite", "refhistory": "purchases", "refpayments": "balance", "refwithdraw": "balance",
    "buy": "shop", "pay": "shop", "offer": "shop", "bought": "purchases", "skip": "next",
    "profiletext": "authors", "filter": "feed", "alt_feed": "feed",
}


def emoji(role):
    identifier, fallback = EMOJI[role]
    return f'<tg-emoji emoji-id="{identifier}">{fallback}</tg-emoji>'


def payment_message(title, detail, *, icon="balance"):
    return {"text": f"{emoji(icon)} <b>{title}</b>\n\n{detail}", "parse_mode": "HTML"}


def invoice_message(order_id, url, detail):
    from .payments import _invoice_markup
    buttons = _invoice_markup(url)
    buttons["inline_keyboard"].append([{**keyboard_button("Отменить", "close", "danger"),
                                       "callback_data": f"circles:cancelinvoice:{order_id}"}])
    return {**payment_message("Счёт", detail + "\n\nНажмите кнопку ниже, чтобы перейти к оплате."),
            "_circles_invoice": order_id, "reply_markup": buttons}


def keyboard_button(label, icon=None, style=None):
    result = {"text": label}
    if icon:
        result["icon_custom_emoji_id"] = EMOJI[icon][0]
    if style:
        result["style"] = style
    return result


def menu(*, direct=False, random_enabled=False, referrals_enabled=False, tasks_enabled=False):
    shortcut = ("Мои покупки", "purchases:0") if direct else ("Задания", "tasks:0")
    rows = [*MENU]
    if random_enabled:
        rows.insert(1, [("Случайный кружок", "random", "random", "primary")])
    if referrals_enabled:
        rows.append([("Реферальная программа", "referrals", "invite", None)])
    if direct and tasks_enabled:
        rows.append([("Задания · бесплатные просмотры", "tasks:0", "tasks", None)])
    return markup([*rows, [shortcut]])


def markup(rows, *, navigation=False):
    if navigation and not any(action in {"menu", "close"} for row in rows for _, action, *_ in row):
        rows = [*rows, [("В меню", "menu")]]
    buttons = []
    for row in rows:
        line = []
        for label, action, *appearance in row:
            icon, style = appearance or (ACTION_ICONS.get(action.partition(":")[0], "open"), None)
            target = {"url": action} if action.startswith("https://t.me/") else {"callback_data": f"circles:{action}"}
            line.append({**keyboard_button(label, icon, style), **target})
        buttons.append(line)
    return {"inline_keyboard": buttons}
