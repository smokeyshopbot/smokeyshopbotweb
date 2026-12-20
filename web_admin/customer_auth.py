"""Customer sessions, Telegram bot sign-in and passwordless verified email accounts."""
import hashlib
import hmac
import re
import secrets
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from flask import abort, g, request
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from utils.customer_accounts import new_customer_id
from utils.web_login import CHALLENGE, TICKET, TOKEN, LIFETIME_MINUTES, MAX_ATTEMPTS, proof
from web_admin import customer_merges as merges

COOKIE = 'shop_customer'
def now(): return datetime.now(timezone.utc)
def digest(value): return hashlib.sha256(str(value).encode()).hexdigest()


def ensure_indexes(db):
    db.customer_accounts.create_index('email', unique=True, sparse=True)
    db.customer_accounts.create_index('telegram_id', unique=True, sparse=True)
    db.customer_accounts.create_index('user_id', unique=True)
    for name in ('customer_sessions', 'customer_auth_challenges', 'customer_auth_limits'):
        db[name].create_index('expires_at', expireAfterSeconds=0)
    db.orders.create_index([('user_id', 1), ('created_at', -1)])
    db.replacement_reports.create_index([('user_id', 1), ('created_at', -1)])
    db.replacement_reports.create_index('customer_claim_key', unique=True, sparse=True)
    db.customer_sessions.create_index([('account_id', 1), ('public_id', 1)])
    db.customer_auth_challenges.create_index([('telegram_id', 1), ('kind', 1), ('status', 1), ('paired_at', -1)])


def load_session(app):
    token = request.cookies.get(COOKIE, '')
    if not re.fullmatch(r'[A-Za-z0-9_-]{40,100}', token): token = ''
    saved = app.db.customer_sessions.find_one({'_id': digest(token), 'expires_at': {'$gt': now()}}) if token else None
    if not saved:
        token = secrets.token_urlsafe(32)
        saved = {'_id': digest(token), 'csrf': secrets.token_urlsafe(32), 'expires_at': now() + timedelta(days=7)}
        app.db.customer_sessions.insert_one(saved)
        g.customer_cookie = token
    g.customer_session = saved
    touched = saved.get('last_seen_at') or saved.get('authenticated_at')
    if not touched or touched.replace(tzinfo=timezone.utc) < now() - timedelta(minutes=5):
        fields = {'last_seen_at': now()}
        if not saved.get('public_id'): fields['public_id'] = secrets.token_hex(12)
        if not saved.get('user_agent'): fields['user_agent'] = request.user_agent.string[:200]
        app.db.customer_sessions.update_one({'_id': saved['_id']}, {'$set': fields})
        saved.update(fields)
    g.customer_account = app.db.customer_accounts.find_one({'_id': saved.get('account_id')}) if saved.get('account_id') else None
    if g.customer_account and g.customer_account.get('merged_into'):
        rotate_session(app)
        g.customer_account = None
    g.customer_user = app.db.users.find_one({'user_id': g.customer_account['user_id']}) if g.customer_account else None
    if g.customer_user and g.customer_user.get('blocked'):
        abort(403, 'Your account is blocked. Contact support.')


def csrf():
    if not hmac.compare_digest(str(request.form.get('csrf_token', '')), str(g.customer_session['csrf'])):
        abort(400, 'Your form expired. Refresh the page and try again.')


def rotate_session(app, account=None):
    old = g.customer_session['_id']
    token = secrets.token_urlsafe(32)
    saved = {'_id': digest(token), 'csrf': secrets.token_urlsafe(32), 'expires_at': now() + timedelta(days=7),
        'public_id': secrets.token_hex(12), 'created_at': now(), 'last_seen_at': now(),
        'user_agent': request.user_agent.string[:200], 'language': g.customer_session.get('language', 'en'),
        'language_selected':g.customer_session.get('language_selected',False)}
    if account:
        saved.update(account_id=account['_id'], authenticated_at=now())
        user=app.db.users.find_one({'user_id':account['user_id']},{'language':1}) or {}
        if saved['language_selected']:
            if user.get('language') != saved['language']:
                app.db.users.update_one({'user_id':account['user_id']},{'$set':{'language':saved['language']}})
        else: saved['language']=user.get('language') or saved['language']
    app.db.customer_sessions.insert_one(saved)
    app.db.customer_sessions.delete_one({'_id': old})
    g.customer_session, g.customer_cookie = saved, token


