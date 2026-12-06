"""Durable email notices and one-time website stock watches, sent in background."""
import hashlib
import secrets
import smtplib
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from urllib.parse import quote

from pymongo import ReturnDocument
from utils.stock_subscriptions import subscription_id


def now(): return datetime.now(timezone.utc)
def utc(value): return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def ensure_indexes(db):
    db.customer_email_jobs.create_index([('status', 1), ('next_attempt_at', 1)])
    db.customer_email_jobs.create_index('expires_at', expireAfterSeconds=0)
    db.customer_stock_watches.create_index([('active', 1), ('next_check_at', 1)])
    db.customer_stock_watches.create_index('expires_at', expireAfterSeconds=0)
    db.customer_stock_watches.create_index([('user_id',1),('active',1)])
    db.stock_subscriptions.create_index([('user_id',1),('active',1)])
    for name in ('orders', 'pending_payments', 'replacement_reports'):
        db[name].create_index('customer_notice_pending', partialFilterExpression={'customer_notice_pending': True})


def account_for(db, uid):
    # Queued status notices follow a verified combination; stock watches get new
    # tokens during the transaction so stale subscription sends are cancelled.
    for _ in range(5):
        user = db.users.find_one({'user_id': int(uid)}) or {}
        if user.get('account_merged_into'):
            uid = user['account_merged_into']; continue
        if user.get('blocked'): return None
        return db.customer_accounts.find_one({'user_id': int(uid), 'email': {'$exists': True},
            'merged_into': {'$exists': False}})
    return None


def enabled(settings):
    return settings.get('customer_email_notifications_enabled', '1') == '1' and bool(
        settings.get('customer_smtp_host') and settings.get('customer_email_from'))


def enqueue(db, uid, key, payload, *, stock=False):
    job_id = hashlib.sha256(key.encode()).hexdigest()
    db.customer_email_jobs.update_one({'_id': job_id}, {'$setOnInsert': {
        'user_id': int(uid), 'payload': payload, 'stock': stock, 'status': 'queued', 'attempts': 0,
        'created_at': now(), 'next_attempt_at': now(), 'expires_at': now() + timedelta(days=2)}}, upsert=True)
    return job_id


def watch(db, product_id, uid, active=True):
    key = subscription_id(product_id, uid)
    old = db.customer_stock_watches.find_one({'_id': key})
    if active and old and old.get('active'): return old
    fields = {'product_id': product_id, 'user_id': int(uid), 'active': bool(active),
        'token': secrets.token_hex(16), 'next_check_at': now()}
    if not active: fields['expires_at'] = now() + timedelta(days=30)
    db.customer_stock_watches.update_one({'_id': key}, {'$set': fields,
        '$unset': {**({'expires_at': ''} if active else {}), 'pending_job': '', 'available_since': ''}}, upsert=True)
    return db.customer_stock_watches.find_one({'_id': key})


def release_watch(db, job, sent=False):
    data = job['payload']
    query = {'_id': data['watch_id'], 'token': data['watch_token'], 'pending_job': job['_id']}
    fields = {'next_check_at': now() + timedelta(seconds=30)}
    if sent: fields.update(active=False, last_notified_at=now(), expires_at=now()+timedelta(days=30))
    db.customer_stock_watches.update_one(query, {'$set': fields, '$unset': {'pending_job': '', 'available_since': ''}})


