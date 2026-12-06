"""Verified account combining with an atomic balance and history migration."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import secrets
from flask import g
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern
from utils.customer_accounts import website_only_id
from utils.data_guard import work_guard
from web_admin.customer_locks import buyer_locks
from utils.stock_subscriptions import subscription_id


def now(): return datetime.now(timezone.utc)


def ensure_indexes(db):
    db.customer_merge_proposals.create_index('expires_at', expireAfterSeconds=0)
    db.customer_accounts.create_index('login_emails', unique=True,
        partialFilterExpression={'login_emails': {'$type': 'array'}})
    db.customer_account_merges.create_index([('target_user_id', 1), ('created_at', -1)])


def by_email(db, address):
    return db.customer_accounts.find_one({'$or': [{'email': address}, {'login_emails': address}], 'merged_into': {'$exists': False}})


def propose(app, current, other):
    authenticated = g.customer_session.get('authenticated_at')
    if not authenticated or authenticated.replace(tzinfo=timezone.utc) < now() - timedelta(minutes=10):
        raise ValueError('Sign in again before combining accounts, then verify the other account.')
    if current['_id'] == other['_id']: return current
    if current.get('telegram_id') and other.get('telegram_id'):
        raise ValueError('These accounts have different Telegram identities. Combine an email-only account with your Telegram account.')
    target, source = (current, other) if current.get('telegram_id') or not other.get('telegram_id') else (other, current)
    for account in (source, target):
        user = app.db.users.find_one({'user_id': account['user_id']}) or {}
        if not user or user.get('blocked') or account.get('merged_into'):
            raise ValueError('One of these accounts is unavailable. Contact support.')
    proposal = {'_id': secrets.token_hex(16), 'session': g.customer_session['_id'], 'current_account_id': current['_id'],
        'source_account_id': source['_id'], 'target_account_id': target['_id'],
        'source_user_id': source['user_id'], 'target_user_id': target['user_id'],
        'created_at': now(), 'expires_at': now() + timedelta(minutes=10)}
    app.db.customer_merge_proposals.insert_one(proposal)
    app.db.customer_sessions.update_one({'_id': g.customer_session['_id']}, {'$set': {'merge_proposal_id': proposal['_id']}})
    g.customer_session['merge_proposal_id'] = proposal['_id']
    return {'merge_required': True}


def pending_proposal(app):
    identifier = g.customer_session.get('merge_proposal_id')
    if not identifier or not g.customer_account: return None
    return app.db.customer_merge_proposals.find_one({'_id': identifier, 'session': g.customer_session['_id'],
        'current_account_id': g.customer_account['_id'], 'expires_at': {'$gt': now()}})


def settled(db, uid, session):
    options = {'session': session}
    if db.orders.find_one({'user_id': uid, '$or': [
        {'status': {'$nin': ['delivered', 'completed', 'failed', 'cancelled', 'expired', 'rejected', 'refunded']}},
        {'wallet_credit_state': {'$in': ['pending', 'review']}},
        {'refund_status': {'$in': ['waiting_user_choice', 'wallet_credit_pending', 'refund_requested', 'pending']}}]}, **options):
        raise ValueError('Finish or cancel pending orders/refunds before combining accounts.')
    for row in db.pending_payments.find({'user_id': uid}, **options):
        if row.get('status') in {'waiting', 'upi_submitted', 'binance_submitted', 'usdt_manual_submitted'}:
            raise ValueError('Finish or cancel pending payments before combining accounts.')
        if row.get('wallet_credit_state') in {'pending', 'review'}:
            raise ValueError('A wallet credit is still processing. Please try combining later.')
        if row.get('pay_type') == 'wallet' and row.get('status') in {'confirmed', 'approved'} and not (
            row.get('wallet_credit_state') in {'done', 'legacy_completed', 'legacy_unverified'} or row.get('wallet_credited_at')):
            raise ValueError('A wallet top-up is still processing. Please try combining later.')
    if db.customer_funding.find_one({'user_id': uid, 'status': 'pending'}, **options):
        raise ValueError('A payment request is waiting for review. Complete it before combining accounts.')
    if db.coupon_redemptions.find_one({'user_id': uid, 'status': {'$in': ['processing', 'pending_stock', 'review']}}, **options):
        raise ValueError('A coupon reward is still processing. Please try combining later.')
    for coupon in db.coupons.find({'pending_count': {'$gt': 0}}, {'pending_claims': 1}, **options):
        if any(claim.get('user_id') == uid for claim in (coupon.get('pending_claims') or {}).values()):
            raise ValueError('A coupon reward is still processing. Please try combining later.')


def drain_outbox(db, user, session):
    for identifier, event in (user.get('wallet_outbox') or {}).items():
        existing = db.wallet_ledger.find_one({'_id': identifier}, session=session)
        if existing and (existing.get('delta') != event.get('delta') or existing.get('user_id') != event.get('user_id')):
            raise ValueError('Wallet history needs review before these accounts can be combined.')
        if not existing: db.wallet_ledger.insert_one(event, session=session)
    if user.get('wallet_outbox'): db.users.update_one({'_id': user['_id']}, {'$unset': {'wallet_outbox': ''}}, session=session)


def apply_merge(db, proposal, session):
    options, identifier = {'session': session}, proposal['_id']
    saved = db.customer_account_merges.find_one({'_id': identifier}, **options)
    if saved: return saved['target_account_id']
    source = db.customer_accounts.find_one({'_id': proposal['source_account_id'], 'merged_into': {'$exists': False}}, **options)
    target = db.customer_accounts.find_one({'_id': proposal['target_account_id'], 'merged_into': {'$exists': False}}, **options)
    if not source or not target or source['user_id'] != proposal['source_user_id'] or target['user_id'] != proposal['target_user_id']:
        raise ValueError('An account changed. Verify both accounts again.')
    src, dst = source['user_id'], target['user_id']
    first, main = db.users.find_one({'user_id': src}, **options), db.users.find_one({'user_id': dst}, **options)
    if not first or not main or first.get('blocked') or main.get('blocked') or first.get('api_wallet_debits'):
        raise ValueError('An account has a pending charge or is unavailable. Please try again later.')
    if first.get('customer_link_locked') != dst: raise ValueError('Account combination is not locked safely. Please retry.')
    settled(db, src, session)
    drain_outbox(db, first, session); drain_outbox(db, main, session)
    references = [r['api_client_order_id'] for r in db.orders.find({'user_id': src,
        'api_client_order_id': {'$type': 'string'}}, {'api_client_order_id': 1}, **options)]
    if references and db.orders.find_one({'api_buyer_user_id': dst, 'api_client_order_id': {'$in': references}}, **options):
        raise ValueError('An order reference conflicts between these accounts. Contact support before combining.')
    totals = {}
    for currency in ('inr', 'usdt'):
        before, primary = Decimal(str(first.get('wallet_' + currency) or 0)), Decimal(str(main.get('wallet_' + currency) or 0))
        if not before.is_finite() or not primary.is_finite() or before < 0 or primary < 0:
            raise ValueError('Wallet balances need review before these accounts can be combined.')
        totals[currency] = {'source': float(before), 'target': float(primary), 'combined': float(before + primary)}
    emails = sorted(set(source.get('login_emails', []) + target.get('login_emails', []) +
                        [item for item in (source.get('email'), target.get('email')) if item]))
    db.customer_accounts.update_one({'_id': source['_id']}, {'$set': {'merged_into': target['_id'], 'merged_at': now()},
        '$unset': {'email': '', 'login_emails': '', 'telegram_id': ''}}, **options)
    fields = {'login_emails': emails}
    if not target.get('email') and emails: fields['email'] = emails[0]
    db.customer_accounts.update_one({'_id': target['_id']}, {'$set': fields}, **options)
    for name in ('orders', 'pending_payments', 'wallet_ledger', 'replacement_reports', 'coupon_redemptions', 'customer_funding'):
        db[name].update_many({'user_id': src, 'original_user_id': {'$exists': False}}, {'$set': {'original_user_id': src}}, **options)
        db[name].update_many({'user_id': src}, {'$set': {'user_id': dst}}, **options)
    db.orders.update_many({'api_buyer_user_id': src}, {'$set': {'api_buyer_user_id': dst}}, **options)
    db.stock_item_ledger.update_many({'current_user_id': src}, {'$set': {'current_user_id': dst}}, **options)
    for coupon in db.coupons.find({'claimed_users.' + str(src): {'$exists': True}}, {'claimed_users': 1}, **options):
        if str(dst) not in coupon['claimed_users']:
            db.coupons.update_one({'_id': coupon['_id']}, {'$set': {
                'claimed_users.' + str(dst): coupon['claimed_users'][str(src)]}}, **options)
    for collection in ('stock_subscriptions', 'customer_stock_watches'):
        for row in db[collection].find({'user_id': src}, **options):
            key = subscription_id(row['product_id'], dst)
            duplicate = db[collection].find_one({'_id': key}, **options)
            if not duplicate:
                updated = {k: v for k, v in row.items() if k not in {'_id', 'pending_job', 'pending_payload', 'pending_key', 'delivery_job'}}
                updated.update(_id=key, user_id=dst, token=secrets.token_hex(16), next_check_at=now())
                db[collection].insert_one(updated, **options)
            elif row.get('active') and not duplicate.get('active'):
                db[collection].update_one({'_id': key}, {'$set': {'active': True, 'token': secrets.token_hex(16),
                    'next_check_at': now()}, '$unset': {'expires_at': '', 'pending_job': '', 'pending_payload': '', 'delivery_job': ''}}, **options)
            db[collection].delete_one({'_id': row['_id']}, **options)
    favorites = list(dict.fromkeys((main.get('favorite_products') or []) + (first.get('favorite_products') or [])))
    db.users.update_one({'_id': main['_id']}, {'$set': {'wallet_inr': totals['inr']['combined'],
        'wallet_usdt': totals['usdt']['combined'], 'favorite_products': favorites},
        '$inc': {'wallet_revision': 1}, '$addToSet': {'merged_user_ids': src}}, **options)
    db.users.update_one({'_id': first['_id']}, {'$set': {'wallet_inr': 0.0, 'wallet_usdt': 0.0,
        'account_merged_into': dst, 'api_enabled': False, 'blocked': True}, '$inc': {'wallet_revision': 1},
        '$unset': {'api_key': '', 'api_key_hash': '', 'wallet_outbox': ''}}, **options)
    db.customer_sessions.delete_many({'account_id': {'$in': [source['_id'], target['_id']]}}, **options)
    db.customer_auth_challenges.delete_many({'link_account_id': {'$in': [source['_id'], target['_id']]}}, **options)
    db.customer_account_merges.insert_one({'_id': identifier, 'source_account_id': source['_id'], 'target_account_id': target['_id'],
        'source_user_id': src, 'target_user_id': dst, 'balances': totals, 'created_at': now(), 'verified_emails': emails}, **options)
    return target['_id']


def transact(db, callback):
    raw = getattr(db, 'raw', db)
    with raw.client.start_session() as session:
        with session.start_transaction(read_concern=ReadConcern('snapshot'), write_concern=WriteConcern('majority'), max_commit_time_ms=5000):
            return callback(raw, session)


def combine(app, proposal):
    db, src, dst = app.db, proposal['source_user_id'], proposal['target_user_id']
    saved = db.customer_account_merges.find_one({'_id': proposal['_id']})
    if saved: return db.customer_accounts.find_one({'_id': saved['target_account_id']})
    if src == dst or not website_only_id(src): raise ValueError('Choose an email-only account to combine.')
    with work_guard(db), buyer_locks(db, [src, dst]):
        source = db.users.find_one({'user_id': src}) or {}
        if source.get('customer_link_locked') not in {None, dst} or source.get('blocked'):
            raise ValueError('This account is already being combined or is unavailable.')
        db.users.update_one({'user_id': src}, {'$set': {'customer_link_locked': dst}})
        try: target_id = transact(db, lambda raw, session: apply_merge(raw, proposal, session))
        except Exception as error:
            saved = db.customer_account_merges.find_one({'_id': proposal['_id']})
            if saved: target_id = saved['target_account_id']
            else:
                account = db.customer_accounts.find_one({'_id': proposal['source_account_id']}) or {}
                if not account.get('merged_into'):
                    db.users.update_one({'user_id': src, 'customer_link_locked': dst,
                        'account_merged_into': {'$exists': False}, 'blocked': {'$ne': True}},
                        {'$unset': {'customer_link_locked': ''}})
                if isinstance(error, ValueError): raise
                app.logger.warning('Account transaction unavailable (%s); retry the same combination.', type(error).__name__)
                raise ValueError('Accounts could not be combined yet. Please retry this same confirmation shortly.') from None
        app.api_runtime.catalog.clear()
        return db.customer_accounts.find_one({'_id': target_id})