def limited(app, identity, maximum, seconds=900):
    bucket = int(now().timestamp()) // seconds
    key = digest(identity) + ':' + str(bucket)
    row = app.db.customer_auth_limits.find_one_and_update({'_id': key}, {'$inc': {'count': 1},
        '$setOnInsert': {'expires_at': now() + timedelta(seconds=seconds * 2)}},
        upsert=True, return_document=ReturnDocument.AFTER)
    if row['count'] > maximum: abort(429, 'Too many attempts. Please try again later.')


def email_address(value):
    value = str(value or '').strip().casefold()
    if len(value) > 254 or not re.fullmatch(r'[^\s<>@,;:\\"\[\]]+@[^\s<>@,;:\\"\[\]]+\.[^\s<>@,;:\\"\[\]]+', value):
        raise ValueError('Enter a valid email address.')
    return value


def _code_hash(app, challenge, code):
    return hmac.new(str(app.config['SECRET_KEY']).encode(), (challenge + ':' + code).encode(), hashlib.sha256).hexdigest()


def send_email(settings, address, code):
    from web_admin.customer_i18n import translate
    t=lambda text:translate(text,settings.get('customer_language','en'))
    message = EmailMessage()
    message['Subject'] = settings['customer_site_name'] + ' · ' + t('sign-in code')
    message['From'], message['To'] = settings['customer_email_from'], address
    message.set_content(t('Your sign-in code is') + ': ' + code + '\n\n' + t('It expires in 10 minutes. Do not share this code. If you did not request it, ignore this email.'))
    context = ssl.create_default_context()
    options = dict(host=settings['customer_smtp_host'], port=int(settings['customer_smtp_port']), timeout=8)
    connection = smtplib.SMTP_SSL(context=context, **options) if settings['customer_smtp_security'] == 'ssl' else smtplib.SMTP(**options)
    with connection as server:
        if settings['customer_smtp_security'] == 'starttls': server.starttls(context=context)
        if settings['customer_smtp_username']:
            server.login(settings['customer_smtp_username'], settings['customer_smtp_password'])
        server.send_message(message)


def request_email(app, settings, address):
    if settings['customer_email_enabled'] != '1': raise ValueError('Email sign-in is not enabled yet.')
    address = email_address(address)
    limited(app, 'email-ip:' + (request.remote_addr or ''), 20)
    limited(app, 'email:' + address, 5)
    raw, code = secrets.token_urlsafe(32), f'{secrets.randbelow(1000000):06d}'
    record = {'_id': digest(raw), 'kind': 'email', 'email': address, 'session': g.customer_session['_id'],
              'code_hash': _code_hash(app, raw, code), 'attempts': 0, 'expires_at': now() + timedelta(minutes=10)}
    if g.customer_account: record['link_account_id'] = g.customer_account['_id']
    app.db.customer_auth_challenges.delete_many({'session': record['session'], 'kind': 'email'})
    app.db.customer_auth_challenges.insert_one(record)
    try: send_email({**settings,'customer_language':getattr(g,'customer_language','en')}, address, code)
    except Exception:
        app.db.customer_auth_challenges.delete_one({'_id': record['_id']})
        app.logger.warning('Customer verification email could not be sent; check SMTP settings.')
        raise ValueError('The email could not be sent. Please try again later or sign in with Telegram.') from None
    return raw


def _empty_customer(app, uid):
    user = app.db.users.find_one({'user_id': uid}) or {}
    return (not user.get('wallet_inr') and not user.get('wallet_usdt') and not user.get('api_wallet_debits')
        and not app.db.orders.find_one({'user_id': uid}, {'_id': 1})
        and not app.db.customer_funding.find_one({'user_id': uid}, {'_id': 1})
        and not app.db.pending_payments.find_one({'user_id': uid}, {'_id': 1})
        and not app.db.customer_stock_watches.find_one({'user_id':uid,'active':True}, {'_id':1})
        and not app.db.stock_subscriptions.find_one({'user_id':uid,'active':True}, {'_id':1})
        and not app.db.wallet_ledger.find_one({'user_id': uid}, {'_id': 1}))


