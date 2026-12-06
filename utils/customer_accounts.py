"""Email-only customer IDs occupy an internal range outside Telegram's ID space."""
import secrets

WEB_ACCOUNT_MIN = 1 << 60


def website_only_id(value):
    try:
        return int(value) >= WEB_ACCOUNT_MIN
    except (TypeError, ValueError):
        return False


def new_customer_id():
    return WEB_ACCOUNT_MIN + secrets.randbits(50)