def produce_watches(app, shop, settings, limit=100):
    from web_admin.stock_notifications import _stock_products
    db = app.db
    rows = list(db.customer_stock_watches.find({'active': True, 'next_check_at': {'$lte': now()}})
        .sort('next_check_at', 1).limit(limit))
    products = _stock_products(db, shop, {r['product_id'] for r in rows}) if rows else {}
    for row in rows:
        match = {'_id': row['_id'], 'token': row['token'], 'active': True}
        job = db.customer_email_jobs.find_one({'_id': row['pending_job']}) if row.get('pending_job') else None
        if row.get('pending_job'):
            if job and job['status'] == 'sent': release_watch(db, job, sent=True)
            elif not job or job['status'] in {'cancelled', 'failed'}:
                db.customer_stock_watches.update_one(match, {'$unset': {'pending_job': '', 'available_since': ''},
                    '$set': {'next_check_at': now()+timedelta(seconds=30)}})
            else: db.customer_stock_watches.update_one(match, {'$set': {'next_check_at': now()+timedelta(seconds=30)}})
            continue
        product = products.get(row['product_id'])
        if not product or product.get('enabled') is False:
            db.customer_stock_watches.update_one(match, {'$set': {'active': False, 'expires_at': now()+timedelta(days=30)}})
            continue
        if int(product.get('available_stock') or 0) <= 0:
            db.customer_stock_watches.update_one(match, {'$set': {'next_check_at': now()+timedelta(seconds=30)},
                '$unset': {'available_since': ''}})
            continue
        first = utc(row.get('available_since') or now())
        due = first + timedelta(seconds=int(settings.get('stock_available_again_delay_seconds', 30)))
        if row.get('last_notified_at'):
            due = max(due, utc(row['last_notified_at'])+timedelta(minutes=int(settings.get('stock_available_again_cooldown_minutes',30))))
        if now() < due:
            db.customer_stock_watches.update_one(match, {'$set': {'available_since': first, 'next_check_at': due}})
            continue
        account = account_for(db, row['user_id'])
        if not account:
            db.customer_stock_watches.update_one(match, {'$set': {'active': False, 'expires_at': now()+timedelta(days=30)}})
            continue
        # Save a send ID before enqueuing, so a crash/retry uses the same email.
        key = 'watch:' + row['token'] + ':' + secrets.token_hex(8)
        job_id = hashlib.sha256(key.encode()).hexdigest()
        data = {'kind': 'stock', 'product_id': str(product['_id']), 'product_name': product['name'],
            'watch_id': row['_id'], 'watch_token': row['token']}
        changed = db.customer_stock_watches.update_one({**match, 'pending_job': {'$exists': False}}, {'$set': {
            'pending_job': job_id, 'pending_payload': data, 'pending_key': key, 'next_check_at': now()+timedelta(seconds=30)}})
        if changed.modified_count: enqueue(db, row['user_id'], key, data, stock=True)
    # Recover an outbox saved before its queue insert, without allocating a new ID.
    for row in db.customer_stock_watches.find({'active': True, 'pending_job': {'$exists': True}}).limit(limit):
        if row.get('pending_key') and not db.customer_email_jobs.find_one({'_id': row['pending_job']}, {'_id':1}):
            enqueue(db, row['user_id'], row['pending_key'], row['pending_payload'], stock=True)


def produce_status(app, shop, settings, limit=100):
    db = app.db
    for collection in ('orders', 'pending_payments', 'replacement_reports'):
        for row in db[collection].find({'customer_notice_pending': True}).limit(limit):
            account = account_for(db, row['user_id'])
            status = str(row.get('refund_status') or row.get('status') or '') if collection == 'orders' else str(row.get('status') or '')
            reference = str(row.get('order_id') or row.get('ref_id') or row.get('report_id') or row['_id'])
            match = {'_id': row['_id'], 'customer_notice_pending': True, 'status': row.get('status')}
            if collection == 'orders': match['refund_status'] = row.get('refund_status', {'$exists': False})
            if account and account.get('email_updates_enabled', True) and enabled(settings):
                kind = 'replacement' if collection == 'replacement_reports' or row.get('is_replacement') else 'payment' if collection == 'pending_payments' else 'order'
                data = {'kind': kind, 'reference': reference, 'status': status, 'product_name': row.get('product_name',''),
                    'replacement_order_id': row.get('replacement_order_id')}
                enqueue(db, account['user_id'], collection+':'+reference+':'+status, data)
            db[collection].update_one(match, {'$set': {'customer_notice_pending': False}})


