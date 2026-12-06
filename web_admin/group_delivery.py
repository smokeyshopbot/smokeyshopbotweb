"""Cached validation for announcements sent directly to groups or channels."""
import hashlib
from datetime import datetime, timezone


def validate_group(db, shop, chat_id):
    reference = str(chat_id)
    fingerprint = hashlib.sha256(str(shop.get_bot_token()).encode()).hexdigest()
    current = datetime.now(timezone.utc)
    allowed = {'group', 'supergroup', 'channel'}
    saved = db.runtime_config.find_one({'key': 'group_announcements_target', 'reference': reference,
                                       'token_fingerprint': fingerprint}) or {}
    checked = saved.get('updated_at')
    if checked and saved.get('chat_type') in allowed and 0 <= (current - checked.replace(tzinfo=timezone.utc)).total_seconds() < 300:
        return {'ok': True, 'chat_type': saved['chat_type']}
    status = shop._telegram_http_result('getChat', {'chat_id': chat_id})
    if not status.get('ok'):
        status = dict(status)
        status['error'] = f"Announcement chat {reference}: {status.get('error', 'Could not access this chat.')}"
        if 'chat not found' in status['error'].lower():
            status['error'] += ' Check the chat ID or username and add the bot configured in this WebAdmin.'
        return status
    chat_type = (status.get('result') or {}).get('type')
    if chat_type not in allowed:
        return {'ok': False, 'status_code': 400, 'error': 'The announcement destination must be a group or channel.'}
    # Content protection is allowed: announcements are sent directly.
    db.runtime_config.update_one({'key': 'group_announcements_target'}, {'$set': {
        'reference': reference, 'token_fingerprint': fingerprint, 'updated_at': current,
        'chat_type': chat_type}}, upsert=True)
    return {'ok': True, 'chat_type': chat_type}
