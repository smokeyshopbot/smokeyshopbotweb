"""Shared background pacing across WebAdmin and the Telegram bot.

Interactive commands do not use this budget. No paid broadcasts are enabled.
"""
import asyncio
import os
import threading
from collections import deque
import time
import uuid
from contextlib import contextmanager, asynccontextmanager
from datetime import datetime, timezone, timedelta

from pymongo.errors import DuplicateKeyError

# Conservative default leaves MongoDB Free headroom for purchases and commands.
try:
    BACKGROUND_MESSAGES_PER_SECOND = max(1, min(25, int(os.getenv("BACKGROUND_MESSAGES_PER_SECOND", "5"))))
except ValueError:
    BACKGROUND_MESSAGES_PER_SECOND = 5
_ticket_lock = threading.Lock()
_ticket_pools = {}
_async_ticket_pools = {}
_rate_cache = {}
_rate_lock = threading.Lock()
RATE_KEY = "background_messages_per_second"
RATE_CACHE_SECONDS = 2.0
CHAT_INTERVAL_SECONDS = 1.05
GROUP_INTERVAL_SECONDS = 3.1
GLOBAL_KEY = "background_send_slot"
# UTC tickets are shared between services. A late ticket is discarded instead
# of being fired next to newer tickets. At 25/s, this window is < one slot.
START_LAG = timedelta(milliseconds=24)
INITIAL_LEAD = timedelta(milliseconds=110)
_pause_lock = threading.Lock()
_local_pauses = {}


def validate_rate(value):
    try:
        rate = int(str(value).strip())
    except (ValueError, TypeError):
        raise ValueError("Background messages per second must be a whole number between 1 and 25.") from None
    if not 1 <= rate <= 25:
        raise ValueError("Background messages per second must be between 1 and 25.")
    return rate


def _saved_rate(row):
    try:
        return validate_rate((row.get("value") or {}).get(RATE_KEY))
    except (ValueError, AttributeError):
        return BACKGROUND_MESSAGES_PER_SECOND


def _cached_rate(database):
    from utils.data_guard import raw_database
    raw = raw_database(database)
    with _rate_lock:
        entry = _rate_cache.get(id(raw))
        if entry and entry[0] is raw and time.monotonic() - entry[1] < RATE_CACHE_SECONDS:
            return entry[2]
    return None


def invalidate_rate(database):
    from utils.data_guard import raw_database
    with _rate_lock:
        _rate_cache.pop(id(raw_database(database)), None)


def _remember_rate(database, rate):
    from utils.data_guard import raw_database
    raw = raw_database(database)
    with _rate_lock:
        if len(_rate_cache) >= 64:
            _rate_cache.clear()
        _rate_cache[id(raw)] = (raw, time.monotonic(), rate)
    return rate


def effective_rate(database):
    rate = _cached_rate(database)
    if rate is None:
        row = database.settings.find_one({"key": "secret_settings"}, {"value." + RATE_KEY: 1}) or {}
        rate = _remember_rate(database, _saved_rate(row))
    return rate


async def effective_rate_async(database):
    rate = _cached_rate(database)
    if rate is None:
        row = await database.settings.find_one({"key": "secret_settings"}, {"value." + RATE_KEY: 1}) or {}
        rate = _remember_rate(database, _saved_rate(row))
    return rate


def now():
    return datetime.now(timezone.utc)


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class NotificationDeferred(Exception):
    """No HTTP send was attempted; retry later without consuming an attempt."""
    def __init__(self, seconds):
        self.retry_after = max(0.01, float(seconds))
        super().__init__("Background delivery is waiting for a sending slot")


def pause_delay(row):
    until = (row or {}).get("until")
    return max(0.0, (utc(until) - now()).total_seconds()) if until else 0.0


async def notifications_paused(database):
    return bool(pause_delay(await database.delivery_control.find_one({"key": "telegram_pause"})))


async def pause_notifications(database, seconds):
    seconds = seconds.total_seconds() if isinstance(seconds, timedelta) else float(seconds)
    await database.delivery_control.update_one({"key": "telegram_pause"},
        {"$max": {"until": observe_pause(database, seconds)}}, upsert=True)
    return max(1, seconds)


def _chat_key(chat_id):
    return "background_chat:" + str(chat_id).lower()


def _chat_query(key, current):
    return {"key": key, "$and": [
        {"$or": [{"lease_until": {"$lte": current}}, {"lease_until": {"$exists": False}}]},
        {"$or": [{"next_at": {"$lte": current}}, {"next_at": {"$exists": False}}]}]}


def _chat_fields(owner, current):
    return {"$set": {"owner": owner, "lease_until": current + timedelta(minutes=5),
                     "expires_at": current + timedelta(hours=24)}}


def _chat_delay(row):
    current = now()
    # A busy in-flight request may finish soon. Never postpone it for five minutes.
    retry = current + timedelta(seconds=0.1)
    if row.get("next_at"):
        retry = max(retry, utc(row["next_at"]))
    return max(0.01, (retry - current).total_seconds())


