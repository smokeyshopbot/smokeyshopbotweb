"""Small, temporary image attachments shared by a broadcast's delivery jobs."""
import io
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from uuid import uuid4

from PIL import Image, ImageOps, UnidentifiedImageError
from pymongo import ReturnDocument

from utils.message_emojis import units
from utils.notification_limits import NotificationDeferred
from utils.premium_emojis import broadcast_html, plain_product_payload

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_CAPTION = 1024


class BroadcastImageExpired(ValueError):
    pass


def now():
    return datetime.now(timezone.utc)


def image_bytes(upload):
    raw = upload.stream.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError('Choose an image up to 5 MB.')
    try:
        with Image.open(io.BytesIO(raw)) as image:
            w, h = image.size
            if image.format not in {'JPEG', 'PNG', 'WEBP'} or getattr(image, 'is_animated', False):
                raise ValueError('Choose a still JPEG, PNG, or WebP image.')
            if w * h > 16_000_000 or max(w, h) > 20 * min(w, h):
                raise ValueError('Choose an image under 16 megapixels and less than 20 times as wide or tall.')
            image.load()
            pixels = ImageOps.exif_transpose(image)
            pixels.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            if 'A' in pixels.getbands() or 'transparency' in pixels.info:
                layer = pixels.convert('RGBA')
                matte = Image.new('RGBA', layer.size, (255, 255, 255, 255))
                matte.alpha_composite(layer)
                pixels = matte.convert('RGB')
            else:
                pixels = pixels.convert('RGB')
            pixels.info.clear()
            encoded = io.BytesIO()
            pixels.save(encoded, format='JPEG', quality=87, optimize=True)
            return encoded.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError):
        raise ValueError('The upload could not be read as a JPEG, PNG, or WebP image.') from None


class _CaptionLength(HTMLParser):
    def __init__(self):
        super().__init__()
        self.length = 0
        self.visible = False

    def handle_data(self, text):
        self.length += units(text)
        self.visible |= bool(text.strip())


def has_message_text(text):
    counter = _CaptionLength()
    plain = plain_product_payload('sendMessage', {'text': broadcast_html(text), 'parse_mode': 'HTML'})
    counter.feed(plain['text'])
    counter.close()
    return counter.visible


def format_caption(text):
    caption = broadcast_html(text)
    counter = _CaptionLength()
    regular = plain_product_payload('sendPhoto', {'caption': caption, 'parse_mode': 'HTML'})
    counter.feed(regular['caption'])
    counter.close()
    if counter.length > MAX_CAPTION:
        raise ValueError('Image captions must fit within 1,024 characters. Shorten the message or remove the image.')
    return caption


def stage(db, image_id, content):
    # Only one copy of the uploaded bytes is stored, even for large audiences.
    db.broadcast_images.insert_one({'_id': image_id, 'content': content,
                                    'expires_at': now() + timedelta(days=2)})


def _ready(collection, image_id):
    return collection.find_one({'_id': image_id, 'expires_at': {'$gt': now()}},
                               {'file_id': 1}) or {}


@contextmanager
def delivery(db, image_id, snapshot=None):
    collection = db.broadcast_images
    key = ('broadcast_image', image_id)
    ready = snapshot.get(key, lambda: _ready(collection, image_id)) if snapshot else _ready(collection, image_id)
    if ready.get('file_id'):
        yield ready['file_id']
        return
    owner = uuid4().hex
    current = now()
    reserved = collection.find_one_and_update({
        '_id': image_id, 'expires_at': {'$gt': current},
        'content': {'$exists': True}, 'file_id': {'$exists': False},
        '$or': [{'upload_until': {'$exists': False}}, {'upload_until': {'$lte': current}}],
    }, {'$set': {'upload_owner': owner, 'upload_until': current + timedelta(seconds=90)}},
        projection={'content': 1}, return_document=ReturnDocument.AFTER)
    if reserved is None:
        ready = _ready(collection, image_id)
        if ready.get('file_id'):
            if snapshot:
                snapshot.invalidate(key)
            yield ready['file_id']
            return
        if ready:
            raise NotificationDeferred(1)  # Another worker is uploading.
        raise BroadcastImageExpired('Broadcast image expired. Create a new broadcast to attach the image again.')
    try:
        yield reserved['content']
    finally:
        # Publication may already have cleared the lock. A timed-out worker
        # cannot clear a newer worker's lease.
        collection.update_one({'_id': image_id, 'upload_owner': owner},
                              {'$unset': {'upload_until': '', 'upload_owner': ''}})


def remember(db, image_id, result, snapshot=None):
    sizes = result.get('photo') or []
    file_id = next((row['file_id'] for row in reversed(sizes) if row.get('file_id')), None)
    if not file_id:
        return
    db.broadcast_images.update_one({'_id': image_id, 'file_id': {'$exists': False}}, {
        '$set': {'file_id': file_id, 'expires_at': now() + timedelta(days=30)},
        '$unset': {'content': '', 'upload_owner': '', 'upload_until': ''},
    })
    if snapshot:
        snapshot.invalidate(('broadcast_image', image_id))
