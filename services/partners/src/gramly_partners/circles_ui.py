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
    (("Смотреть анкеты", "authors:0", "authors", None), ("Профиль", "profile", "profile", None)),
    (("Лента", "feed", "feed", None), ("Задания", "tasks:0", "tasks", None)),
    (("Магазин", "shop:views:0", "shop", "success"),),
)
REPLY_ACTIONS = {label: action for row in MENU for label, action, _, _ in row}
REPLY_ACTIONS["Мои покупки"] = "purchases:0"
MENU_ACTIONS = {label.casefold(): action for label, action in REPLY_ACTIONS.items()}

# Custom emoji IDs checked against the Telegram sets supplied for the storefront.
EMOJI = {
    "watch": ("5866430606233046609", "🎬"),
    "authors": ("5936017305585586269", "🪪"),
    "profile": ("5818715087237549366", "👤"),
    "feed": ("5818705028424141605", "⚙️"),
    "tasks": ("6032949275732742941", "🎯"),
    "shop": ("5978909017961927035", "⭐️"),
    "next": ("5260450573768990626", "➡️"),
    "like": ("5978637417115029380", "👍"),
    "dislike": ("5888789252493283486", "👎"),
    "notice": ("5818953372023131792", "🔔"),
    "welcome": ("5188308218551475917", "🐾"),
    "video": ("5882002216323125435", "🎥"),
    "see": ("5818845400840277279", "👀"),
    "react": ("5436275462441542596", "💟"),
    "down": ("5875008416132370818", "🔽"),
    "invite": ("5258513401784573443", "👥"),
    "male": ("5429564911048992647", "🚹"),
    "female": ("5429474729620677471", "🚺"),
    "close": ("5980953710157632545", "❌"),
    "info": ("5258503720928288433", "ℹ️"),
    "purchases": ("5280962371207077415", "💎"),
    "support": ("5985817223749439505", "✉️"),
    "balance": ("5258368777350816286", "🪙"),
    "lock": ("5258476306152038031", "🔒"),
    "open": ("5776428312414917091", "⭕️"),
}
ACTION_ICONS = {
    "next": "next", "author": "authors", "authors": "authors", "reveal": "authors",
    "more": "video", "like": "like", "dislike": "dislike", "clip": "video", "history": "see",
    "profile": "profile", "feed": "feed", "tasks": "tasks", "task": "lock", "claim": "tasks",
    "shop": "shop", "purchases": "purchases", "reveals": "authors", "invite": "invite",
    "notices": "notice", "on": "notice", "off": "close", "close": "close", "support": "support",
    "faq": "info", "rules": "info", "reminder": "open",
}


def emoji(role):
    identifier, fallback = EMOJI[role]
    return f'<tg-emoji emoji-id="{identifier}">{fallback}</tg-emoji>'


def keyboard_button(label, icon=None, style=None):
    result = {"text": label}
    if icon:
        result["icon_custom_emoji_id"] = EMOJI[icon][0]
    if style:
        result["style"] = style
    return result


def menu(*, direct=False):
    return {
        "keyboard": [[keyboard_button("Мои покупки", "shop", style) if direct and label == "Задания"
                      else keyboard_button(label, icon, style) for label, _, icon, style in row] for row in MENU],
        "resize_keyboard": True, "is_persistent": True,
    }


def markup(rows):
    buttons = []
    for row in rows:
        line = []
        for label, action, *appearance in row:
            icon, style = appearance or (ACTION_ICONS.get(action.partition(":")[0]), None)
            line.append({**keyboard_button(label, icon, style), "callback_data": f"circles:{action}"})
        buttons.append(line)
    return {"inline_keyboard": buttons}
