"""Website invoices share pending_payments, automatic bot scanners and Payment Reviews."""
import io
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from PIL import Image, UnidentifiedImageError
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from utils.payment_amount_slots import generate as unique_amount
from utils.stock_reservations import reserve_stock, release_stock
from web_admin.customer_locks import buyer_locks

LABELS = {'usdt': 'USDT · BEP20', 'polygon': 'USDT · Polygon', 'binance': 'Binance Pay', 'upi': 'UPI'}
REVIEW = {'upi_submitted', 'binance_submitted', 'usdt_manual_submitted'}
PAID = {'confirmed', 'approved', 'completed'}


def now(): return datetime.now(timezone.utc)


def ensure_indexes(db):
    db.payment_amount_slots.create_index('expires_at', expireAfterSeconds=0)
    db.pending_payments.create_index('website_request_key', unique=True, sparse=True)
    db.pending_payments.create_index([('user_id', 1), ('pay_type', 1), ('created_at', -1)])
    db.orders.create_index([('website_payment_setup', 1), ('created_at', 1)])


def methods(db, shop):
    settings = shop.get_payment_settings(db)
    return [{'key': key, 'label': label, 'currency': 'inr' if key == 'upi' else 'usdt', 'automatic': key != 'upi'}
            for key, label in LABELS.items() if shop.payment_method_enabled(settings, key)]


def money(value, *, cents=True):
    try:
        result = Decimal(str(value))
        if not result.is_finite() or not 0 < result <= 1000000: raise ValueError()
        if result != result.quantize(Decimal('0.01' if cents else '0.000001')): raise ValueError()
        return result
    except (ValueError, InvalidOperation): raise ValueError('Enter a valid positive amount.') from None


def configuration(db, shop, method):
    if method not in LABELS: raise ValueError('Choose an available payment method.')
    settings = shop.get_payment_settings(db)
    if not shop.payment_method_enabled(settings, method): raise ValueError('This payment method is currently unavailable.')
    return settings, settings[{'usdt': 'usdt_bep20', 'polygon': 'usdt_polygon'}.get(method, method)]


def active_user(db, uid):
    user = db.users.find_one({'user_id': uid}) or {}
    if not user or user.get('blocked') or user.get('customer_link_locked'):
        raise ValueError('Your account is changing or unavailable. Please sign in again.')
    return user


def pending_row(db, shop, user, ref, method, amount, *, key, pay_type):
    _, config = configuration(db, shop, method)
    currency = 'inr' if method == 'upi' else 'usdt'
    unique = unique_amount(db, amount) if currency == 'usdt' else 0.0
    minutes = max(1, shop.get_runtime_int(db, 'payment_timeout_minutes', 30))
    row = {'ref_id': ref, 'user_id': int(user['user_id']), 'username': user.get('username', ''),
        'pay_type': pay_type, 'method': method, 'currency': currency, 'status': 'waiting',
        'expected_inr': float(amount) if currency == 'inr' else 0.0,
        'expected_usdt': float(amount) if currency == 'usdt' else 0.0, 'unique_usdt': unique,
        'load_amount': float(amount) if pay_type == 'wallet' else 0.0,
        'created_at': time.time(), 'expires_at': now() + timedelta(minutes=minutes),
        'website_payment': True, 'website_request_key': key, 'language': shop.lang_from_user(user),
        'payment_chat_id': None, 'payment_msg_id': None}
    if method in {'usdt', 'polygon'}:
        row.update(usdt_network='polygon' if method == 'polygon' else 'bep20', usdt_wallet_address=config['wallet_address'])
        if method == 'polygon': row['usdt_polygon_wallet_address'] = config['wallet_address']
    elif method == 'binance': row.update(binance_pay_id=config['binance_pay_id'], binance_pay_name=config.get('binance_pay_name', ''))
    else: row.update(upi_id=config['upi_id'], upi_name=config.get('upi_name', ''))
    row['payment_details'] = {key: row[key] for key in ('language', 'usdt_network', 'usdt_wallet_address',
        'usdt_polygon_wallet_address', 'binance_pay_id', 'binance_pay_name', 'upi_id', 'upi_name') if key in row}
    return row


def create_topup(app, shop, user, method, amount, request_key):
    amount = money(amount)
    settings, _ = configuration(app.db, shop, method)
    currency = 'inr' if method == 'upi' else 'usdt'
    minimum = Decimal(str(settings['wallet_limits']['min_' + currency]))
    if amount < minimum: raise ValueError(f'Minimum top-up is {minimum} {currency.upper()}.')
    key = 'topup:' + str(user['user_id']) + ':' + request_key
    with buyer_locks(app.db, [user['user_id']]):
        fresh = active_user(app.db, user['user_id'])
        old = app.db.pending_payments.find_one({'website_request_key': key})
        if old:
            if old['method'] != method or Decimal(str(old['load_amount'])) != amount:
                raise ValueError('This form already belongs to a different top-up.')
            return old
        ref = 'wallet_' + secrets.token_hex(4).upper()
        while app.db.pending_payments.find_one({'ref_id': ref}): ref = 'wallet_' + secrets.token_hex(4).upper()
        row = pending_row(app.db, shop, fresh, ref, method, amount, key=key, pay_type='wallet')
        app.db.pending_payments.insert_one(row)
        return row


