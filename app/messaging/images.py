"""Validating and storing the image attached to a direct message."""
from dataclasses import dataclass
import io
from flask_babel import lazy_gettext as _l
from PIL import Image, ImageOps
import sqlalchemy as sa
from app import db
from app.messaging import MessagingError
from app.messaging.rules import IMAGE_FORMATS, IMAGE_MAX_BYTES, IMAGE_MAX_SIDE
from app.models import (
    Conversation, DirectMessage, DirectMessageImage, MessageReport, UserBlock)

MAX_PIXELS = 30_000_000
MAX_MESSAGE_ID = 2 ** 63 - 1
JPEG_QUALITY = 85
MIMES = {'JPEG': 'image/jpeg', 'PNG': 'image/png'}

NOT_AN_IMAGE = _l('Upload a JPEG or PNG image.')
TOO_LARGE = _l('The image is too large. The limit is 5 MB.')
NOT_FOUND = _l('Image not found.')
NOT_ALLOWED = _l('You cannot see this image.')

# Pillow warns above this and raises above twice this, so a decompression bomb
# is stopped at the header, before any pixel is decoded.
Image.MAX_IMAGE_PIXELS = MAX_PIXELS


@dataclass(frozen=True)
class ProcessedImage:
    data: bytes
    mime: str
    width: int
    height: int


def decoded_format(image):
    # A JPEG that carries a second picture opens as MPO; its first frame is
    # the ordinary JPEG, which is all that is kept.
    return 'JPEG' if image.format == 'MPO' else image.format


def flatten_for_encoding(image, image_format):
    if image_format == 'JPEG':
        return image if image.mode in ('L', 'RGB') else image.convert('RGB')
    if 'transparency' in image.info:
        return image.convert('RGBA')
    if image.mode == 'P':
        return image.convert('RGB')
    return image


def decode_and_encode(raw):
    # Only the JPEG and PNG readers are tried: a GIF, a WebP or anything else
    # never gets as far as being decoded.
    with Image.open(io.BytesIO(raw), formats=IMAGE_FORMATS) as source:
        image_format = decoded_format(source)
        if image_format not in IMAGE_FORMATS:
            raise ValueError('not a JPEG or PNG')
        if source.width * source.height > MAX_PIXELS:
            raise ValueError('too many pixels')
        image = ImageOps.exif_transpose(source)
    image = flatten_for_encoding(image, image_format)
    image.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE), Image.Resampling.LANCZOS)
    # A fresh image with an empty info dict: nothing the upload carried (EXIF,
    # ICC profile, text chunks, comments) reaches the encoder.
    image.info = {}
    buffer = io.BytesIO()
    if image_format == 'JPEG':
        image.save(buffer, 'JPEG', quality=JPEG_QUALITY, optimize=True)
    else:
        image.save(buffer, 'PNG', optimize=True)
    return ProcessedImage(buffer.getvalue(), MIMES[image_format],
                          image.width, image.height)


def process_upload(file_storage):
    raw = file_storage.read(IMAGE_MAX_BYTES + 1)
    if len(raw) > IMAGE_MAX_BYTES:
        raise MessagingError(413, TOO_LARGE)
    # Pillow raises many different errors on hostile bytes (and nothing in an
    # upload is worth a 500), so every decode failure is the same 400. Nothing
    # about the file is logged.
    try:
        return decode_and_encode(raw)
    except Exception:
        raise MessagingError(400, NOT_AN_IMAGE) from None


def load_image_for(viewer, message_id):
    if not 0 < message_id <= MAX_MESSAGE_ID:
        raise MessagingError(404, NOT_FOUND)
    row = db.session.execute(
        sa.select(DirectMessage.deleted_at, Conversation.user_low_id,
                  Conversation.user_high_id)
        .select_from(DirectMessage)
        .join(Conversation, Conversation.id == DirectMessage.conversation_id)
        .join(DirectMessageImage,
              DirectMessageImage.message_id == DirectMessage.id)
        .where(DirectMessage.id == message_id)).one_or_none()
    if row is None:
        raise MessagingError(404, NOT_FOUND)
    deleted_at, low_id, high_id = row
    if viewer.id in (low_id, high_id):
        other_id = high_id if viewer.id == low_id else low_id
        if deleted_at is not None or blocked_by(viewer.id, other_id):
            raise MessagingError(404, NOT_FOUND)
    elif not (viewer.is_admin and has_open_report(message_id)):
        raise MessagingError(403, NOT_ALLOWED)
    data, mime = db.session.execute(
        sa.select(DirectMessageImage.data, DirectMessageImage.mime)
        .where(DirectMessageImage.message_id == message_id)).one()
    return data, mime


def blocked_by(blocker_id, blocked_id):
    return db.session.scalar(sa.select(sa.exists().where(
        UserBlock.blocker_id == blocker_id,
        UserBlock.blocked_id == blocked_id)))


def has_open_report(message_id):
    return db.session.scalar(sa.select(sa.exists().where(
        MessageReport.message_id == message_id,
        MessageReport.status == 'open')))
