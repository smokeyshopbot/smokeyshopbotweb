"""Customer storefront settings; independent of admin and reseller access."""
from urllib.parse import urlsplit
import os
from utils.buyer_api_settings import normalize_endpoint_url

DEFAULTS = {'customer_site_enabled': '0', 'customer_site_url': '', 'customer_site_name': 'Smokey Shop',
    'customer_email_enabled': '0', 'customer_smtp_host': '', 'customer_smtp_port': '587',
    'customer_smtp_username': '', 'customer_smtp_password': '', 'customer_email_from': '',
    'customer_smtp_security': 'starttls', 'customer_email_notifications_enabled': '1', 'customer_email_messages_per_minute': '30', 'customer_funding_instructions': ''}
SECRETS = {'customer_smtp_password'}


def validate(values):
    result = {key: str(values.get(key, default) or '').strip() for key, default in DEFAULTS.items()}
    try:
        result['customer_site_url'] = normalize_endpoint_url(result['customer_site_url'])
    except ValueError as error:
        raise ValueError(str(error).replace('API endpoint URL', 'Customer website URL')) from None
    if result['customer_site_enabled'] == '1' and not result['customer_site_url']:
        raise ValueError('Enter the public customer website URL before enabling it.')
    if result['customer_site_enabled'] == '1' and str(os.getenv('ADMIN_PANEL_PATH') or values.get('admin_panel_path') or '').strip('/') == 'shop':
        raise ValueError('Change the private admin path from /shop before enabling the customer website.')
    if not 1 <= len(result['customer_site_name']) <= 80:
        raise ValueError('Customer shop name must contain 1–80 characters.')
    if result['customer_smtp_security'] not in {'starttls', 'ssl'}:
        raise ValueError('Choose STARTTLS or SSL for email.')
    try:
        port = int(result['customer_smtp_port'])
        if not 1 <= port <= 65535: raise ValueError()
    except ValueError:
        raise ValueError('SMTP port must be between 1 and 65535.') from None
    if any('\r' in value or '\n' in value for key, value in result.items() if key not in SECRETS | {'customer_funding_instructions'}):
        raise ValueError('Customer website settings must each fit on one line.')
    if result['customer_email_enabled'] == '1':
        if not result['customer_smtp_host'] or '@' not in result['customer_email_from']:
            raise ValueError('Email login requires an SMTP host and a valid From address.')
    try:
        rate = int(result['customer_email_messages_per_minute'])
        if not 1 <= rate <= 600: raise ValueError()
    except ValueError:
        raise ValueError('Email rate must be between 1 and 600 messages per minute.') from None
    for flag in ('customer_site_enabled', 'customer_email_enabled', 'customer_email_notifications_enabled'):
        if result[flag] not in {'0', '1'}: raise ValueError('Choose enabled or disabled.')
    return result


def product_image_url(value, *, strict=False):
    value = str(value or '').strip()
    if not value:
        return ''
    try:
        parts = urlsplit(value)
        if (len(value) <= 1024 and not any(c.isspace() or ord(c) < 32 or c == '\\' for c in value)
                and parts.scheme == 'https' and parts.hostname and not parts.username
                and parts.password is None and not parts.fragment and parts.port in {None, 443}):
            return value
    except ValueError:
        pass
    if strict:
        raise ValueError('Enter a direct HTTPS image URL, or leave it blank to remove the image.')
    return ''
