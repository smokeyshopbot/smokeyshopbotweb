"""One request-boundary hook covers sends, edits, captions and keyboard updates."""
import asyncio
from collections import OrderedDict
import time
from utils.update_context import record_timing
from telegram.ext import ExtBot
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from utils.message_emojis import bare_emoji_ids, is_emoji
from utils.premium_emojis import OUTPUT_METHODS, transform_payload, emoji_rejected, plain_product_payload

class PremiumEmojiBot(ExtBot):
    __slots__ = ('_emoji_base_lock', '_emoji_base_cache', '_emoji_base_pause')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._emoji_base_lock = asyncio.Lock()
        self._emoji_base_cache = OrderedDict()
        self._emoji_base_pause = 0.0

    async def _resolve_emoji_bases(self, ids):
        if not ids:
            return {}
        async with self._emoji_base_lock:
            now = time.monotonic()
            cached = self._emoji_base_cache
            known = {uid: cached[uid][1] for uid in ids if uid in cached and cached[uid][0] > now}
            missing = sorted(ids - known.keys())[:200]
            if missing and now >= self._emoji_base_pause:
                # Only optional placeholders need this lookup. Share an in-flight
                # fetch across users, and do not block sends on a failed lookup.
                try:
                    stickers = await asyncio.wait_for(self.get_custom_emoji_stickers(missing), timeout=2)
                except RetryAfter as error:
                    self._emoji_base_pause = time.monotonic() + max(20, float(error.retry_after))
                except (TelegramError, TimeoutError):
                    self._emoji_base_pause = time.monotonic() + 20
                else:
                    found = {sticker.custom_emoji_id: sticker.emoji for sticker in stickers if is_emoji(sticker.emoji)}
                    for uid in missing:
                        base = found.get(uid, '')
                        cached[uid] = (time.monotonic() + (3600 if base else 300), base)
                        cached.move_to_end(uid)
                        known[uid] = base
                    while len(cached) > 1024:
                        cached.popitem(last=False)
            return known

    async def _emoji_settings(self):
        import database
        return await database.get_secret_settings()

    async def _emoji_do_post(self, endpoint, data, **kwargs):
        if endpoint not in OUTPUT_METHODS:
            return await super()._do_post(endpoint=endpoint, data=plain_product_payload(endpoint, data), **kwargs)
        try:
            settings = await self._emoji_settings()
        except Exception:
            settings = {}
        bases = {}
        if str(settings.get('premium_emojis_enabled', '0')) in {'1', 'True'}:
            bases = await self._resolve_emoji_bases(bare_emoji_ids(endpoint, data))
        payload, changed = transform_payload(endpoint, data, settings, emoji_bases=bases)
        try:
            return await super()._do_post(endpoint=endpoint, data=payload, **kwargs)
        except (BadRequest, Forbidden) as error:
            if not changed or not emoji_rejected(error):
                raise
            # An explicit Telegram 400/403 is a rejection, so this cannot duplicate
            # an acknowledged send. Timeouts and rate limits are never retried here.
            return await super()._do_post(endpoint=endpoint, data=plain_product_payload(endpoint, data), **kwargs)

    async def _do_post(self, endpoint, data, **kwargs):
        started = time.monotonic()
        try:
            return await self._emoji_do_post(endpoint, data, **kwargs)
        finally:
            record_timing('telegram:' + endpoint, time.monotonic() - started)
