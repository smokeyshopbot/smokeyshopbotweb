"""Shared identifiers and proof for the Telegram website sign-in flow."""
import hashlib
import hmac
import re


CHALLENGE = 'telegram_web'
TICKET = 'telegram_web_ticket'
TOKEN = re.compile(r'[A-Za-z0-9_-]{32}')
CODE = re.compile(r'[0-9]{4}')
LIFETIME_MINUTES = 5
MAX_ATTEMPTS = 3


def digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def proof(bot_token, challenge_id, code):
    return hmac.new(bot_token.encode(), f'web-login:v1:{challenge_id}:{code}'.encode(), hashlib.sha256).hexdigest()
