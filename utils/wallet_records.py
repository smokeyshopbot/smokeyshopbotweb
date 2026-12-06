"""One paged history of actual wallet movements and uncredited payment requests.

This module reads evidence; it never calculates or changes a customer's funds.
The union is filtered and paginated on MongoDB, before history leaves the server.
"""
import re
from datetime import datetime, timezone


def short_adjustment_ref(reference):
    """Short display ID; retain the full reference for ledger lookups."""
    match = re.fullmatch(r'(?:admin-|admin_wallet_)([0-9a-fA-F]{8}|[0-9a-fA-F]{32})', reference)
    return match[1][:8].upper() if match else reference


def context(reference, source, delta):
    reference = str(reference or '')
    delta = float(delta)
    for prefix in ('api-purchase-', 'api-refund-', 'refund-', 'order-'):
        if reference.startswith(prefix):
            return {'order_id': reference[len(prefix):], 'activity_kind': 'refund' if 'refund' in prefix else 'purchase'}
    return {'activity_kind': 'adjustment' if source == 'admin_adjustment' else 'coupon' if source == 'coupon' else
            'topup' if source in {'topup', 'website_funding'} else 'credit' if delta > 0 else 'debit'}


LABELS = {
    'en': {'purchase': 'Payment for order', 'refund': 'Refund for order', 'topup': 'Wallet top-up',
           'coupon': 'Coupon reward', 'adjustment': 'Admin adjustment', 'credit': 'Funds added', 'debit': 'Funds deducted',
           'payment': 'Top-up payment request'},
    'es': {'purchase': 'Pago del pedido', 'refund': 'Reembolso del pedido', 'topup': 'Recarga del monedero',
           'coupon': 'Recompensa de cupón', 'adjustment': 'Ajuste del administrador', 'credit': 'Fondos añadidos',
           'debit': 'Fondos descontados', 'payment': 'Solicitud de recarga'},
}


def label(row, lang='en'):
    texts = LABELS.get(lang, LABELS['en'])
    text = texts.get(row.get('activity_kind'), texts['payment'])
    return text + (' #' + str(row['order_id']) if row.get('order_id') else '')


def normalize(row):
    row = dict(row)
    if row.get('_wallet_record') == 'movement':
        row.update(context(row.get('reference'), row.get('source'), float(row.get('delta') or 0)),
            ref_id=row.get('reference', ''), method=row.get('source', ''), status='completed',
            load_amount=abs(float(row.get('delta') or 0)), wallet_balance_after=row.get('after'))
    else:
        credited = row.get('status') == 'completed' or bool(row.get('wallet_credited_at'))
        amount = float(row.get('load_amount') or row.get('expected_inr') or row.get('expected_usdt') or 0)
        row['currency'] = row.get('currency') or ('inr' if row.get('method') == 'upi' or
            (row.get('expected_inr') and not row.get('expected_usdt')) else 'usdt')
        row['load_amount'] = amount
        adjustment = row.get('admin_wallet_adjustment') or row.get('method') in {'admin_add', 'admin_remove'}
        row.update(activity_kind='adjustment' if adjustment else 'coupon' if row.get('method') == 'coupon'
                   else 'topup' if credited else 'payment',
                   delta=(-amount if row.get('admin_wallet_action') == 'remove' else amount) if credited else None)
    reference = row.get('ref_id') or ''
    row['display_ref_id'] = short_adjustment_ref(reference) if row['activity_kind'] == 'adjustment' else reference
    return row


def normalized_date():
    field = '$created_at'
    kind = {'$type': field}
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return {'$switch': {'branches': [
        {'case': {'$eq': [kind, 'date']}, 'then': field},
        {'case': {'$in': [kind, ['int', 'long', 'double', 'decimal']]}, 'then': {
            '$toDate': {'$cond': [{'$gt': [field, 100000000000]}, field, {'$multiply': [field, 1000]}]}}},
        {'case': {'$eq': [kind, 'string']}, 'then': {'$dateFromString': {
            'dateString': {'$replaceAll': {'input': field, 'find': ' UTC', 'replacement': 'Z'}},
            'onError': epoch, 'onNull': epoch}}}], 'default': epoch}}


