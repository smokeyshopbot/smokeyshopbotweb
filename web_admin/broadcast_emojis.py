"""Use Telegram's own base glyph for custom emoji in queued broadcasts."""

from collections import OrderedDict
from hashlib import sha256
import html
import re
from threading import Lock
from time import monotonic

from requests import RequestException
from utils.message_emojis import is_emoji


# The broadcast renderer emits only these tags, after escaping the editor text.
TAG = re.compile(r'<tg-emoji emoji-id="([1-9][0-9]{0,19})">([^<]*)</tg-emoji>')


class BroadcastEmojis:
    def __init__(self):
        self.lock = Lock()
        self.cache = OrderedDict()
        self.lookup_pause = {}
        self.warnings = OrderedDict()
        self.warning_lock = Lock()

    def _metadata(self, fingerprint, ids, fetch):
        # A single worker resolves missing IDs while the others reuse the result.
        # The Telegram call has a short timeout, and no database writes are needed.
        with self.lock:
            now = monotonic()
            known = {}
            for identifier in ids:
                key = (fingerprint, identifier)
                row = self.cache.get(key)
                if row and row[0] > now:
                    known[identifier] = row[1]
                    self.cache.move_to_end(key)
            missing = ids - known.keys()
            if missing and self.lookup_pause.get(fingerprint, 0) <= now:
                # Telegram accepts at most 200 IDs in one request.
                requested = set(sorted(missing)[:200])
                try:
                    records = fetch(sorted(requested))
                except (RequestException, ValueError):
                    records = None
                if isinstance(records, list):
                    found = {row.get('custom_emoji_id'): row.get('emoji') for row in records
                             if isinstance(row, dict) and isinstance(row.get('custom_emoji_id'), str)}
                    for identifier in requested:
                        # None means Telegram did not recognize the ID. An empty
                        # string means Telegram recognized it but gave no usable glyph.
                        base = found.get(identifier)
                        base = (base if is_emoji(base) else '') if identifier in found else None
                        known[identifier] = base
                        key = (fingerprint, identifier)
                        self.cache[key] = (monotonic() + (3600 if base else 300), base)
                        self.cache.move_to_end(key)
                    while len(self.cache) > 1024:
                        self.cache.popitem(last=False)
                else:
                    # A timeout, 429 or invalid response does not invalidate IDs.
                    self.lookup_pause = {key: until for key, until in self.lookup_pause.items() if until > now}
                    self.lookup_pause[fingerprint] = monotonic() + 20
            return known

    def prepare(self, text, token, fetch):
        ids = {match[1] for match in TAG.finditer(text)}
        if not ids:
            return text, 0, 0
        known = self.base_emojis(ids, token, fetch)
        expected = 0

        def replace(match):
            identifier, fallback = match.groups()
            if identifier in known and known[identifier] is None:
                return fallback
            nonlocal expected
            expected += 1
            base = known.get(identifier)
            if not base:
                return match.group()
            return f'<tg-emoji emoji-id="{identifier}">{html.escape(base)}</tg-emoji>'

        return TAG.sub(replace, text), expected, sum(base is None for base in known.values())

    def base_emojis(self, ids, token, fetch):
        return self._metadata(sha256(token.encode()).digest(), ids, fetch) if ids else {}

    def warn_once(self, logger, batch, target, event, message, *args):
        key = (batch, target, event)
        with self.warning_lock:
            if key in self.warnings:
                return
            self.warnings[key] = True
            while len(self.warnings) > 256:
                self.warnings.popitem(last=False)
        logger.warning(message, *args)
