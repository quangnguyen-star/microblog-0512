#!/usr/bin/env python
import dataclasses
import io
import logging
import random
import unittest
import warnings
from PIL import Image
from PIL.PngImagePlugin import PngInfo
import sqlalchemy as sa
from werkzeug.datastructures import FileStorage
from app import create_app, db
from app.messaging import MessagingError
from app.messaging.images import (
    MAX_PIXELS, ProcessedImage, load_image_for, process_upload)
from app.messaging.rules import IMAGE_MAX_BYTES, IMAGE_MAX_SIDE
from app.models import (
    Conversation, ConversationParticipant, DirectMessage, DirectMessageImage,
    MessageReport, User, UserBlock)
from app.moderation import utcnow
from config import Config

USERS = ('ann', 'bob', 'cyd')
SECRET_MAKE = 'SecretCam 9000'
SECRET_TEXT = 'topsecret-author'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def encode(image, image_format, **options):
    buffer = io.BytesIO()
    image.save(buffer, image_format, **options)
    return buffer.getvalue()


def png_bytes(size=(40, 30), mode='RGB', color=(200, 30, 30), **options):
    return encode(Image.new(mode, size, color), 'PNG', **options)


def jpeg_bytes(size=(40, 30), color=(30, 200, 30), **options):
    return encode(Image.new('RGB', size, color), 'JPEG', **options)


def noise_image(side=200):
    pixels = random.Random(7).randbytes(side * side * 3)
    return Image.frombytes('RGB', (side, side), pixels)


def upload(data, filename='photo.png', content_type='image/png'):
    return FileStorage(stream=io.BytesIO(data), filename=filename,
                       content_type=content_type)


def decoded(processed):
    return Image.open(io.BytesIO(processed.data))


