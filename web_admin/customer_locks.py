"""The same buyer mutex coordinates website setup, checkout and account combining."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import uuid
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError


@contextmanager
def buyer_locks(db, user_ids):
    owner, held = uuid.uuid4().hex, []
    try:
        for uid in sorted(set(int(value) for value in user_ids)):
            key, current = 'buyer:' + str(uid), datetime.now(timezone.utc)
            try:
                db.api_purchase_locks.find_one_and_update({'key': key, '$or': [
                    {'expires_at': {'$lte': current}}, {'expires_at': {'$exists': False}}]},
                    {'$set': {'owner': owner, 'expires_at': current + timedelta(minutes=10)}},
                    upsert=True, return_document=ReturnDocument.AFTER)
            except DuplicateKeyError:
                raise ValueError('Another account operation is processing. Please try again shortly.') from None
            held.append(key)
        yield
    finally:
        for key in held: db.api_purchase_locks.delete_one({'key': key, 'owner': owner})