def create_order_payment(app, shop, user, product_id, quantity, method, expected_price, client_id):
    configuration(app.db, shop, method)
    try:
        qty = Decimal(str(quantity))
        if not qty.is_finite() or qty != qty.to_integral_value() or not 1 <= qty <= 100000: raise ValueError()
        quantity = int(qty)
    except (InvalidOperation, ValueError): raise ValueError('Enter a valid quantity.') from None
    uid, currency = user['user_id'], 'inr' if method == 'upi' else 'usdt'
    with buyer_locks(app.db, [uid]):
        fresh = active_user(app.db, uid)
        previous = app.db.orders.find_one({'api_buyer_user_id': uid, 'api_client_order_id': client_id})
        if previous:
            if (previous.get('status') == 'pending' and previous.get('website_payment_setup') == 'creating'
                    and not app.db.pending_payments.find_one({'ref_id': previous['order_id']})):
                raise RuntimeError('Checkout setup is recovering; retry this same checkout.')
            return previous
        if shop.get_setting(app.db, 'maintenance_mode', False): raise ValueError('The shop is under maintenance.')
        product = shop.find_product_by_public_api_id(app.db, product_id)
        if not product or product.get('enabled') is False: raise ValueError('Product is unavailable.')
        if not shop.parse_positive_int(product.get('min_order_quantity'), 1) <= quantity <= shop.parse_positive_int(product.get('max_order_quantity'), 100):
            raise ValueError('Quantity is outside the product limits.')
        product = shop.effective_product_for_user(app.db, product, fresh) or product
        unit = money(product.get('price_' + currency), cents=currency == 'inr')
        try: price_matches = Decimal(str(expected_price)) == unit
        except InvalidOperation: price_matches = False
        if not price_matches: raise ValueError('The price changed. Refresh this product before buying.')
        total = money(unit * quantity, cents=currency == 'inr')
        available = shop.get_available_stock_count(app.db, product['name'])
        if available < quantity: available += shop.get_external_supplier_available_stock(app.db, product)
        if available < quantity: raise ValueError('There is not enough available stock.')
        ref = secrets.token_hex(6).upper()
        pending = pending_row(app.db, shop, fresh, ref, method, total, key='order:' + str(uid) + ':' + client_id, pay_type='order')
        order = {'order_id': ref, 'user_id': uid, 'username': fresh.get('username', ''), 'product_name': product['name'],
            'quantity': quantity, 'items': [], 'amount_inr': float(total) if currency == 'inr' else 0.0,
            'amount_usdt': float(total) if currency == 'usdt' else 0.0, 'payment_method': method,
            'status': 'pending', 'created_at': now(), 'order_source': 'website', 'website_purchase': True,
            'api_purchase': False, 'api_buyer_user_id': uid, 'api_client_order_id': client_id,
            'website_payment_setup': 'creating', 'website_payment_ref': ref, **shop.product_order_txt_instruction_fields(product)}
        app.db.orders.insert_one(order)
        try:
            held = reserve_stock(app.db, ref, product['name'], quantity, uid,
                minutes=max(1, shop.get_runtime_int(app.db, 'payment_timeout_minutes', 30)),
                partial=bool(shop.normalize_supplier_fallbacks(product)),
                pending_quantity=shop.get_pending_stock_quantity(app.db, product['name']))
            if not held.get('ok'): raise ValueError('Stock is unavailable or an unpaid checkout for this product is already open.')
            pending['stock_reservation_expires_at'] = held['expires_at']
            app.db.pending_payments.insert_one(pending)
            app.db.orders.update_one({'order_id': ref}, {'$set': {'website_payment_setup': 'ready'}})
            return order
        except Exception:
            if app.db.pending_payments.find_one({'website_request_key': pending['website_request_key']}): return order
            release_stock(app.db, ref, product['name'])
            app.db.orders.update_one({'order_id': ref}, {'$set': {'status': 'failed', 'website_payment_setup': 'failed'}})
            raise


def upload_proof(app, shop, pending, upload):
    if not upload: raise ValueError('Attach a payment screenshot (PNG, JPEG or WebP).')
    data = upload.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024: raise ValueError('Screenshot must be 2 MB or smaller.')
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format not in {'PNG', 'JPEG', 'WEBP'} or image.width * image.height > 8000000:
                raise ValueError('Use a PNG, JPEG or WebP screenshot under 8 megapixels.')
            image.load(); clean = io.BytesIO()
            image.convert('RGB').save(clean, format='JPEG', quality=90)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ValueError('The screenshot could not be read.') from None
    admins = shop.get_admin_ids(app.db)
    if not admins: raise ValueError('Payment review is not configured. Contact support.')
    status = shop._telegram_http_result('sendPhoto', {'chat_id': admins[0],
        'caption': 'Payment proof · ' + pending['ref_id'] + '\nOpen Payment Reviews in WebAdmin.'},
        files={'photo': ('payment.jpg', clean.getvalue(), 'image/jpeg')})
    photos = (status.get('result') or {}).get('photo') or []
    if not status.get('ok') or not photos: raise ValueError('Screenshot upload failed. Please try again.')
    return str(photos[-1]['file_id'])