def pipeline(uid, *, skip=0, limit=20, count=False):
    uid = int(uid)
    # Legacy website credits use their original durable reference. Newer rows
    # also have wallet_event_id, preserving deduplication after account combining.
    legacy_reference = {'$cond': [{'$ne': [{'$ifNull': ['$legacy_funding_id', None]}, None]},
        {'$concat': ['website-funding:', {'$toString': '$legacy_funding_id'}]},
        {'$cond': [{'$ne': [{'$ifNull': ['$coupon_redemption_id', None]}, None]},
            {'$concat': ['coupon-', '$coupon_redemption_id']}, {'$concat': ['topup-', '$ref_id']}]}]}
    payments = [
        {'$match': {'user_id': uid, 'pay_type': 'wallet'}},
        {'$project': {key: 1 for key in ('user_id', 'ref_id', 'method', 'currency', 'load_amount', 'expected_inr',
            'expected_usdt', 'status', 'created_at', 'wallet_event_id', 'wallet_credited_at', 'legacy_funding_id',
            'coupon_redemption_id', 'admin_wallet_adjustment', 'admin_wallet_action', 'notes', 'wallet_balance_after')}},
        {'$lookup': {'from': 'wallet_ledger', 'localField': 'wallet_event_id', 'foreignField': '_id', 'as': '_movement'}},
        {'$addFields': {'_legacy_reference': legacy_reference}},
        {'$lookup': {'from': 'wallet_ledger', 'localField': '_legacy_reference', 'foreignField': 'reference', 'as': '_legacy_movement'}},
        {'$match': {'_movement.0': {'$exists': False}}},
        {'$addFields': {'_same_user': {'$filter': {'input': '$_legacy_movement', 'as': 'event',
            'cond': {'$eq': ['$$event.user_id', uid]}}}}},
        {'$match': {'_same_user.0': {'$exists': False}}},
        {'$project': {'_movement': 0, '_legacy_movement': 0, '_same_user': 0, '_legacy_reference': 0}},
        {'$addFields': {'_wallet_record': 'payment'}},
    ]
    result = [{'$match': {'user_id': uid}}, {'$project': {key: 1 for key in (
        'user_id', 'currency', 'delta', 'reference', 'source', 'before', 'after', 'created_at', 'order_id',
        'activity_kind', 'original_user_id', 'notes')}}, {'$addFields': {'_wallet_record': 'movement'}},
        {'$unionWith': {'coll': 'pending_payments', 'pipeline': payments}}]
    if count: return result + [{'$count': 'count'}]
    return result + [{'$addFields': {'_wallet_sort': normalized_date()}},
        {'$sort': {'_wallet_sort': -1, '_wallet_record': 1, '_id': -1}}, {'$skip': max(0, int(skip))},
        {'$limit': max(1, min(100, int(limit)))}, {'$project': {'_wallet_sort': 0}}]


def flush(db, uid):
    user = db.users.find_one({'user_id': int(uid)}, {'wallet_outbox': 1})
    if user and user.get('wallet_outbox'):
        from utils.wallet_events import drain_wallet_outbox
        drain_wallet_outbox(db, user)


async def flush_async(db, uid):
    user = await db.users.find_one({'user_id': int(uid)}, {'wallet_outbox': 1})
    if user and user.get('wallet_outbox'):
        from utils.wallet_events import drain_wallet_outbox_async
        await drain_wallet_outbox_async(db, user)


def page(db, uid, *, skip=0, limit=20):
    flush(db, uid)
    return [normalize(row) for row in db.wallet_ledger.aggregate(pipeline(uid, skip=skip, limit=limit),
        batchSize=min(101, int(limit)+1), comment='wallet_history_page')]


def count(db, uid):
    flush(db, uid)
    rows = list(db.wallet_ledger.aggregate(pipeline(uid, count=True), comment='wallet_history_count'))
    return rows[0]['count'] if rows else 0


async def page_async(db, uid, *, skip=0, limit=20):
    await flush_async(db, uid)
    rows = await db.wallet_ledger.aggregate(pipeline(uid, skip=skip, limit=limit),
        batchSize=min(101, int(limit)+1), comment='wallet_history_page').to_list(length=min(100,int(limit)))
    return [normalize(row) for row in rows]


async def count_async(db, uid):
    await flush_async(db, uid)
    rows = await db.wallet_ledger.aggregate(pipeline(uid, count=True), comment='wallet_history_count').to_list(length=1)
    return rows[0]['count'] if rows else 0
