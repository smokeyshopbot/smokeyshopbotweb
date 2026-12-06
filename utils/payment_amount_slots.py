"""Shared short leases close the gap between selecting and saving a payment amount."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
import secrets
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError


def candidates(amount):
    value = Decimal(str(amount))
    if not value.is_finite() or value <= 0: raise ValueError('Invalid payment amount')
    base = value.quantize(Decimal('0.01'), rounding=ROUND_CEILING)
    suffixes = list(range(1, 100))
    secrets.SystemRandom().shuffle(suffixes)
    return [base + Decimal(i) / 1000 for i in suffixes]


def slot(amount):
    current = datetime.now(timezone.utc)
    return ({'_id': format(Decimal(str(amount)), '.3f'), 'expires_at': {'$lte': current}},
            {'$set': {'expires_at': current + timedelta(seconds=60)}})


def claim(db, amount):
    query, update = slot(amount)
    try:
        return bool(db.payment_amount_slots.find_one_and_update(query, update, upsert=True, return_document=ReturnDocument.AFTER))
    except DuplicateKeyError: return False


async def claim_async(db, amount):
    query, update = slot(amount)
    try:
        return bool(await db.payment_amount_slots.find_one_and_update(query, update, upsert=True, return_document=ReturnDocument.AFTER))
    except DuplicateKeyError: return False


def generate(db, amount):
    active = {Decimal(str(r['unique_usdt'])).quantize(Decimal('0.001')) for r in db.pending_payments.find(
        {'status': {'$in': ['waiting', 'upi_submitted', 'binance_submitted', 'usdt_manual_submitted']}, 'unique_usdt': {'$gt': 0}}, {'unique_usdt': 1})}
    for value in candidates(amount):
        if value not in active and claim(db, value): return float(value)
    raise ValueError('Exact payment amounts are busy. Please try again in a minute.')