def submit_manual(app, shop, pending, *, name, reference, upload):
    if pending.get('status') != 'waiting': return pending
    if now() >= pending['expires_at'].replace(tzinfo=timezone.utc): raise ValueError('This payment session expired. Contact support if you already paid.')
    name, reference = name.strip(), reference.strip()
    if not 1 <= len(name) <= 120 or not 5 <= len(reference) <= 200:
        raise ValueError('Enter the payer name and transaction reference.')
    method = pending['method']
    if method in {'usdt', 'polygon', 'binance'}:
        unlock = pending['created_at'] + shop.get_runtime_int(app.db, 'usdt_manual_verify_delay_minutes', 5) * 60
        if time.time() < unlock: raise ValueError('Automatic verification is still checking. Manual review is available after the configured delay.')
    if method in {'usdt', 'polygon'}:
        reference = shop._normalize_usdt_tx_hash(reference)
        if not re.fullmatch(r'0x[a-f0-9]{64}', reference): raise ValueError('Enter a valid transaction hash.')
        if shop._find_used_usdt_tx_hash(app.db, reference, exclude_ref_id=pending['ref_id']): raise ValueError('This transaction has already been used.')
    file_id = upload_proof(app, shop, pending, upload)
    if method in {'usdt', 'polygon'}:
        fields = {'status': 'usdt_manual_submitted', 'usdt_txn_hash': reference,
            'usdt_txn_hash_key': shop._make_usdt_tx_hash_key(method, reference), 'usdt_screenshot_file_id': file_id}
    elif method == 'binance':
        fields = {'status': 'binance_submitted', 'binance_name': name, 'binance_reference': reference, 'binance_screenshot_file_id': file_id}
    else: fields = {'status': 'upi_submitted', 'upi_payee_name': name, 'upi_txn_id': reference, 'upi_screenshot_file_id': file_id}
    fields.update(manual_requested_at=now(), website_payer_name=name)
    try: app.db.pending_payments.update_one({'_id': pending['_id'], 'status': 'waiting'}, {'$set': fields})
    except DuplicateKeyError: raise ValueError('This transaction has already been submitted for another payment.') from None
    return app.db.pending_payments.find_one({'_id': pending['_id']})


def cancel(app, pending):
    row = app.db.pending_payments.find_one_and_update({'_id': pending['_id'], 'status': 'waiting'},
        {'$set': {'status': 'cancelled', 'cancelled_at': now()}}, return_document=ReturnDocument.AFTER)
    if row and row['pay_type'] == 'order':
        app.db.orders.update_one({'order_id': row['ref_id'], 'status': 'pending'}, {'$set': {'status': 'cancelled'}})
        order = app.db.orders.find_one({'order_id': row['ref_id']}) or {}
        release_stock(app.db, row['ref_id'], order.get('product_name', ''))
    return row


def migrate_legacy(db):
    for old in db.customer_funding.find({'status': {'$in': ['pending', 'credited']}, 'payment_ref': {'$exists': False}}).limit(25):
        ref, key = 'wallet_' + str(old['_id']), 'legacy:' + str(old['_id'])
        db.pending_payments.update_one({'website_request_key': key}, {'$setOnInsert': {
            'ref_id': ref, 'user_id': old['user_id'], 'pay_type': 'wallet', 'method': 'website_manual',
            'status': 'completed' if old['status'] == 'credited' else 'upi_submitted',
            **({'wallet_credit_state': 'done', 'wallet_credited_at': old.get('credited_at') or now()} if old['status'] == 'credited' else {}),
            'currency': old['currency'], 'load_amount': old['amount'],
            'expected_inr': old['amount'] if old['currency'] == 'inr' else 0,
            'expected_usdt': old['amount'] if old['currency'] == 'usdt' else 0,
            'upi_txn_id': old['reference'], 'created_at': old['created_at'].timestamp() if hasattr(old['created_at'], 'timestamp') else old['created_at'], 'website_payment': True,
            'website_request_key': key, 'legacy_funding_id': old['_id']}}, upsert=True)
        db.customer_funding.update_one({'_id': old['_id'], 'status': old['status']}, {'$set': {
            'status': 'credited' if old['status'] == 'credited' else 'migrated', 'payment_ref': ref}})


def service_tick(app, shop):
    for order in app.db.orders.find({'website_payment_setup': 'creating', 'created_at': {'$lt': now() - timedelta(minutes=1)}}).limit(20):
        if app.db.pending_payments.find_one({'ref_id': order['order_id']}):
            app.db.orders.update_one({'_id': order['_id']}, {'$set': {'website_payment_setup': 'ready'}})
        else:
            release_stock(app.db, order['order_id'], order['product_name'])
            app.db.orders.update_one({'_id': order['_id'], 'status': 'pending'}, {'$set': {'status': 'failed', 'website_payment_setup': 'failed'}})
    migrate_legacy(app.db)
