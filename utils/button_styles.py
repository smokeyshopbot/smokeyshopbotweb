"""Telegram's native inline button colors, independent of premium emojis."""

from telegram import InlineKeyboardButton

STYLE_DANGER = STYLE_BACK = "danger"
STYLE_PRIMARY = STYLE_MENU = "primary"
STYLE_SUCCESS = STYLE_BUY = "success"


def styled_button(text: str, style: str, **action) -> InlineKeyboardButton:
    # PTB 21.5 serializes api_kwargs as top-level Bot API fields, including style.
    return InlineKeyboardButton(text, api_kwargs={"style": style}, **action)


def product_stock_count(product: dict) -> int:
    # The shop supplies available_stock after accounting for reservations and vendor stock.
    return int(product.get("available_stock", len(product.get("stock", []) or [])) or 0)


def product_stock_style(product: dict) -> str:
    # A set-up vendor or an open preorder does not mean units are available now.
    return STYLE_BUY if product.get("enabled", True) and product_stock_count(product) > 0 else STYLE_BACK