def _global_reservation(row, count=1, rate=None):
    current = now()
    previous = row.get("next_at")
    slot = utc(previous) if previous and utc(previous) >= current else current + INITIAL_LEAD
    if slot > current + timedelta(seconds=5):
        raise NotificationDeferred(0.1)
    query = {"key": GLOBAL_KEY, "next_at": previous} if previous else {
        "key": GLOBAL_KEY, "next_at": {"$exists": False}}
    return query, {"$set": {"next_at": slot + timedelta(seconds=count / (rate or BACKGROUND_MESSAGES_PER_SECOND))}}, slot


def _block_size(rate):
    # About half a second worth of tickets paid for by one Mongo CAS. The
    # shared next_at still advances by exactly one interval for each ticket.
    return max(4, min(16, (rate + 1) // 2))


def observe_pause(database, seconds):
    from utils.data_guard import raw_database
    raw = raw_database(database)
    until = now() + timedelta(seconds=max(1.0, float(seconds)))
    with _pause_lock:
        if len(_local_pauses) >= 128:
            _local_pauses.clear()
        row = _local_pauses.get(id(raw))
        if row and row[0] is raw:
            until = max(until, row[1])
        _local_pauses[id(raw)] = (raw, until)
    return until


def local_pause(database):
    from utils.data_guard import raw_database
    raw = raw_database(database)
    with _pause_lock:
        row = _local_pauses.get(id(raw))
        return pause_delay({'until': row[1]}) if row and row[0] is raw else 0.0


def publish_pause(database, seconds):
    database.delivery_control.update_one({"key": "telegram_pause"},
        {"$max": {"until": observe_pause(database, seconds)}}, upsert=True)


def _cooldown(chat_id, group):
    return GROUP_INTERVAL_SECONDS if group or str(chat_id).startswith(("-", "@")) else CHAT_INTERVAL_SECONDS



def _tickets(database):
    from utils.data_guard import raw_database
    key = id(raw_database(database))
    if len(_ticket_pools) > 64:
        _ticket_pools.clear()
    existing = _ticket_pools.get(key)
    raw = raw_database(database)
    if existing is None or existing[0] is not raw:
        existing = (raw, deque())
        _ticket_pools[key] = existing
    return existing[1]


def _reserve_start(database):
    with _ticket_lock:
        rate = effective_rate(database)
        tickets = _tickets(database)
        while tickets and (tickets[0][0] + START_LAG < now() or tickets[0][1] != rate):
            tickets.popleft()  # Unused old tickets cannot turn into a later burst.
        if tickets:
            return tickets.popleft()[0]
        for _ in range(50):
            row = database.delivery_control.find_one({"key": GLOBAL_KEY}) or {}
            count = _block_size(rate)
            query, update, slot = _global_reservation(row, count, rate)
            try:
                database.delivery_control.update_one(query, update, upsert=True)
                tickets.extend((slot + timedelta(seconds=i / rate), rate) for i in range(1, count))
                return slot
            except DuplicateKeyError:
                continue
        raise NotificationDeferred(0.1)


async def _reserve_start_async(database):
    # Separate local ticket blocks share the same cross-service MongoDB counter.
    from utils.data_guard import raw_database
    key = (id(raw_database(database)), asyncio.get_running_loop())
    if len(_async_ticket_pools) > 64:
        _async_ticket_pools.clear()
    lock, tickets = _async_ticket_pools.setdefault(key, (asyncio.Lock(), deque()))
    async with lock:
        rate = await effective_rate_async(database)
        while tickets and (tickets[0][0] + START_LAG < now() or tickets[0][1] != rate):
            tickets.popleft()
        if tickets:
            return tickets.popleft()[0]
        for _ in range(50):
            row = await database.delivery_control.find_one({"key": GLOBAL_KEY}) or {}
            count = _block_size(rate)
            query, update, slot = _global_reservation(row, count, rate)
            try:
                await database.delivery_control.update_one(query, update, upsert=True)
                tickets.extend((slot + timedelta(seconds=i / rate), rate) for i in range(1, count))
                return slot
            except DuplicateKeyError:
                continue
        raise NotificationDeferred(0.1)

def pace_transport(database, pause_loader=None, *, final_pause_loader=None, waited=None):
    # Only durable job preparation runs before this gate. No per-message
    # database writes should sit between the global slot and the HTTP request.
    load = pause_loader or (lambda: database.delivery_control.find_one({"key": "telegram_pause"}))
    finish = final_pause_loader or load
    for _ in range(8):
        delay = max(local_pause(database), pause_delay(load()))
        if delay:
            raise NotificationDeferred(delay)
        slot = _reserve_start(database)
        # Refresh a long reservation early enough to avoid a Mongo query in
        # the final ticket window. The latest local 429 is checked every time.
        while True:
            delay = max(0.0, (slot - now()).total_seconds())
            if not delay:
                break
            started = time.monotonic()
            time.sleep(min(.14, delay))
            if waited:
                waited(time.monotonic() - started)
            if now() < slot - timedelta(milliseconds=110):
                paused = max(local_pause(database), pause_delay(load()))
                if paused:
                    raise NotificationDeferred(paused)
        delay = max(local_pause(database), pause_delay(finish()))
        if delay:
            raise NotificationDeferred(delay)
        if now() <= slot + START_LAG:
            return
    raise NotificationDeferred(.1)


@contextmanager
def notification_slot(database, chat_id, *, group=False, pause_loader=None, final_pause_loader=None, reservation=None, before_start=None, waited=None):
    """Keep one delivery in flight per chat; reserve a globally paced start."""
    delay = max(local_pause(database), pause_delay(pause_loader() if pause_loader else database.delivery_control.find_one({"key": "telegram_pause"})))
    if delay:
        raise NotificationDeferred(delay)
    key, owner, entered = _chat_key(chat_id), uuid.uuid4().hex, False
    if reservation is not None:
        if reservation.chat_id != chat_id:
            raise RuntimeError("Chat reservation does not match its notification")
        if not reservation.valid():
            raise NotificationDeferred(.1)
    else:
        try:
            database.delivery_control.update_one(_chat_query(key, now()), _chat_fields(owner, now()), upsert=True)
        except DuplicateKeyError:
            row = database.delivery_control.find_one({"key": key}) or {}
            raise NotificationDeferred(_chat_delay(row)) from None
    try:
        if before_start is not None and not before_start():
            raise NotificationDeferred(.1)
        pace_transport(database, pause_loader, final_pause_loader=final_pause_loader, waited=waited)
        if reservation is not None and not reservation.valid():
            raise NotificationDeferred(.1)
        entered = True
        yield
    finally:
        fields = {"$unset": {"owner": "", "lease_until": ""}}
        if entered:
            fields["$set"] = {"next_at": now() + timedelta(seconds=_cooldown(chat_id, group))}
        if reservation is not None:
            reservation.release(entered)
        else:
            database.delivery_control.update_one({"key": key, "owner": owner}, fields)


@asynccontextmanager
async def notification_slot_async(database, chat_id, *, group=False):
    """Async counterpart using the same MongoDB keys and allocation rules."""
    key, owner, entered = _chat_key(chat_id), uuid.uuid4().hex, False
    waiting_since, backoff = time.monotonic(), 0.25
    while True:
        delay = pause_delay(await database.delivery_control.find_one({"key": "telegram_pause"}))
        if delay:
            raise NotificationDeferred(delay)
        try:
            await database.delivery_control.update_one(_chat_query(key, now()), _chat_fields(owner, now()), upsert=True)
            break
        except DuplicateKeyError:
            row = await database.delivery_control.find_one({"key": key}) or {}
            if row.get("lease_until") and utc(row["lease_until"]) > now():
                if time.monotonic() - waiting_since >= 2:
                    raise NotificationDeferred(_chat_delay(row)) from None
                await asyncio.sleep(backoff)
                backoff = min(1.0, backoff * 2)
            else:
                # A known cooldown needs one wait, not four MongoDB probes/second.
                await asyncio.sleep(_chat_delay(row))
    try:
        for _ in range(8):
            delay = max(local_pause(database), pause_delay(await database.delivery_control.find_one({"key": "telegram_pause"})))
            if delay:
                raise NotificationDeferred(delay)
            # The remote check happens before reserving a timed start so Mongo
            # latency cannot turn multiple expired slots into a burst.
            slot = await _reserve_start_async(database)
            delay = max(0.0, (slot - now()).total_seconds())
            while delay > .16:
                await asyncio.sleep(.14)
                paused = max(local_pause(database), pause_delay(await database.delivery_control.find_one({"key": "telegram_pause"})))
                if paused:
                    raise NotificationDeferred(paused)
                delay = max(0.0, (slot - now()).total_seconds())
            if delay:
                await asyncio.sleep(delay)
            delay = local_pause(database)
            if delay:
                raise NotificationDeferred(delay)
            if now() <= slot + START_LAG:
                break
        else:
            raise NotificationDeferred(.1)
        entered = True
        yield
    finally:
        fields = {"$unset": {"owner": "", "lease_until": ""}}
        if entered:
            fields["$set"] = {"next_at": now() + timedelta(seconds=_cooldown(chat_id, group))}
        await database.delivery_control.update_one({"key": key, "owner": owner}, fields)


class BackgroundBot:
    """Pace background calls only; callbacks and normal bot replies stay immediate."""
    def __init__(self, bot, database):
        self.bot, self.database = bot, database

    def __getattr__(self, name):
        target = getattr(self.bot, name)
        if name not in {"send_message", "send_poll", "edit_message_text", "stop_poll", "send_document"}:
            return target
        async def call(*args, **kwargs):
            chat_id = kwargs.get("chat_id", args[0] if args else None)
            async with notification_slot_async(self.database, chat_id):
                return await target(*args, **kwargs)
        return call
