"""Public storefront over the existing shop data and durable purchase service."""
import functools
import hashlib
import secrets
from pathlib import Path
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from flask import Blueprint, abort, g, jsonify, make_response, redirect, render_template, request, url_for
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from pymongo.errors import DuplicateKeyError
from utils.message_emojis import plain_text
from utils.premium_emojis import plain_product_payload
from web_admin import customer_auth as auth
from web_admin.group_announcements import bot_username
from web_admin.customer_settings import product_image_url
from web_admin import customer_payments as payments, customer_merges as merges
from web_admin.customer_locks import buyer_locks
from utils.customer_accounts import website_only_id
from utils.wallet_records import page as wallet_page, label as wallet_label
from utils.wallet_credits import credit_refund, WalletCreditReview
from utils.coupons import redeem as redeem_coupon
from utils.stock_subscriptions import subscribe as stock_subscribe, _unsubscribe, _run as stock_run
from web_admin.promotions import services as coupon_services
from web_admin import customer_notifications as notices
from web_admin.customer_i18n import translate, status_text, method_text



def register(app, shop):
    auth.ensure_indexes(app.db)
    payments.ensure_indexes(app.db)
    merges.ensure_indexes(app.db)
    notices.ensure_indexes(app.db)
    app.db.wallet_ledger.create_index([('user_id', 1), ('created_at', -1)])
    app.db.wallet_ledger.create_index([('reference', 1), ('user_id', 1)])
    app.db.customer_funding.create_index('reference_key', unique=True)
    bp = Blueprint('customer', __name__, url_prefix='/shop', static_folder='customer_static', static_url_path='/assets')
    assets = Path(__file__).with_name('customer_static')
    asset_version = hashlib.sha256((assets/'shop.css').read_bytes() + (assets/'shop.js').read_bytes()).hexdigest()[:12]
    signer = lambda: URLSafeTimedSerializer(str(app.config['SECRET_KEY']), salt='customer-checkout-v1')

    @bp.before_request
    def prepare():
        maximum = 2 * 1024 * 1024 + 65536 if request.endpoint == 'customer.payment_manual' else 65536
        if request.content_length and request.content_length > maximum: abort(413)
        settings = shop.get_secret_settings(app.db)
        if settings.get('customer_site_enabled') != '1': abort(404)
        g.customer_settings = settings
        if request.endpoint == 'customer.static': return
        auth.load_session(app)
        selected = request.args.get('lang')
        preferred = g.customer_session.get('language') if g.customer_session.get('language_selected') else (g.customer_user or {}).get('language')
        language = selected if selected in {'en', 'es'} else preferred or g.customer_session.get('language') or request.accept_languages.best_match(['en','es'],default='en')
        g.customer_language = language if language in {'en','es'} else 'en'
        if g.customer_session.get('language') != g.customer_language:
            app.db.customer_sessions.update_one({'_id': g.customer_session['_id']}, {'$set': {'language': g.customer_language}})
            g.customer_session['language'] = g.customer_language
        if selected in {'en','es'} and not g.customer_session.get('language_selected'):
            app.db.customer_sessions.update_one({'_id':g.customer_session['_id']},{'$set':{'language_selected':True}})
            g.customer_session['language_selected']=True
        if selected in {'en','es'} and g.customer_user and g.customer_user.get('language') != selected:
            app.db.users.update_one({'user_id':g.customer_user['user_id']},{'$set':{'language':selected}})
            g.customer_user['language']=selected
        if request.method == 'POST': auth.csrf()
        if (request.method == 'POST' and g.customer_user and website_only_id(g.customer_user['user_id'])
                and request.endpoint not in {'customer.buy', 'customer.funding', 'customer.combine_confirm', 'customer.telegram_status'}):
            guard = buyer_locks(app.db, [g.customer_user['user_id']])
            try:
                guard.__enter__()
                g.customer_mutation_guard = guard
                payments.active_user(app.db, g.customer_user['user_id'])
            except ValueError as error: abort(409, str(error))

    @bp.teardown_request
    def release_customer_guard(error=None):
        guard = g.pop('customer_mutation_guard', None)
        if guard: guard.__exit__(None, None, None)

    @bp.after_request
    def protect(response):
        response.headers.update({'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
            'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY',
            'Content-Security-Policy': "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data: https:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        if request.endpoint == 'customer.static': response.headers['Cache-Control'] = 'public, max-age=86400'
        if getattr(g, 'customer_cookie', None):
            secure = g.customer_settings.get('customer_site_url', '').startswith('https://')
            response.set_cookie(auth.COOKIE, g.customer_cookie, max_age=7 * 86400, secure=secure,
                                httponly=True, samesite='Lax', path='/shop')
        return response

    def render(template, **context):
        user = getattr(g, 'customer_user', None) or {}
        lang = getattr(g,'customer_language',None) or g.customer_session.get('language') or user.get('language','en')
        ct = lambda text, **values: translate(text, lang, **values)
        for key in ('title', 'message', 'error'):
            if context.get(key): context[key] = ct(context[key])
        username = (shop.get_support_usernames(app.db) or [''])[0] if hasattr(shop, 'get_support_usernames') else ''
        def money(value):
            whole, fraction = f'{float(value or 0):,.6f}'.split('.')
            return whole + '.' + fraction.rstrip('0').ljust(2, '0')
        return render_template('customer/' + template, customer=user, account=getattr(g, 'customer_account', None),
            site=g.customer_settings, csrf=g.customer_session['csrf'], ct=ct, language=lang,
            merge_pending=bool(g.customer_session.get('merge_proposal_id')),
            asset_version=asset_version,
            status_text=lambda value: status_text(value, lang), wallet_label=lambda row: wallet_label(row,lang),
            method_text=lambda value: method_text(value,lang),
            money=money, fmt_dt=shop.fmt_dt,
            support_url='https://t.me/' + username.lstrip('@') if username else '', **context)

    @bp.errorhandler(400)
    @bp.errorhandler(403)
    @bp.errorhandler(409)
    @bp.errorhandler(429)
    def customer_error(error):
        if not getattr(g,'customer_session',None): return error
        return render('message.html',title='Something went wrong',message=error.description),error.code

    def login_required(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            if not g.customer_account or not g.customer_user: return redirect(url_for('customer.login'))
            return fn(*args, **kwargs)
        return wrapped

    def owned_order(order_id, *, delivered=False):
        query = {'order_id': order_id.upper(), 'user_id': g.customer_user['user_id']}
        if delivered: query.update(status='delivered',delivery_revoked={'$ne':True})
        order = app.db.orders.find_one(query)
        if not order: abort(404)
        return order

    def product_by_id(product_id):
        product = shop.find_product_by_public_api_id(app.db, product_id,
            projection={'stock': 0, 'stock_added_by': 0, 'approved_stock_pool': 0, 'stock_reservations': 0})
        if not product or product.get('enabled') is False: abort(404)
        if g.customer_user: product = shop.effective_product_for_user(app.db, product, g.customer_user) or product
        return product

    @bp.get('/')
    def index():
        products = app.api_runtime.catalog.get(('customer-catalog',), 2,
            lambda: shop.get_products_with_availability(app.db, display_only=True))
        term = request.args.get('q', '').strip()[:100]
        custom = {}
        if g.customer_user:
            custom = app.api_runtime.catalog.get(('customer-prices', g.customer_user['user_id']), 2,
                lambda: {row['product_key']: row for row in app.db.user_product_prices.find(
                    {'user_id': g.customer_user['user_id']}) if row.get('product_key')})
        rows = []
        # Only the display fields leave this function; stock credentials never render.
        for product in products:
            if term and term.casefold() not in product['name'].casefold(): continue
            priced = shop.product_effective_price(product, g.customer_user, custom.get(shop.product_name_key(product['name']))) if g.customer_user else product
            product = dict(priced or product)
            rows.append({'id': shop.public_api_product_id(product), 'name': product['name'],
                'available': int(product.get('available_stock', 0)), 'price_usdt': product.get('price_usdt', 0),
                'price_inr': product.get('price_inr', 0), 'image_url': product_image_url(product.get('website_image_url')), 'description': plain_text(product.get('description_' + g.customer_language) or product.get('description_en') or product.get('description') or '')})
        return render('catalog.html', products=rows, search=term)

    @bp.get('/products/<product_id>')
    def product(product_id):
        doc = product_by_id(product_id)
        token = signer().dumps({'uid': g.customer_user['user_id'], 'product': product_id, 'nonce': secrets.token_urlsafe(18)}) if g.customer_user else ''
        description = doc.get('description_' + g.customer_language) or doc.get('description_en') or doc.get('description') or ''
        return render('product.html', product=doc, product_id=product_id, checkout_token=token,
                      image_url=product_image_url(doc.get('website_image_url')),
                      payment_methods=payments.methods(app.db, shop),
                      available=shop.get_available_stock_count(app.db, doc['name']) + shop.get_external_supplier_available_stock(app.db, doc, display_only=True),
                      description=plain_product_payload('sendMessage', {'text': description})['text'],
                      email_watch=app.db.customer_stock_watches.find_one({'_id':str(doc['_id'])+':'+str(g.customer_user['user_id']),'active':True}) if g.customer_user else None,
                      telegram_watch=app.db.stock_subscriptions.find_one({'_id':str(doc['_id'])+':'+str(g.customer_user['user_id']),'active':True}) if g.customer_user else None)

    @bp.post('/products/<product_id>/buy')
    @login_required
    def buy(product_id):
        auth.limited(app, 'checkout:' + str(g.customer_user['user_id']), 30)
        try: token = signer().loads(request.form.get('checkout_token', ''), max_age=1800)
        except (BadSignature, SignatureExpired): abort(400, 'Checkout expired. Refresh this product.')
        if token.get('uid') != g.customer_user['user_id'] or token.get('product') != product_id: abort(400)
        payload = {'product_id': product_id, 'quantity': request.form.get('quantity', ''),
            'currency': request.form.get('currency', 'usdt'), 'expected_price': request.form.get('expected_price'),
            'client_order_id': 'web:' + token['nonce']}
        try:
            method = request.form.get('payment_method') or 'wallet_' + payload['currency']
            previous = app.db.orders.find_one({'api_buyer_user_id': g.customer_user['user_id'],
                'api_client_order_id': payload['client_order_id'], 'website_payment_ref': {'$exists': True}})
            if previous:
                if previous.get('status') == 'pending':
                    if not app.db.pending_payments.find_one({'ref_id': previous['website_payment_ref']}):
                        raise RuntimeError('Checkout setup is recovering; retry this same checkout.')
                    return redirect(url_for('customer.payment_detail', ref_id=previous['website_payment_ref']))
                return redirect(url_for('customer.order_detail', order_id=previous['order_id']))
            if method in payments.LABELS:
                order = payments.create_order_payment(app, shop, g.customer_user, product_id, payload['quantity'], method,
                    payload['expected_price'], payload['client_order_id'])
                if order.get('website_payment_ref') and order.get('status') == 'pending':
                    return redirect(url_for('customer.payment_detail', ref_id=order['website_payment_ref']))
                return redirect(url_for('customer.order_detail', order_id=order['order_id']))
            if method not in {'wallet_inr', 'wallet_usdt'}: raise ValueError('Choose an available payment method.')
            payload['currency'] = method.removeprefix('wallet_')
            response = make_response(app.customer_purchase(g.customer_user, payload, source='website'))
            data = response.get_json(silent=True) or {}
        except ValueError as error:
            return render('message.html', title='Could not place your order', message=str(error),
                          back=url_for('customer.product', product_id=product_id)), 409
        except Exception:
            app.logger.exception('Website checkout interrupted; customer must retry the same checkout token.')
            return render('message.html', title='Purchase processing',
                message='Use the button below to check this same purchase. Do not start a new checkout until this one is resolved.',
                retry=dict(request.form), retry_product=product_id), 503
        if data.get('orderCode'):
            return redirect(url_for('customer.order_detail', order_id=data['orderCode']))
        return render('message.html', title='Could not place your order', message=data.get('message', 'Please try again shortly.'),
                      back=url_for('customer.product', product_id=product_id),
                      retry=dict(request.form) if response.status_code == 503 else None, retry_product=product_id), response.status_code

    @bp.get('/login')
    def login(): return render('login.html')

    @bp.post('/auth/email')
    def email_begin():
        try: challenge = auth.request_email(app, g.customer_settings, request.form.get('email'))
        except ValueError as error: return render('login.html', error=str(error)), 400
        return render('verify.html', challenge=challenge)

    @bp.post('/auth/email/verify')
    def email_finish():
        challenge = request.form.get('challenge', '')
        try: result = auth.finish_email(app, challenge, request.form.get('code', '').strip())
        except (ValueError, DuplicateKeyError) as error:
            return render('verify.html', challenge=challenge, error=str(error) if isinstance(error, ValueError) else 'Account changed. Please request a fresh code.'), 400
        return redirect(url_for('customer.combine_page' if result.get('merge_required') else 'customer.account_page'))

    def telegram_start(ticket=None):
        wants_json = request.accept_mimetypes.best == 'application/json'
        try:
            username = bot_username(app.db, shop) if g.customer_settings.get('bot_token') else None
            telegram_url = auth.begin_telegram(app, g.customer_settings, username, ticket=ticket)
        except ValueError as error:
            if wants_json: return jsonify(error=translate(str(error), g.customer_language)), 400
            return render('login.html', error=str(error)), 400
        pending_url = url_for('customer.telegram_pending')
        if wants_json: return jsonify(telegram_url=telegram_url, next_url=pending_url)
        return redirect(pending_url, code=303)

    @bp.post('/auth/telegram')
    def telegram_begin():
        return telegram_start()

    @bp.route('/auth/telegram/from-bot', methods=['GET', 'POST'])
    def telegram_from_bot():
        if request.method == 'POST':
            return telegram_start(ticket=request.form.get('ticket', ''))
        raw = request.args.get('ticket', '')
        if not auth.telegram_requested(app, raw):
            return render('message.html', title='Could not connect Telegram',
                          message='This Telegram link expired. Send /weblogin for a new link.'), 400
        return render('telegram_ticket.html', ticket=raw)

    @bp.get('/auth/telegram/pending')
    def telegram_pending():
        return render('telegram_pending.html', login=auth.telegram_state(app))

    @bp.post('/auth/telegram/status')
    def telegram_status():
        wants_json = request.accept_mimetypes.best == 'application/json'
        state = auth.telegram_state(app)['state']
        if state != 'approved':
            if wants_json: return jsonify(state=state)
            return redirect(url_for('customer.telegram_pending'), code=303)
        try:
            result = auth.finish_telegram(app)
        except (ValueError, DuplicateKeyError) as error:
            message = str(error) if isinstance(error, ValueError) else 'Account changed. Please request a fresh code.'
            if wants_json: return jsonify(state='error', message=translate(message, g.customer_language)), 400
            return render('message.html', title='Could not connect Telegram', message=message), 400
        next_url = url_for('customer.combine_page' if result.get('merge_required') else 'customer.account_page')
        return jsonify(state='complete', next_url=next_url) if wants_json else redirect(next_url, code=303)

    @bp.post('/logout')
    def logout():
        auth.rotate_session(app)
        return redirect(url_for('customer.index'))

    @bp.get('/account')
    @login_required
    def account_page():
        sessions = list(app.db.customer_sessions.find({'account_id':g.customer_account['_id'], 'expires_at':{'$gt':auth.now()}},
            {'public_id':1,'user_agent':1,'created_at':1,'last_seen_at':1}).sort('last_seen_at',-1).limit(30))
        watches={}
        for collection in ('customer_stock_watches','stock_subscriptions'):
            for row in app.db[collection].find({'user_id':g.customer_user['user_id'],'active':True}).limit(50):
                watches.setdefault(row['product_id'],[]).append('Email' if collection == 'customer_stock_watches' else 'Telegram')
        products=list(app.db.products.find({'_id':{'$in':list(watches)}},{'name':1,'api_product_id':1})) if watches else []
        active_watches=[{'name':p['name'],'id':shop.public_api_product_id(p),'channels':watches[p['_id']]} for p in products]
        return render('account.html', sessions=sessions, current_session=g.customer_session.get('public_id'),active_watches=active_watches)

    @bp.post('/account/stock-alerts/stop')
    @login_required
    def stop_all_stock_alerts():
        for collection in ('customer_stock_watches','stock_subscriptions'):
            app.db[collection].update_many({'user_id':g.customer_user['user_id'],'active':True},{'$set':{
                'active':False,'token':secrets.token_hex(16),'expires_at':auth.now()+timedelta(days=30)},
                '$unset':{'pending_job':'','pending_payload':'','pending_key':'','delivery_job':''}})
        return redirect(url_for('customer.account_page'))

    @bp.post('/account/preferences')
    @login_required
    def preferences():
        channels=request.form.get('stock_notice_channels','email' if website_only_id(g.customer_user['user_id']) else 'telegram')
        if channels not in {'email','telegram','both'}: abort(400)
        if channels in {'email','both'} and not g.customer_account.get('email'): abort(400,translate('Verify an email address first.',g.customer_language))
        if channels in {'telegram','both'} and not g.customer_account.get('telegram_id'): abort(400,translate('Connect Telegram first.',g.customer_language))
        app.db.customer_accounts.update_one({'_id':g.customer_account['_id']},{'$set':{
            'stock_notice_channels':channels, 'email_updates_enabled':bool(request.form.get('email_updates_enabled'))}})
        app.db.users.update_one({'user_id':g.customer_user['user_id']},{'$set':{'language':g.customer_language}})
        return redirect(url_for('customer.account_page'))

    @bp.post('/account/sessions/<public_id>/revoke')
    @login_required
    def revoke_session(public_id):
        app.db.customer_sessions.delete_one({'account_id':g.customer_account['_id'],'public_id':public_id})
        if public_id == g.customer_session.get('public_id'):
            auth.rotate_session(app)
            return redirect(url_for('customer.login'))
        return redirect(url_for('customer.account_page'))

    @bp.post('/account/sessions/revoke-all')
    @login_required
    def revoke_all_sessions():
        app.db.customer_sessions.delete_many({'account_id':g.customer_account['_id']})
        app.db.customer_auth_challenges.delete_many({'link_account_id':g.customer_account['_id']})
        auth.rotate_session(app)
        return redirect(url_for('customer.login'))

    @bp.get('/coupons')
    @login_required
    def coupon_page(): return render('coupons.html')

    @bp.post('/coupons/redeem')
    @login_required
    def coupon_redeem():
        auth.limited(app,'coupon:'+str(g.customer_user['user_id']),10)
        try:
            result=redeem_coupon(app.db,request.form.get('code',''),g.customer_user['user_id'],coupon_services(app.db,shop))
        except Exception:
            app.logger.exception('Website coupon interrupted; retry the same coupon safely.')
            return render('coupons.html',error='Reward processing was interrupted. Retry the same coupon shortly.'),503
        if result.get('status') in {'completed','already'} and result.get('order_id'):
            return redirect(url_for('customer.order_detail',order_id=result['order_id']))
        if result.get('status') == 'completed': return redirect(url_for('customer.wallet'))
        messages={'already':'You have already redeemed this coupon.', 'invalid':'This coupon is invalid.',
            'expired':'This coupon has expired or is disabled.', 'used_other':'This coupon has already been redeemed.',
            'exhausted':'This coupon has reached its redemption limit.', 'unavailable':'This reward is currently unavailable.',
            'out_of_stock':'This reward is currently out of stock. Try again later.',
            'processing':'Your reward is processing. Retry the same coupon shortly.',
            'pending_stock':'Your reward is waiting for stock. Check your orders.',
            'review':'Your reward needs owner review. Contact support with the coupon code.'}
        return render('coupons.html',error=messages.get(result.get('status'),'This reward is currently unavailable.')),409

    @bp.post('/products/<product_id>/notify')
    @login_required
    def stock_watch(product_id):
        auth.limited(app,'watch:'+str(g.customer_user['user_id']),30)
        product=product_by_id(product_id);uid=g.customer_user['user_id']
        action=request.form.get('action','subscribe')
        if action not in {'subscribe','unsubscribe'}: abort(400)
        channels=request.form.get('channels') or g.customer_account.get('stock_notice_channels') or ('email' if website_only_id(uid) else 'telegram')
        if channels not in {'email','telegram','both'}: abort(400)
        if action == 'subscribe':
            if channels in {'email','both'} and (not g.customer_account.get('email') or not notices.enabled(g.customer_settings)):
                return render('message.html',title='Email alerts unavailable',message='Verify your email and check that email alerts are enabled.'),400
            if channels in {'telegram','both'} and not g.customer_account.get('telegram_id'):
                return render('message.html',title='Connect Telegram',message='Connect Telegram first.'),400
        email_active=action == 'subscribe' and channels in {'email','both'}
        if email_active or app.db.customer_stock_watches.find_one({'_id':str(product['_id'])+':'+str(uid)}):
            notices.watch(app.db,product['_id'],uid,email_active)
        if action == 'subscribe' and channels in {'telegram','both'}: stock_subscribe(app.db,product['_id'],uid)
        else: stock_run(app.db,_unsubscribe(product['_id'],uid))
        return redirect(url_for('customer.product',product_id=product_id))

    @bp.post('/orders/<order_id>/refund')
    @login_required
    def refund_choice(order_id):
        auth.limited(app,'refund:'+str(g.customer_user['user_id']),15)
        order=owned_order(order_id)
        if order.get('refund_wallet_initiated_by') or order.get('refund_status') not in {'waiting_user_choice','wallet_credit_pending'}:
            return redirect(url_for('customer.order_detail',order_id=order['order_id']))
        choice=request.form.get('choice','')
        if choice == 'wallet':
            if order.get('refund_wallet_enabled') is False: abort(400)
            try: credit_refund(app.db,order['order_id'],g.customer_user['user_id'])
            except WalletCreditReview:
                return render('message.html',title='Refund processing',message='Your refund needs owner review. Contact support with your order ID.'),409
        elif choice == 'external':
            details=request.form.get('details','').strip()
            if not 5 <= len(details) <= 1200: abort(400,translate('Enter refund details in 5–1200 characters.',g.customer_language))
            app.db.orders.update_one({'_id':order['_id'],'user_id':g.customer_user['user_id'],
                'refund_status':'waiting_user_choice','refund_external_enabled':{'$ne':False},
                '$or':[{'refund_requested_at':{'$exists':False}},{'refund_requested_at':None}]},
                {'$set':{'refund_status':'refund_requested','refund_choice':'external_refund','refund_request_details':details,
                    'refund_requested_at':auth.now(),'customer_notice_pending':True}})
        else: abort(400)
        return redirect(url_for('customer.order_detail',order_id=order['order_id']))

    @bp.get('/account/combine')
    @login_required
    def combine_page():
        proposal = merges.pending_proposal(app)
        if not proposal: return redirect(url_for('customer.account_page'))
        first = app.db.users.find_one({'user_id': proposal['source_user_id']}) or {}
        main = app.db.users.find_one({'user_id': proposal['target_user_id']}) or {}
        return render('combine.html', source=first, primary=main, proposal=proposal)

    @bp.post('/account/combine')
    @login_required
    def combine_confirm():
        if request.form.get('confirm_combine') != '1': abort(400, 'Confirm that you want to combine these accounts.')
        proposal = merges.pending_proposal(app)
        if not proposal: abort(400, 'Verification expired. Verify both accounts again.')
        try: account = merges.combine(app, proposal)
        except ValueError as error:
            first = app.db.users.find_one({'user_id': proposal['source_user_id']}) or {}
            main = app.db.users.find_one({'user_id': proposal['target_user_id']}) or {}
            return render('combine.html', source=first, primary=main, proposal=proposal, error=str(error)), 409
        auth.rotate_session(app, account)
        shop.clear_admin_cache()
        return redirect(url_for('customer.account_page'))

    @bp.get('/orders')
    @login_required
    def orders():
        page = max(1, min(request.args.get('page', 1, type=int), 10000))
        rows = list(app.db.orders.find({'user_id': g.customer_user['user_id']}, {'items': 0, 'fulfillment_reservation': 0,
            'api_purchase_response': 0}).sort('created_at', -1).skip((page - 1) * 20).limit(21))
        return render('orders.html', orders=rows[:20], page=page, more=len(rows) > 20)

    @bp.get('/orders/<order_id>')
    @login_required
    def order_detail(order_id):
        order = owned_order(order_id)
        if order.get('delivery_revoked'): order = dict(order,items=[])
        reports = list(app.db.replacement_reports.find({'user_id': g.customer_user['user_id'], 'order_ids': order['order_id']}).limit(50))
        return render('order.html', order=order, reports=reports)

    @bp.get('/orders/<order_id>/download')
    @login_required
    def download(order_id):
        order = owned_order(order_id, delivered=True)
        response = make_response(shop.delivery_txt_content(order, order.get('items') or [], lang=(g.customer_user or {}).get('language', 'en')))
        response.headers['Content-Type'] = 'text/plain; charset=utf-8'
        response.headers['Content-Disposition'] = 'attachment; filename="order-' + order['order_id'] + '.txt"'
        return response

    @bp.get('/wallet')
    @login_required
    def wallet():
        page=max(1,min(request.args.get('page',1,type=int),10000))
        rows = wallet_page(app.db,g.customer_user['user_id'],skip=(page-1)*20,limit=21)
        topups = list(app.db.pending_payments.find({'user_id': g.customer_user['user_id'], 'pay_type': 'wallet',
            'admin_wallet_adjustment':{'$ne':True}, 'method':{'$nin':['admin_add','admin_remove']}},
            {'screenshot_file_id': 0, 'verify_lock_token': 0}).sort('created_at', -1).limit(30))
        funding = list(app.db.customer_funding.find({'user_id': g.customer_user['user_id']}).sort('created_at', -1).limit(20))
        token = signer().dumps({'uid': g.customer_user['user_id'], 'purpose': 'topup', 'nonce': secrets.token_urlsafe(18)})
        return render('wallet.html', activity=rows[:20], page=page, more=len(rows)>20, funding=funding, topups=topups,
                      payment_methods=payments.methods(app.db, shop), funding_token=token)

    @bp.post('/wallet/funding')
    @login_required
    def funding():
        auth.limited(app, 'funding:' + str(g.customer_user['user_id']), 20)
        try:
            token = signer().loads(request.form.get('funding_token', ''), max_age=1800)
        except (BadSignature, SignatureExpired): abort(400, 'Top-up form expired. Refresh your wallet.')
        if token.get('uid') != g.customer_user['user_id'] or token.get('purpose') != 'topup': abort(400)
        try: row = payments.create_topup(app, shop, g.customer_user, request.form.get('payment_method', ''),
                                         request.form.get('amount', ''), token['nonce'])
        except ValueError as error: return render('message.html', title='Could not create top-up', message=str(error), back=url_for('customer.wallet')), 409
        return redirect(url_for('customer.payment_detail', ref_id=row['ref_id']))

    def owned_payment(ref_id):
        row = app.db.pending_payments.find_one({'ref_id': ref_id, 'user_id': g.customer_user['user_id']})
        if not row: abort(404)
        return row

    @bp.get('/payments/<ref_id>')
    @login_required
    def payment_detail(ref_id):
        row = owned_payment(ref_id)
        return render('payment.html', payment=row, payment_label=payments.LABELS.get(row['method'], 'Payment'),
            manual_delay=shop.get_runtime_int(app.db, 'usdt_manual_verify_delay_minutes', 5))

    @bp.get('/payments/<ref_id>/status')
    @login_required
    def payment_status(ref_id):
        row = owned_payment(ref_id)
        order = app.db.orders.find_one({'order_id': row['ref_id'], 'user_id': g.customer_user['user_id']}, {'status': 1}) if row['pay_type'] == 'order' else None
        return {'status': row['status'], 'wallet_credit_state': row.get('wallet_credit_state'), 'order_status': (order or {}).get('status')}

    @bp.post('/payments/<ref_id>/manual')
    @login_required
    def payment_manual(ref_id):
        auth.limited(app, 'proof:' + str(g.customer_user['user_id']), 10)
        row = owned_payment(ref_id)
        if not row.get('website_payment'): abort(400, 'Submit this payment from the bot where it was created.')
        try: payments.submit_manual(app, shop, row, name=request.form.get('payer_name', ''),
                reference=request.form.get('reference', ''), upload=request.files.get('proof'))
        except ValueError as error:
            return render('payment.html', payment=row, payment_label=payments.LABELS.get(row['method'], 'Payment'),
                manual_delay=shop.get_runtime_int(app.db, 'usdt_manual_verify_delay_minutes', 5), error=str(error)), 400
        return redirect(url_for('customer.payment_detail', ref_id=ref_id))

    @bp.post('/payments/<ref_id>/cancel')
    @login_required
    def payment_cancel(ref_id):
        payments.cancel(app, owned_payment(ref_id))
        return redirect(url_for('customer.payment_detail', ref_id=ref_id))

    @bp.get('/replacements')
    @login_required
    def replacements():
        rows = list(app.db.replacement_reports.find({'user_id': g.customer_user['user_id']}).sort('created_at', -1).limit(50))
        return render('replacements.html', reports=rows)

    @bp.post('/orders/<order_id>/replacement')
    @login_required
    def replacement(order_id):
        auth.limited(app, 'replacement:' + str(g.customer_user['user_id']), 10)
        order = owned_order(order_id, delivered=True)
        index = request.form.get('item', type=int)
        issue = request.form.get('issue', '').strip()
        if index is None or not 0 <= index < len(order.get('items') or []) or not 5 <= len(issue) <= 2000:
            abort(400, 'Select a delivered item and describe the problem in 5–2000 characters.')
        item = str(order['items'][index])
        item_hash = shop.stock_item_hash(item)
        previous = shop.replacement_item_already_due(app.db, user_id=g.customer_user['user_id'], order_id=order['order_id'], item_hash=item_hash)
        if previous: return redirect(url_for('customer.replacements'))
        metadata = app.db.stock_item_ledger.find_one({'item_hash': shop.stock_ledger_item_hash(item),
            'product_key': shop.stock_ledger_product_key(order['product_name'])}) or {}
        matched = {'order_id': order['order_id'], 'product_name': order['product_name'], 'payment_method': order.get('payment_method', ''),
            'submitted_item': item, 'delivered_item': item, 'item_hash': item_hash,
            'sold_at': order.get('delivered_at'), 'order_created_at': order.get('created_at'),
            'stock_added_by_username': metadata.get('last_added_by_username') or metadata.get('first_added_by_username', ''),
            'stock_added_by_role': metadata.get('last_added_by_role') or metadata.get('first_added_by_role', ''),
            'stock_added_at': metadata.get('last_added_at') or metadata.get('first_added_at'), 'stock_metadata_product_name': order['product_name']}
        report = {'report_id': 'REP' + secrets.token_hex(4).upper(), 'user_id': g.customer_user['user_id'],
            'username': g.customer_user.get('username', ''), **matched, 'items': [matched], 'item_count': 1,
            'order_ids': [order['order_id']], 'product_names': [order['product_name']], 'issue_text': issue,
            'status': 'pending', 'created_at': auth.now(), 'source': 'website',
            'customer_claim_key': str(g.customer_user['user_id']) + ':' + order['order_id'] + ':' + item_hash}
        try: app.db.replacement_reports.insert_one(report)
        except DuplicateKeyError: pass
        return redirect(url_for('customer.replacements'))

    app.register_blueprint(bp)

    @app.get('/customer-email-jobs')
    @shop.login_required
    @shop.owner_required
    def customer_email_jobs():
        page=max(1,min(request.args.get('page',1,type=int),10000))
        state=request.args.get('status','all')
        query={'status':state} if state in {'queued','sending','sent','review','failed','cancelled'} else {}
        jobs=list(app.db.customer_email_jobs.find(query).sort('created_at',-1).skip((page-1)*20).limit(21))
        return render_template('customer_email_jobs.html',jobs=jobs[:20],page=page,more=len(jobs)>20,state=state)

    @app.post('/customer-email-jobs/<job_id>/retry')
    @shop.login_required
    @shop.owner_required
    @shop.csrf_required
    def customer_email_retry(job_id):
        job=app.db.customer_email_jobs.find_one({'_id':job_id})
        if not job or job.get('status') not in {'failed','review'}: abort(400)
        if job['status'] == 'review' and request.form.get('confirmed_not_delivered') != '1': abort(400)
        app.db.customer_email_jobs.update_one({'_id':job_id,'status':job['status']},{'$set':{
            'status':'queued','next_attempt_at':auth.now(),'attempts':0,'expires_at':auth.now()+timedelta(days=2)},'$unset':{'send_started_at':'','error':''}})
        return redirect(url_for('customer_email_jobs',status='queued'))

    @app.post('/customer-email-jobs/<job_id>/mark-delivered')
    @shop.login_required
    @shop.owner_required
    @shop.csrf_required
    def customer_email_mark_delivered(job_id):
        if request.form.get('confirmed_delivered') != '1': abort(400)
        job=app.db.customer_email_jobs.find_one_and_update({'_id':job_id,'status':'review'},
            {'$set':{'status':'sent','sent_at':auth.now(),'expires_at':auth.now()+timedelta(days=2)},'$unset':{'error':''}})
        if job and job.get('stock'): notices.release_watch(app.db,job,sent=True)
        return redirect(url_for('customer_email_jobs',status='sent'))

    @app.get('/customer-funding')
    @shop.login_required
    @shop.owner_required
    def customer_funding():
        payments.migrate_legacy(app.db)
        return redirect(url_for('payments', status='needs_review'))

    @app.post('/customer-funding/<request_id>/credit')
    @shop.login_required
    @shop.owner_required
    @shop.csrf_required
    def customer_funding_credit(request_id):
        payments.migrate_legacy(app.db)
        return redirect(url_for('payments', status='needs_review'))