def produce(app, shop, settings):
    produce_status(app, shop, settings)
    if enabled(settings): produce_watches(app, shop, settings)


def connect(settings):
    context = ssl.create_default_context()
    options = {'host': settings['customer_smtp_host'], 'port': int(settings['customer_smtp_port']), 'timeout': 8}
    server = smtplib.SMTP_SSL(context=context, **options) if settings['customer_smtp_security'] == 'ssl' else smtplib.SMTP(**options)
    try:
        if settings['customer_smtp_security'] == 'starttls': server.starttls(context=context)
        if settings.get('customer_smtp_username'): server.login(settings['customer_smtp_username'], settings['customer_smtp_password'])
    except Exception:
        server.close(); raise
    return server


def message(db, shop, settings, job):
    from web_admin.customer_i18n import translate, status_text
    account = account_for(db, job['user_id'])
    if not account or (not job.get('stock') and not account.get('email_updates_enabled', True)): return None
    user = db.users.find_one({'user_id': account['user_id']}) or {}
    lang = user.get('language','en')
    t = lambda text: translate(text,lang)
    data = job['payload']; kind = data['kind']; origin = settings['customer_site_url'].rstrip('/')
    if not origin: return None
    if kind == 'stock':
        from web_admin.stock_notifications import _stock_products
        watch_row = db.customer_stock_watches.find_one({'_id':data['watch_id'], 'token':data['watch_token'], 'active':True,
            'pending_job': job['_id']})
        if not watch_row: return None
        product_id = watch_row['product_id']
        product = _stock_products(db,shop,[product_id]).get(product_id)
        if not product or int(product.get('available_stock') or 0) <= 0: return None
        title=t('Stock available again')
        body=product['name']+'\n'+t('Available quantity')+': '+str(product['available_stock'])
        link=origin+'/shop/products/'+quote(shop.public_api_product_id(product),safe='')
    else:
        collection = 'pending_payments' if kind == 'payment' else 'replacement_reports' if kind == 'replacement' else 'orders'
        field = 'ref_id' if kind == 'payment' else 'report_id' if kind == 'replacement' else 'order_id'
        current = db[collection].find_one({field:data['reference'],'user_id':account['user_id']})
        if kind == 'replacement' and not current:
            current = db.orders.find_one({'order_id':data['reference'],'user_id':account['user_id'],'is_replacement':True})
        if not current: return None
        state = current.get('refund_status') or current.get('status') or data['status']
        title=t('Payment update') if kind == 'payment' else t('Replacement update') if kind == 'replacement' else t('Order update')
        if current.get('admin_wallet_adjustment'): title=t('Wallet update')
        body=t('Reference')+': '+data['reference']+'\n'+t('Status')+': '+status_text(state,lang)
        if data.get('product_name'): body+='\n'+data['product_name']
        link=origin+('/shop/payments/'+quote(data['reference'],safe='') if kind == 'payment' else '/shop/replacements' if kind == 'replacement' else '/shop/orders/'+quote(data['reference'],safe=''))
    output=EmailMessage();output['Subject']=settings['customer_site_name']+' · '+title
    output['From']=settings['customer_email_from'];output['To']=account['email']
    output['Message-ID']='<'+job['_id']+'@'+settings['customer_email_from'].rsplit('@',1)[-1]+'>'
    output.set_content(title+'\n\n'+body+'\n\n'+t('Open your account')+': '+link+'\n\n'+
        t('Sign in to view your details. Stock is not reserved by this notification.')+'\n'+
        t('Manage notifications')+': '+origin+'/shop/account')
    return output


