"""Owner-initiated refunds on paid orders waiting for stock."""
import math

from utils.customer_accounts import website_only_id
from utils.i18n import tr
from utils.wallet_events import event_id
from web_admin.delivery_queue import enqueue_job


PAYMENT_CURRENCY = {
    'wallet_inr': 'inr', 'upi': 'inr', 'inr': 'inr',
    'wallet_usdt': 'usdt', 'usdt': 'usdt', 'bep20': 'usdt', 'usdt_bep20': 'usdt',
    'polygon': 'usdt', 'polygon_usdt': 'usdt', 'usdt_polygon': 'usdt',
    'binance': 'usdt', 'binance_pay': 'usdt', 'binance_usdt': 'usdt',
}


def terms(order):
    """Use the original order price and currency; never use form-supplied amounts."""
    currency = PAYMENT_CURRENCY.get(str(order.get('payment_method') or '').strip().lower())
    if (not currency or order.get('status') != 'pending_stock' or order.get('is_replacement')
            or order.get('admin_created_order') or order.get('admin_stock_delivery')
            or order.get('refund_status') or order.get('wallet_credit_state')
            or order.get('wallet_refund_event_id') or order.get('items') or order.get('delivered_at')
            or order.get('delivery_lock_token') or order.get('supplier_outcome_uncertain')):
        return None
    saved = order.get('fulfillment_reservation') or {}
    if saved.get('phase') not in {None, 'failed'} or saved.get('supplier_partial_items'):
        return None
    try:
        amount = round(float(order.get('amount_' + currency) or 0), 2 if currency == 'inr' else 6)
        uid = int(order.get('user_id') or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if uid <= 0 or not math.isfinite(amount) or amount <= 0:
        return None
    return currency, amount


def amount_text(currency, amount):
    number = f'{amount:.6f}'.rstrip('0').rstrip('.')
    whole, _, fraction = number.partition('.')
    return f'{whole}.{fraction.ljust(2, "0")} {currency.upper()}'


def claim_filter(order, currency):
    # Compare the payment snapshot and delivery state in the same write that
    # cancels the order, so neither delivery nor another refund can win later.
    return {'_id': order['_id'], 'status': 'pending_stock',
            **{field: order.get(field) for field in (
                'user_id', 'payment_method', 'amount_' + currency, 'is_replacement',
                'admin_created_order', 'admin_stock_delivery', 'refund_status', 'wallet_credit_state',
                'wallet_refund_event_id', 'items', 'delivered_at', 'delivery_lock_token',
                'supplier_outcome_uncertain', 'fulfillment_reservation')}}


def credit_intent(order, currency, amount, at, actor):
    reference = 'refund-' + order['order_id']
    return {
        'refund_status': 'wallet_credit_pending', 'refund_choice': 'wallet',
        'refund_wallet_enabled': True, 'refund_external_enabled': False,
        'refund_currency': currency, 'refund_amount': amount, 'refund_updated_at': at,
        'wallet_credit_state': 'pending', 'wallet_credit_version': 1,
        'wallet_credit_currency': currency, 'wallet_credit_amount': amount,
        'wallet_credit_started_at': at, 'wallet_refund_event_delta': amount,
        'wallet_refund_event_id': event_id(int(order['user_id']), currency, reference),
        'refund_wallet_initiated_by': actor, 'refund_wallet_notice_pending': True,
    }


NOTICE_QUERY = {'refund_wallet_notice_pending': True, 'refund_status': 'wallet_credited'}


def queue_notice(db, shop, order):
    uid, ref = int(order['user_id']), order['order_id']
    if not website_only_id(uid):
        # Plain text so the user sees the amount/ID without Markdown syntax.
        lang = shop.get_user_language_sync(db, uid)
        amount = amount_text(order['refund_currency'], order['refund_amount'])
        text = tr(lang, 'admin_direct_wallet_refund', order_id=ref, amount=amount)
        enqueue_job(db, 'text', {'chat_id': uid, 'text': text}, job_id='admin-wallet-refund:' + ref)
    db.orders.update_one({'_id': order['_id'], **NOTICE_QUERY}, {'$unset': {'refund_wallet_notice_pending': ''}})


def queue_pending_notices(db, shop):
    for order in db.orders.find(NOTICE_QUERY).limit(20):
        queue_notice(db, shop, order)