class RecordCollector(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def exif_with(orientation):
    exif = Image.Exif()
    exif[0x0112] = orientation
    exif[0x010F] = SECRET_MAKE
    return exif.tobytes()


class ProcessUploadCase(unittest.TestCase):
    def refused(self, data, filename='photo.png', content_type='image/png'):
        with self.assertRaises(MessagingError) as caught:
            process_upload(upload(data, filename, content_type))
        return caught.exception.status

    def test_a_large_png_is_resized_to_the_limit_on_its_long_side(self):
        processed = process_upload(upload(png_bytes((4000, 2000))))
        self.assertEqual((processed.width, processed.height),
                         (IMAGE_MAX_SIDE, IMAGE_MAX_SIDE // 2))
        self.assertEqual(processed.mime, 'image/png')
        image = decoded(processed)
        self.assertEqual(image.format, 'PNG')
        self.assertEqual(image.size, (processed.width, processed.height))

    def test_a_tall_image_is_limited_on_its_height(self):
        processed = process_upload(upload(png_bytes((1000, 4000))))
        self.assertEqual((processed.width, processed.height),
                         (IMAGE_MAX_SIDE // 4, IMAGE_MAX_SIDE))

    def test_a_large_jpeg_is_resized_and_stays_a_jpeg(self):
        processed = process_upload(upload(
            jpeg_bytes((3200, 1600)), 'photo.jpg', 'image/jpeg'))
        self.assertEqual((processed.width, processed.height),
                         (IMAGE_MAX_SIDE, IMAGE_MAX_SIDE // 2))
        self.assertEqual(processed.mime, 'image/jpeg')
        self.assertEqual(decoded(processed).format, 'JPEG')

    def test_a_small_image_is_not_enlarged(self):
        processed = process_upload(upload(png_bytes((40, 30))))
        self.assertEqual((processed.width, processed.height), (40, 30))
        self.assertEqual(decoded(processed).size, (40, 30))

    def test_an_image_at_the_limit_is_kept_and_one_pixel_over_is_reduced(self):
        at_limit = process_upload(upload(png_bytes((IMAGE_MAX_SIDE, 10))))
        self.assertEqual((at_limit.width, at_limit.height),
                         (IMAGE_MAX_SIDE, 10))
        over = process_upload(upload(png_bytes((IMAGE_MAX_SIDE + 1, 10))))
        self.assertEqual(over.width, IMAGE_MAX_SIDE)

    def test_the_result_is_a_frozen_processed_image(self):
        processed = process_upload(upload(png_bytes()))
        self.assertIsInstance(processed, ProcessedImage)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            processed.width = 1

    def test_the_exif_orientation_is_applied_and_the_exif_is_dropped(self):
        source = Image.new('RGB', (60, 30), (255, 0, 0))
        source.paste((0, 0, 255), (30, 0, 60, 30))
        data = encode(source, 'JPEG', exif=exif_with(6))
        self.assertIn(SECRET_MAKE.encode(), data)
        processed = process_upload(upload(data, 'photo.jpg', 'image/jpeg'))
        self.assertEqual((processed.width, processed.height), (30, 60))
        image = decoded(processed)
        self.assertEqual(image.size, (30, 60))
        top, bottom = image.getpixel((15, 5)), image.getpixel((15, 55))
        self.assertGreater(top[0], 200)
        self.assertLess(top[2], 60)
        self.assertGreater(bottom[2], 200)
        self.assertLess(bottom[0], 60)
        self.assertEqual(len(image.getexif()), 0)
        self.assertNotIn('exif', image.info)
        self.assertNotIn(SECRET_MAKE.encode(), processed.data)

    def test_png_text_exif_and_profile_chunks_are_dropped(self):
        info = PngInfo()
        info.add_text('Author', SECRET_TEXT)
        data = png_bytes((20, 20), pnginfo=info, exif=exif_with(1),
                         icc_profile=b'profile-bytes')
        for secret in (SECRET_TEXT, SECRET_MAKE):
            self.assertIn(secret.encode(), data)
        processed = process_upload(upload(data))
        for secret in (SECRET_TEXT, SECRET_MAKE, 'profile-bytes'):
            self.assertNotIn(secret.encode(), processed.data)
        image = decoded(processed)
        self.assertEqual(image.text, {})
        self.assertEqual(len(image.getexif()), 0)

    def test_the_decoded_format_decides_the_mime_not_the_name(self):
        as_jpeg = process_upload(upload(
            png_bytes(), 'photo.jpg', 'image/jpeg'))
        self.assertEqual(as_jpeg.mime, 'image/png')
        self.assertEqual(decoded(as_jpeg).format, 'PNG')
        as_png = process_upload(upload(jpeg_bytes(), 'photo.png', 'image/png'))
        self.assertEqual(as_png.mime, 'image/jpeg')
        self.assertEqual(decoded(as_png).format, 'JPEG')

    def test_a_jpeg_with_a_second_picture_is_stored_as_a_jpeg(self):
        data = encode(Image.new('RGB', (30, 30), (255, 0, 0)), 'MPO',
                      save_all=True,
                      append_images=[Image.new('RGB', (30, 30), (0, 0, 255))])
        self.assertEqual(Image.open(io.BytesIO(data)).format, 'MPO')
        processed = process_upload(upload(data, 'photo.jpg', 'image/jpeg'))
        self.assertEqual(processed.mime, 'image/jpeg')
        self.assertEqual(decoded(processed).format, 'JPEG')

    def test_transparency_survives_for_rgba_and_palette_pngs(self):
        rgba = process_upload(upload(
            png_bytes((20, 20), 'RGBA', (1, 2, 3, 0))))
        self.assertEqual(decoded(rgba).getpixel((1, 1)), (1, 2, 3, 0))
        palette = Image.new('P', (20, 20))
        palette.putpalette([255, 0, 0] * 256)
        data = encode(palette, 'PNG', transparency=0)
        indexed = process_upload(upload(data))
        self.assertEqual(decoded(indexed).getpixel((1, 1)), (255, 0, 0, 0))

    def test_a_cmyk_jpeg_is_stored_as_rgb(self):
        data = encode(Image.new('CMYK', (20, 20), (0, 0, 0, 0)), 'JPEG')
        processed = process_upload(upload(data, 'photo.jpg', 'image/jpeg'))
        self.assertEqual(decoded(processed).mode, 'RGB')

    def test_a_file_one_byte_over_the_limit_is_413(self):
        small = png_bytes()
        data = small + b'\0' * (IMAGE_MAX_BYTES + 1 - len(small))
        self.assertEqual(len(data), IMAGE_MAX_BYTES + 1)
        self.assertEqual(self.refused(data), 413)

    def test_a_file_at_or_just_under_the_limit_is_accepted(self):
        small = png_bytes()
        for size in (IMAGE_MAX_BYTES - 1, IMAGE_MAX_BYTES):
            with self.subTest(size=size):
                data = small + b'\0' * (size - len(small))
                self.assertEqual(len(data), size)
                processed = process_upload(upload(data))
                self.assertEqual((processed.width, processed.height),
                                 (40, 30))

    def test_no_more_than_the_limit_plus_one_byte_is_read(self):
        class CountingStream(io.BytesIO):
            served = 0

            def read(self, size=-1):
                chunk = super().read(size)
                self.served += len(chunk)
                return chunk

        stream = CountingStream(b'\0' * (IMAGE_MAX_BYTES * 2))
        with self.assertRaises(MessagingError) as caught:
            process_upload(FileStorage(stream=stream, filename='big.png'))
        self.assertEqual(caught.exception.status, 413)
        self.assertEqual(stream.served, IMAGE_MAX_BYTES + 1)

    def test_text_named_png_is_400(self):
        self.assertEqual(
            self.refused(b'this is not an image at all', 'photo.png',
                         'image/png'), 400)

    def test_an_empty_file_is_400(self):
        self.assertEqual(self.refused(b''), 400)

    def test_gif_webp_and_bmp_are_400_even_when_named_png(self):
        small = Image.new('RGB', (10, 10), (5, 5, 5))
        for image_format in ('GIF', 'WEBP', 'BMP'):
            with self.subTest(image_format=image_format):
                data = encode(small, image_format)
                self.assertEqual(self.refused(data, 'photo.png',
                                              'image/png'), 400)

    def test_a_truncated_jpeg_is_400(self):
        data = encode(noise_image(), 'JPEG')
        self.assertEqual(self.refused(data[:len(data) // 2], 'photo.jpg',
                                      'image/jpeg'), 400)

    def test_a_truncated_png_is_400(self):
        data = encode(noise_image(), 'PNG')
        self.assertEqual(self.refused(data[:len(data) // 2]), 400)

    def test_a_decompression_bomb_is_400(self):
        # A blank 1-bit PNG is a few kilobytes however many pixels it has.
        # The smaller one opens with only a warning from Pillow, the larger
        # one is just past the point where Pillow refuses it itself, and both
        # are refused here.
        warn_side = int(MAX_PIXELS ** 0.5) + 100
        refuse_side = int((2 * MAX_PIXELS) ** 0.5) + 100
        for side in (warn_side, refuse_side):
            with self.subTest(side=side):
                data = encode(Image.new('1', (side, side)), 'PNG')
                self.assertLess(len(data), IMAGE_MAX_BYTES)
                with warnings.catch_warnings():
                    warnings.simplefilter(
                        'ignore', Image.DecompressionBombWarning)
                    self.assertEqual(self.refused(data), 400)

    def test_a_refused_upload_logs_nothing(self):
        collector = RecordCollector()
        root = logging.getLogger()
        level = root.level
        root.addHandler(collector)
        root.setLevel(logging.DEBUG)
        try:
            self.refused(b'not an image', 'secret-name.png')
            process_upload(upload(png_bytes(), 'secret-name.png'))
        finally:
            root.removeHandler(collector)
            root.setLevel(level)
        ours = [record.name for record in collector.records
                if not record.name.startswith('PIL')]
        self.assertEqual(ours, [])


class MessageImageCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            for name in USERS:
                self.add_user(name)
            self.add_user('ada', is_admin=True)
            self.add_user('mona', is_moderator=True)
            db.session.commit()
        self.clients = {}

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def add_user(self, username, **flags):
        user = User(username=username, email=username + '@example.com',
                    **flags)
        user.set_password('cat')
        db.session.add(user)

    def user(self, username):
        return db.session.scalar(
            sa.select(User).where(User.username == username))

    def client_of(self, username):
        if username not in self.clients:
            client = self.app.test_client()
            response = client.post('/auth/login', data={
                'username': username, 'password': 'cat'})
            self.assertEqual(response.status_code, 302)
            self.clients[username] = client
        return self.clients[username]

    def make_message(self, sender, recipient, data=None, image=True,
                     **fields):
        with self.app.app_context():
            first, second = self.user(sender), self.user(recipient)
            low, high = Conversation.pair_ids(first.id, second.id)
            conversation = db.session.scalar(sa.select(Conversation).where(
                Conversation.user_low_id == low,
                Conversation.user_high_id == high))
            if conversation is None:
                conversation = Conversation(
                    user_low_id=low, user_high_id=high,
                    created_by_id=first.id)
                for member in (first, second):
                    conversation.participants.append(
                        ConversationParticipant(user_id=member.id))
                db.session.add(conversation)
            message = DirectMessage(conversation=conversation, sender=first,
                                    body='look', **fields)
            if image:
                processed = process_upload(upload(data or png_bytes()))
                message.image = DirectMessageImage(
                    data=processed.data, mime=processed.mime,
                    width=processed.width, height=processed.height)
            db.session.add(message)
            db.session.commit()
            return message.id

    def stored(self, message_id):
        with self.app.app_context():
            row = db.session.get(DirectMessageImage, message_id)
            return row.data, row.mime

    def report(self, message_id, reporter='bob', status='open'):
        with self.app.app_context():
            db.session.add(MessageReport(
                message_id=message_id, reporter_id=self.user(reporter).id,
                reason='spam', status=status))
            db.session.commit()

    def block(self, blocker, blocked):
        with self.app.app_context():
            db.session.add(UserBlock(blocker_id=self.user(blocker).id,
                                     blocked_id=self.user(blocked).id))
            db.session.commit()

    def delete(self, message_id):
        with self.app.app_context():
            db.session.get(DirectMessage, message_id).deleted_at = utcnow()
            db.session.commit()

    def get(self, username, message_id):
        return self.client_of(username).get(
            '/messages/image/%d' % message_id)

    def statuses(self, message_id, usernames):
        return {name: self.get(name, message_id).status_code
                for name in usernames}

    def service_status(self, username, message_id):
        with self.app.app_context():
            with self.assertRaises(MessagingError) as caught:
                load_image_for(self.user(username), message_id)
            return caught.exception.status

    def test_the_sender_gets_the_image_bytes_and_mime(self):
        message_id = self.make_message('ann', 'bob')
        data, mime = self.stored(message_id)
        response = self.get('ann', message_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, data)
        self.assertEqual(response.mimetype, 'image/png')
        self.assertEqual(mime, 'image/png')

    def test_the_other_participant_gets_the_image_too(self):
        message_id = self.make_message('ann', 'bob')
        response = self.get('bob', message_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, self.stored(message_id)[0])

    def test_the_response_carries_the_stored_mime_and_both_headers(self):
        for data, mime in ((png_bytes(), 'image/png'),
                           (jpeg_bytes(), 'image/jpeg')):
            with self.subTest(mime=mime):
                message_id = self.make_message('ann', 'bob', data)
                response = self.get('bob', message_id)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, mime)
                self.assertEqual(response.headers['Cache-Control'],
                                 'private, no-store')
                self.assertEqual(response.headers['X-Content-Type-Options'],
                                 'nosniff')

    def test_a_stranger_is_refused(self):
        message_id = self.make_message('ann', 'bob')
        self.assertEqual(self.get('cyd', message_id).status_code, 403)

    def test_an_admin_is_refused_without_an_open_report(self):
        message_id = self.make_message('ann', 'bob')
        self.assertEqual(self.get('ada', message_id).status_code, 403)

    def test_an_admin_gets_the_image_while_it_has_an_open_report(self):
        message_id = self.make_message('ann', 'bob')
        self.report(message_id)
        response = self.get('ada', message_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, self.stored(message_id)[0])

    def test_a_decided_report_no_longer_opens_the_image_to_an_admin(self):
        message_id = self.make_message('ann', 'bob')
        self.report(message_id, status='dismissed')
        self.assertEqual(self.get('ada', message_id).status_code, 403)

    def test_a_report_on_another_message_does_not_open_this_one(self):
        message_id = self.make_message('ann', 'bob')
        other_id = self.make_message('ann', 'bob')
        self.report(other_id)
        self.assertEqual(self.statuses(message_id, ('ada',)), {'ada': 403})
        self.assertEqual(self.statuses(other_id, ('ada',)), {'ada': 200})

    def test_a_moderator_and_a_stranger_are_refused_despite_an_open_report(
            self):
        message_id = self.make_message('ann', 'bob')
        self.report(message_id)
        self.assertEqual(
            self.statuses(message_id, ('mona', 'cyd')),
            {'mona': 403, 'cyd': 403})

    def test_a_deleted_message_is_not_found_for_a_participant(self):
        message_id = self.make_message('ann', 'bob')
        self.delete(message_id)
        self.assertEqual(self.statuses(message_id, ('ann', 'bob')),
                         {'ann': 404, 'bob': 404})

    def test_an_admin_can_still_see_a_deleted_message_with_an_open_report(
            self):
        message_id = self.make_message('ann', 'bob')
        self.report(message_id)
        self.delete(message_id)
        self.assertEqual(self.get('ada', message_id).status_code, 200)

    def test_a_message_without_an_image_is_not_found(self):
        message_id = self.make_message('ann', 'bob', image=False)
        self.assertEqual(
            self.statuses(message_id, ('ann', 'bob', 'cyd', 'ada')),
            {'ann': 404, 'bob': 404, 'cyd': 404, 'ada': 404})

    def test_a_message_that_does_not_exist_is_not_found(self):
        self.assertEqual(self.get('ann', 9999).status_code, 404)

    def test_the_blocker_cannot_see_the_image_but_the_blocked_user_can(self):
        message_id = self.make_message('bob', 'ann')
        self.block('ann', 'bob')
        self.assertEqual(self.statuses(message_id, ('ann', 'bob')),
                         {'ann': 404, 'bob': 200})

    def test_an_admin_who_is_a_participant_sees_the_image_without_a_report(
            self):
        message_id = self.make_message('bob', 'ada')
        self.assertEqual(self.statuses(message_id, ('ada', 'bob')),
                         {'ada': 200, 'bob': 200})
        self.assertEqual(self.get('ada', message_id).data,
                         self.stored(message_id)[0])

    def test_an_admin_who_is_a_participant_gets_404_for_a_deleted_message(
            self):
        message_id = self.make_message('bob', 'ada')
        self.delete(message_id)
        self.assertEqual(self.get('ada', message_id).status_code, 404)
        self.report(message_id)
        self.assertEqual(self.get('ada', message_id).status_code, 404)

    def test_an_admin_who_blocked_the_other_side_gets_404_as_the_blocker(
            self):
        message_id = self.make_message('bob', 'ada')
        self.block('ada', 'bob')
        self.assertEqual(self.statuses(message_id, ('ada', 'bob')),
                         {'ada': 404, 'bob': 200})
        self.report(message_id)
        self.assertEqual(self.get('ada', message_id).status_code, 404)

    def test_an_id_outside_the_database_range_is_not_found(self):
        for message_id in (2 ** 63, 2 ** 63 - 1, 2 ** 80):
            with self.subTest(message_id=message_id):
                self.assertEqual(
                    self.statuses(message_id, ('ann', 'ada')),
                    {'ann': 404, 'ada': 404})

    def test_an_anonymous_visitor_is_sent_to_the_login_page(self):
        message_id = self.make_message('ann', 'bob')
        response = self.app.test_client().get(
            '/messages/image/%d' % message_id)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_load_image_for_returns_the_bytes_and_the_mime(self):
        message_id = self.make_message('ann', 'bob', jpeg_bytes())
        with self.app.app_context():
            loaded = load_image_for(self.user('bob'), message_id)
        self.assertEqual(loaded, self.stored(message_id))
        self.assertEqual(loaded[1], 'image/jpeg')

    def test_load_image_for_raises_the_status_the_route_answers_with(self):
        message_id = self.make_message('ann', 'bob')
        no_image_id = self.make_message('ann', 'bob', image=False)
        self.assertEqual(self.service_status('cyd', message_id), 403)
        self.assertEqual(self.service_status('ada', message_id), 403)
        self.assertEqual(self.service_status('ann', no_image_id), 404)
        self.assertEqual(self.service_status('ann', 9999), 404)

    def test_load_image_for_refuses_ids_outside_the_database_range(self):
        for message_id in (2 ** 63, 2 ** 63 - 1, 2 ** 80, 0, -1):
            with self.subTest(message_id=message_id):
                self.assertEqual(self.service_status('ann', message_id), 404)
                self.assertEqual(self.service_status('ada', message_id), 404)


if __name__ == '__main__':
    unittest.main(verbosity=2)