def finish_email(app, raw, code):
    limited(app, 'verify-ip:' + (request.remote_addr or ''), 40)
    record = app.db.customer_auth_challenges.find_one_and_update({'_id': digest(raw), 'kind': 'email',
        'session': g.customer_session['_id'], 'expires_at': {'$gt': now()}, 'attempts': {'$lt': 5}},
        {'$inc': {'attempts': 1}}, return_document=ReturnDocument.AFTER)
    if not record or not re.fullmatch(r'[0-9]{6}', code) or not hmac.compare_digest(_code_hash(app, raw, code), record['code_hash']):
        raise ValueError('The code is incorrect, expired or already used.')
    if not app.db.customer_auth_challenges.delete_one({'_id': record['_id'], 'code_hash': record['code_hash']}).deleted_count:
        raise ValueError('The code has already been used.')
    account = merges.by_email(app.db, record['email'])
    if record.get('link_account_id'):
        if not g.customer_account or g.customer_account['_id'] != record['link_account_id']:
            raise ValueError('Your sign-in changed. Request a fresh verification code.')
        if account and account['_id'] != g.customer_account['_id']:
            return merges.propose(app, g.customer_account, account)
        account = g.customer_account
        addresses = [record['email']] + ([account['email']] if account.get('email') else [])
        app.db.customer_accounts.update_one({'_id': account['_id']}, {'$set': {
            'email': account.get('email') or record['email'], 'email_verified_at': now()},
            '$addToSet': {'login_emails': {'$each': addresses}}})
    elif not account:
        uid = new_customer_id()
        account = {'_id': secrets.token_hex(16), 'email': record['email'], 'login_emails': [record['email']], 'user_id': uid, 'email_verified_at': now(), 'created_at': now()}
        try: app.db.customer_accounts.insert_one(account)
        except DuplicateKeyError:
            account = merges.by_email(app.db, record['email'])
        app.db.users.update_one({'user_id': account['user_id']}, {'$setOnInsert': {
            'user_id': account['user_id'], 'account_type': 'email', 'username': record['email'],
            'wallet_usdt': 0.0, 'wallet_inr': 0.0, 'blocked': False, 'language':g.customer_session.get('language','en'), 'joined_at': now()}}, upsert=True)
    rotate_session(app, account)
    return account


def telegram_requested(app, raw):
    if not TOKEN.fullmatch(raw):
        return None
    return app.db.customer_auth_challenges.find_one({'_id': digest(raw), 'kind': TICKET, 'expires_at': {'$gt': now()}})


def _browser_code(app, raw):
    return f"{int(_code_hash(app, raw, 'telegram-browser-code'), 16) % 10000:04d}"


def begin_telegram(app, settings, username, ticket=None):
    bot_token = settings.get('bot_token')
    if not bot_token or not username:
        raise ValueError('Telegram sign-in is not available right now. Please try again.')
    session_id = g.customer_session['_id']
    limited(app, 'telegram-start-ip:' + (request.remote_addr or ''), 30, 300)
    limited(app, 'telegram-start-session:' + session_id, 6, 300)
    raw = secrets.token_urlsafe(24)
    record = {'_id': digest(raw), 'kind': CHALLENGE, 'session': session_id, 'bot_username': username,
              'status': 'pending', 'attempts': 0, 'expires_at': now() + timedelta(minutes=LIFETIME_MINUTES)}
    record['code_hash'] = proof(bot_token, record['_id'], _browser_code(app, raw))
    if g.customer_account:
        record['link_account_id'] = g.customer_account['_id']
    if ticket is not None:
        saved = (app.db.customer_auth_challenges.find_one_and_delete(
            {'_id': digest(ticket), 'kind': TICKET, 'expires_at': {'$gt': now()}})
            if TOKEN.fullmatch(ticket) else None)
        if not saved:
            raise ValueError('This Telegram link expired. Send /weblogin for a new link.')
        record.update(telegram_id=saved['telegram_id'], telegram_ticket_id=saved['_id'], paired_at=now())
    previous = g.customer_session.get('telegram_web_start')
    app.db.customer_auth_challenges.insert_one(record)
    app.db.customer_sessions.update_one({'_id': session_id}, {'$set': {'telegram_web_start': raw}})
    if previous:
        app.db.customer_auth_challenges.delete_one({'_id': digest(previous), 'session': session_id, 'kind': CHALLENGE})
    return 'https://t.me/' + username + '?start=weblogin_' + raw