def process_jobs(app, shop, *, limit=10, wait=False):
    """One sender across all web workers. Ambiguous SMTP outcomes require review."""
    db=app.db;settings=shop.get_secret_settings(db)
    if not enabled(settings): return 0
    owner=secrets.token_hex(16);control=db.operational_control
    control.update_one({'_id':'customer_email_sender'},{'$setOnInsert':{'expires_at':now()}},upsert=True)
    claim=control.find_one_and_update({'_id':'customer_email_sender','expires_at':{'$lte':now()}},
        {'$set':{'owner':owner,'expires_at':now()+timedelta(minutes=2)}},return_document=ReturnDocument.AFTER)
    if not claim: return 0
    server=None;sent=0
    try:
        # A crashed send may have been accepted by SMTP. Never silently resend it.
        db.customer_email_jobs.update_many({'status':'sending','claim_until':{'$lte':now()},'send_started_at':{'$exists':True}},
            {'$set':{'status':'review','error':'Email outcome is unknown; automatic retry stopped.'},'$unset':{'expires_at':''}})
        db.customer_email_jobs.update_many({'status':'sending','claim_until':{'$lte':now()},'send_started_at':{'$exists':False}},
            {'$set':{'status':'queued','next_attempt_at':now()}})
        rate=max(1,min(600,int(settings.get('customer_email_messages_per_minute',30))))
        for _ in range(limit):
            gate=control.find_one({'_id':'customer_email_sender'}) or {}
            if gate.get('next_send_at') and utc(gate['next_send_at'])>now():
                remaining=(utc(gate['next_send_at'])-now()).total_seconds()
                if not wait or remaining>5: break
                time.sleep(max(0,remaining))
            job=db.customer_email_jobs.find_one_and_update({'status':'queued','next_attempt_at':{'$lte':now()}},
                {'$set':{'status':'sending','claim_owner':owner,'claim_until':now()+timedelta(minutes=2)},'$inc':{'attempts':1}},
                sort=[('created_at',1)],return_document=ReturnDocument.AFTER)
            if not job: break
            match={'_id':job['_id'],'claim_owner':owner,'status':'sending'}
            try:
                mail=message(db,shop,settings,job)
                if mail is None:
                    db.customer_email_jobs.update_one(match,{'$set':{'status':'cancelled'}})
                    if job.get('stock'): release_watch(db,job)
                    continue
                if server is None: server=connect(settings)
                db.customer_email_jobs.update_one(match,{'$set':{'send_started_at':now()}})
                job['send_started_at']=now()
                server.send_message(mail)
                db.customer_email_jobs.update_one(match,{'$set':{'status':'sent','sent_at':now()},'$unset':{'error':''}})
                if job.get('stock'): release_watch(db,job,sent=True)
                sent+=1
            except Exception as error:
                uncertain=bool(job.get('send_started_at'))
                state='review' if uncertain else 'failed' if job['attempts']>=5 else 'queued'
                db.customer_email_jobs.update_one(match,{'$set':{'status':state,
                    'error':('Email outcome is unknown. ' if uncertain else 'Email connection failed. ')+type(error).__name__,
                    'next_attempt_at':now()+timedelta(seconds=min(3600,30*2**min(job['attempts'],6)))},
                    **({'$unset':{'expires_at':''}} if uncertain else {})})
                if server:
                    try: server.close()
                    except Exception: pass
                    server=None
            control.update_one({'_id':'customer_email_sender','owner':owner},{'$set':{
                'next_send_at':now()+timedelta(seconds=60/rate),'expires_at':now()+timedelta(minutes=2)}})
    finally:
        if server:
            try: server.quit()
            except Exception: server.close()
        control.update_one({'_id':'customer_email_sender','owner':owner},{'$set':{'expires_at':now()}})
    return sent


def start_worker(app, shop):
    if app.config.get('CUSTOMER_EMAIL_WORKER_STARTED'): return
    app.config['CUSTOMER_EMAIL_WORKER_STARTED']=True
    def worker():
        while True:
            try:
                with app.app_context(): process_jobs(app,shop,wait=True)
            except Exception as error: app.logger.warning('Customer email worker paused (%s).',type(error).__name__)
            time.sleep(1)
    threading.Thread(target=worker,name='customer-emails',daemon=True).start()