def _telegram_browser_query():
    raw = g.customer_session.get('telegram_web_start')
    return raw, {'_id': digest(raw), 'kind': CHALLENGE, 'session': g.customer_session['_id'],
                 'expires_at': {'$gt': now()}} if raw else None


def telegram_state(app):
    raw, query = _telegram_browser_query()
    row = app.db.customer_auth_challenges.find_one(query, {'code_hash': 0}) if query else None
    if not row or row['attempts'] >= MAX_ATTEMPTS:
        return {'state': 'expired'}
    row.update(
        state='approved' if row['status'] == 'approved' else 'incorrect' if row['attempts'] else 'pending',
        code=_browser_code(app, raw),
        telegram_url='https://t.me/' + row['bot_username'] + '?start=weblogin_' + raw)
    return row


def finish_telegram(app):
    raw, query = _telegram_browser_query()
    current = g.customer_account
    if not query:
        raise ValueError('This code expired. Start a new sign-in.')
    record = app.db.customer_auth_challenges.find_one_and_delete({**query,
        'status': 'approved', 'attempts': {'$lt': MAX_ATTEMPTS}, 'link_account_id': current['_id'] if current else None})
    if not record or not app.db.customer_sessions.update_one(
            {'_id': g.customer_session['_id'], 'telegram_web_start': raw},
            {'$unset': {'telegram_web_start': ''}}).matched_count:
        raise ValueError('This code expired. Start a new sign-in.')
    uid = record['telegram_id']
    if isinstance(uid, bool) or not isinstance(uid, int) or not 0 < uid < (1 << 52):
        raise ValueError('Telegram did not return a valid user ID.')
    app.db.users.update_one({'user_id': uid}, {'$setOnInsert': {'user_id': uid, 'username': record.get('telegram_username', ''),
        'wallet_usdt': 0.0, 'wallet_inr': 0.0, 'blocked': False, 'language': 'en', 'joined_at': now()}}, upsert=True)
    if app.db.users.find_one({'user_id': uid, 'blocked': True}, {'_id': 1}):
        raise ValueError('This Telegram account is blocked. Contact support.')
    account = app.db.customer_accounts.find_one({'telegram_id': uid})
    if record.get('link_account_id'):
        current = g.customer_account
        if not current or current['_id'] != record['link_account_id']:
            raise ValueError('Your account changed. Please sign in again.')
        if current.get('telegram_id') and current['telegram_id'] != uid:
            raise ValueError('This website account is already linked to a different Telegram account.')
        if account and account['_id'] != current['_id']:
            return merges.propose(app, current, account)
        old_uid = current['user_id']
        if old_uid != uid and not _empty_customer(app, old_uid):
            target = {'_id': secrets.token_hex(16), 'telegram_id': uid, 'user_id': uid, 'created_at': now()}
            try: app.db.customer_accounts.insert_one(target)
            except DuplicateKeyError: target = app.db.customer_accounts.find_one({'telegram_id': uid})
            return merges.propose(app, current, target)
        if old_uid != uid:
            # Atomically retire an untouched email wallet before repointing it.
            # All wallet writers reject this marker, including concurrent credits.
            retired = app.db.users.update_one({'user_id': old_uid, 'wallet_inr': 0, 'wallet_usdt': 0,
                'wallet_revision': {'$exists': False}, '$or': [{'customer_link_locked': {'$exists': False}}, {'customer_link_locked': uid}]},
                {'$set': {'customer_link_locked': uid}})
            if not retired.matched_count or not _empty_customer(app, old_uid):
                raise ValueError('Wallet activity changed during linking. Contact support before combining accounts.')
        changed = app.db.customer_accounts.update_one({'_id': current['_id'], 'user_id': old_uid}, {'$set': {'telegram_id': uid, 'user_id': uid}})
        if not changed.matched_count: raise ValueError('Your account changed. Please sign in again.')
        account = dict(current, telegram_id=uid, user_id=uid)
    elif not account:
        account = {'_id': secrets.token_hex(16), 'telegram_id': uid, 'user_id': uid, 'created_at': now()}
        try: app.db.customer_accounts.insert_one(account)
        except DuplicateKeyError: account = app.db.customer_accounts.find_one({'telegram_id': uid})
    rotate_session(app, account)
    return account
