#!/usr/bin/env python
from datetime import timedelta
import json
import re
import unittest
from unittest import mock
from langdetect import LangDetectException
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import PendingRollbackError
from app import create_app, db, gemini, usage
from app.models import (
    Article, AuditLog, Notice, Post, PostEdit, PostTranslation, User)
from app.moderation import utcnow
from app.posts_ext import PostExtError
from app.posts_ext.edits import (
    KEEP_WARNING, PostVersion, admin_set_warning, edit_post, post_history)
from app.posts_ext.translation import Translation, translate_post
from app.posts_ext.warnings import set_content_warning
from app.services import ServiceError
from config import Config

UNAVAILABLE = 'Translation unavailable right now'
NOT_FOUND = 'Post not found.'
NUL_REFUSED = 'Text cannot contain a null character.'
WINDOW_PASSED = 'A post can only be edited within 30 minutes.'
BODY_TOO_LONG = 'A post can be at most 140 characters.'
WARNING_TOO_LONG = 'A content warning can be at most 60 characters.'
ONE_LINE = 'A content warning cannot contain line breaks or tabs.'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def gemini_answer(text):
    return gemini.GeminiResult(text=text, http_status=200, prompt_tokens=None,
                               output_tokens=None)


class FakeUsage:
    """Stands in for app.usage.reserve: it counts in memory and, like the real
    one, commits the session whichever way it answers, which expires every
    instance the caller holds."""

    def __init__(self):
        self.counts = {}
        self.calls = []

    def reserve(self, scope, subject_id, cap, window):
        self.calls.append((scope, subject_id, cap, window))
        key = (scope, subject_id, window)
        taken = self.counts.get(key, 0) < cap
        if taken:
            self.counts[key] = self.counts.get(key, 0) + 1
        db.session.commit()
        return taken


class PostExtCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.admin = self.add_user('root', is_admin=True)
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username, **fields):
        user = User(username=username, email=username + '@example.com',
                    **fields)
        user.set_password('cat')
        db.session.add(user)
        return user

    def add_post(self, author, body='hello there', **fields):
        post = Post(body=body, author=author, **fields)
        db.session.add(post)
        db.session.commit()
        return post

    def add_article(self, author, slug, status):
        article = Article(author_id=author.id, title=slug, slug=slug,
                          status=status)
        db.session.add(article)
        db.session.commit()
        return article

    def watch_locks(self):
        """The SELECT ... FOR UPDATE and FOR NO KEY UPDATE statements the
        session runs from now on, spelled the way PostgreSQL gets them (SQLite
        drops the clause, so the SQL it receives cannot tell)."""
        locks = []

        def record(state):
            if state.is_select:
                sql = str(state.statement.compile(
                    dialect=postgresql.dialect()))
                if re.search(r'FOR (NO KEY )?UPDATE', sql):
                    locks.append(sql)

        db.event.listen(db.session, 'do_orm_execute', record)
        self.addCleanup(db.event.remove, db.session, 'do_orm_execute', record)
        return locks

    def message_of(self, error):
        with self.app.test_request_context():
            return str(error.message)

    def assertRefused(self, status, message, function, *args, **kwargs):
        with self.assertRaises(PostExtError) as raised:
            function(*args, **kwargs)
        self.assertIsInstance(raised.exception, ServiceError)
        self.assertEqual(raised.exception.status, status)
        self.assertEqual(self.message_of(raised.exception), message)


class TranslationCase(PostExtCase):
    def setUp(self):
        super().setUp()
        self.usage = FakeUsage()
        self.reply = gemini_answer('Xin chao')
        self.in_transaction_during_call = []
        reserve = mock.patch.object(usage, 'reserve', autospec=True,
                                    side_effect=self.usage.reserve)
        call = mock.patch.object(gemini, 'call', autospec=True,
                                 side_effect=self.gemini_call)
        self.key = mock.patch.object(gemini, 'gemini_enabled',
                                     return_value=True)
        reserve.start()
        self.call = call.start()
        self.key.start()
        self.addCleanup(reserve.stop)
        self.addCleanup(call.stop)
        self.addCleanup(self.key.stop)
        self.post = self.add_post(self.alice, 'hello there')

    def gemini_call(self, prompt, **kwargs):
        """What gemini.call does around its HTTP request: it writes its row
        and commits the session, which expires every instance, whether Gemini
        answered or failed. `self.reply` is the answer, or the exception."""
        self.in_transaction_during_call.append(db.session.in_transaction())
        db.session.commit()
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def test_translates_with_gemini_and_caches_the_answer(self):
        result = translate_post(self.bob, self.post, 'vi')
        self.assertEqual(result, Translation('Xin chao', False))
        row = db.session.get(PostTranslation, (self.post.id, 'vi'))
        self.assertEqual(row.text, 'Xin chao')

    def test_no_transaction_is_open_while_gemini_answers(self):
        translate_post(self.bob, self.post, 'vi')
        self.assertEqual(self.in_transaction_during_call, [False])

    def test_gemini_is_called_in_plain_text_mode_with_a_60_second_timeout(self):
        translate_post(self.bob, self.post, 'vi')
        self.call.assert_called_once()
        args, kwargs = self.call.call_args
        self.assertIn('Vietnamese', args[0])
        self.assertIn('hello there', args[0])
        self.assertEqual(kwargs['feature'], 'translate')
        self.assertEqual(kwargs['user_id'], self.bob.id)
        self.assertEqual(kwargs['timeout'], 60)
        self.assertFalse(kwargs.get('json_mode', False))

    def test_a_cached_translation_is_served_without_a_gemini_call(self):
        translate_post(self.bob, self.post, 'vi')
        again = translate_post(self.bob, self.post, 'vi')
        self.assertEqual(again, Translation('Xin chao', True))
        self.assertEqual(self.call.call_count, 1)

    def test_the_cache_is_shared_between_readers(self):
        translate_post(self.bob, self.post, 'vi')
        carol = self.add_user('carol')
        db.session.commit()
        self.assertTrue(translate_post(carol, self.post, 'vi').cached)
        self.assertEqual(self.call.call_count, 1)

    def test_the_cache_is_per_language(self):
        translate_post(self.bob, self.post, 'vi')
        self.reply = gemini_answer('Hola')
        result = translate_post(self.bob, self.post, 'es')
        self.assertEqual(result, Translation('Hola', False))
        self.assertEqual(self.call.call_count, 2)
        self.assertEqual(
            db.session.scalar(sa.select(sa.func.count())
                              .select_from(PostTranslation)), 2)

    def test_a_cached_row_is_served_after_the_key_is_unset(self):
        db.session.add(PostTranslation(post_id=self.post.id, lang='fr',
                                       text='Bonjour'))
        db.session.commit()
        self.reply = gemini.GeminiUnavailable()
        with mock.patch.object(gemini, 'gemini_enabled', return_value=False):
            result = translate_post(self.bob, self.post, 'fr')
        self.assertEqual(result, Translation('Bonjour', True))
        self.call.assert_not_called()

    def test_without_a_key_an_uncached_language_is_503_and_costs_no_quota(
            self):
        with mock.patch.object(gemini, 'gemini_enabled', return_value=False):
            for _ in range(3):
                self.assertRefused(503, UNAVAILABLE, translate_post, self.bob,
                                   self.post, 'vi')
        self.assertEqual(self.usage.calls, [])
        self.call.assert_not_called()
        self.assertIsNone(
            db.session.get(PostTranslation, (self.post.id, 'vi')))

    def test_every_supported_language_is_accepted(self):
        for lang in ('en', 'vi', 'es', 'fr', 'ja'):
            self.assertFalse(translate_post(self.bob, self.post, lang).cached)

    def test_an_own_post_is_400(self):
        self.assertRefused(400, 'You cannot translate your own post.',
                           translate_post, self.alice, self.post, 'vi')
        self.call.assert_not_called()

    def test_an_unsupported_language_is_400(self):
        for lang in ('de', 'EN', '', None):
            self.assertRefused(400, 'That language is not supported.',
                               translate_post, self.bob, self.post, lang)
        self.call.assert_not_called()

    def test_a_refused_request_does_not_count_toward_the_cap(self):
        self.assertRefused(400, 'That language is not supported.',
                           translate_post, self.bob, self.post, 'de')
        self.assertRefused(400, 'You cannot translate your own post.',
                           translate_post, self.alice, self.post, 'vi')
        self.assertEqual(self.usage.calls, [])

    def test_the_usage_is_reserved_before_the_cache_is_read(self):
        translate_post(self.bob, self.post, 'vi')
        translate_post(self.bob, self.post, 'vi')
        self.assertEqual(
            self.usage.calls,
            [('translate', self.bob.id, 30, 'hour')] * 2)

    def test_the_31st_request_in_an_hour_is_429(self):
        for _ in range(30):
            translate_post(self.bob, self.post, 'vi')
        self.assertRefused(429, 'Slow down', translate_post, self.bob,
                           self.post, 'vi')
        self.assertEqual(self.call.call_count, 1)

    def test_the_cap_is_per_user(self):
        for _ in range(30):
            translate_post(self.bob, self.post, 'vi')
        carol = self.add_user('carol')
        db.session.commit()
        self.assertTrue(translate_post(carol, self.post, 'vi').cached)

    def test_a_gemini_failure_is_503_and_is_not_cached(self):
        for failure in (gemini.GeminiUnavailable(),
                        gemini.GeminiError('timeout'),
                        gemini.GeminiError('http_error')):
            self.reply = failure
            self.assertRefused(503, UNAVAILABLE, translate_post, self.bob,
                               self.post, 'vi')
        self.assertIsNone(db.session.get(PostTranslation,
                                         (self.post.id, 'vi')))
        self.reply = gemini_answer('Xin chao')
        self.assertEqual(translate_post(self.bob, self.post, 'vi'),
                         Translation('Xin chao', False))

    def test_a_blank_answer_is_503_and_is_not_cached(self):
        for blank in ('  \n ', '\x00', ''):
            self.reply = gemini_answer(blank)
            self.assertRefused(503, UNAVAILABLE, translate_post, self.bob,
                               self.post, 'vi')
        self.assertIsNone(db.session.get(PostTranslation,
                                         (self.post.id, 'vi')))

    def test_the_answer_is_trimmed_and_loses_its_nul_characters(self):
        self.reply = gemini_answer('\nXin\x00 chao\n')
        self.assertEqual(translate_post(self.bob, self.post, 'vi').text,
                         'Xin chao')
        self.assertEqual(
            db.session.get(PostTranslation, (self.post.id, 'vi')).text,
            'Xin chao')

    def test_an_answer_over_1000_characters_is_503_and_is_not_cached(self):
        self.reply = gemini_answer('x' * 1001)
        self.assertRefused(503, UNAVAILABLE, translate_post, self.bob,
                           self.post, 'vi')
        self.assertIsNone(db.session.get(PostTranslation,
                                         (self.post.id, 'vi')))
        self.reply = gemini_answer('x' * 1000)
        self.assertEqual(translate_post(self.bob, self.post, 'vi'),
                         Translation('x' * 1000, False))
        self.assertEqual(
            db.session.get(PostTranslation, (self.post.id, 'vi')).text,
            'x' * 1000)

    def test_a_post_already_in_the_language_comes_back_as_it_is(self):
        post = self.add_post(self.alice, 'xin chao ban', language='vi')
        result = translate_post(self.bob, post, 'vi')
        self.assertEqual(result, Translation('xin chao ban', True))
        self.call.assert_not_called()
        self.assertEqual(self.usage.calls, [])
        self.assertEqual(
            db.session.scalar(sa.select(sa.func.count())
                              .select_from(PostTranslation)), 0)

    def test_another_language_than_the_posts_is_still_translated(self):
        post = self.add_post(self.alice, 'xin chao ban', language='vi')
        self.assertEqual(translate_post(self.bob, post, 'fr'),
                         Translation('Xin chao', False))

    def test_a_hidden_post_is_404_and_nothing_is_spent(self):
        self.post.hidden = True
        db.session.commit()
        self.assertRefused(404, NOT_FOUND, translate_post, self.bob,
                           self.post, 'vi')
        self.call.assert_not_called()
        self.assertEqual(self.usage.calls, [])

    def test_a_hidden_post_is_404_for_an_admin_too(self):
        self.post.hidden = True
        db.session.commit()
        self.assertRefused(404, NOT_FOUND, translate_post, self.admin,
                           self.post, 'vi')
        self.assertEqual(self.usage.calls, [])

    def test_a_cached_row_of_a_removed_post_is_not_served(self):
        db.session.add(PostTranslation(post_id=self.post.id, lang='vi',
                                       text='Xin chao'))
        self.post.hidden = True
        self.post.moderation_status = 'removed'
        db.session.commit()
        self.assertRefused(404, NOT_FOUND, translate_post, self.bob,
                           self.post, 'vi')
        self.assertEqual(self.usage.calls, [])

    def test_a_post_hidden_after_it_was_loaded_is_404(self):
        self.assertFalse(self.post.hidden)
        db.session.execute(
            sa.update(Post).where(Post.id == self.post.id)
            .values(hidden=True)
            .execution_options(synchronize_session=False))
        self.assertRefused(404, NOT_FOUND, translate_post, self.bob,
                           self.post, 'vi')
        self.call.assert_not_called()

    def test_the_companion_of_an_unpublished_article_is_404(self):
        article = self.add_article(self.alice, 'draft-article', 'draft')
        companion = self.add_post(self.alice, 'An article',
                                  article_id=article.id)
        self.assertRefused(404, NOT_FOUND, translate_post, self.bob,
                           companion, 'vi')
        self.assertEqual(self.usage.calls, [])
        article.status = 'published'
        db.session.commit()
        self.assertEqual(translate_post(self.bob, companion, 'vi'),
                         Translation('Xin chao', False))

    def test_the_post_an_article_names_as_its_companion_is_404_until_published(
            self):
        article = self.add_article(self.alice, 'draft-article', 'unpublished')
        article.companion_post_id = self.post.id
        db.session.commit()
        self.assertRefused(404, NOT_FOUND, translate_post, self.bob,
                           self.post, 'vi')
        article.status = 'published'
        db.session.commit()
        self.assertFalse(translate_post(self.bob, self.post, 'vi').cached)

    def test_the_post_row_is_locked_while_the_translation_is_stored(self):
        locks = self.watch_locks()
        translate_post(self.bob, self.post, 'vi')
        self.assertEqual(len(locks), 1)
        self.assertIn('post.body', locks[0])
        self.assertIn('FOR NO KEY UPDATE', locks[0])

    def test_a_translation_stored_by_a_peer_meanwhile_is_kept(self):
        post_id = self.post.id

        def peer_stores_first(prompt, **kwargs):
            db.session.execute(sa.insert(PostTranslation).values(
                post_id=post_id, lang='vi', text='Chao'))
            db.session.commit()
            return gemini_answer('Xin chao')

        self.call.side_effect = peer_stores_first
        result = translate_post(self.bob, self.post, 'vi')
        self.assertEqual(result, Translation('Xin chao', False))
        [row] = db.session.scalars(sa.select(PostTranslation)).all()
        self.assertEqual((row.post_id, row.lang, row.text),
                         (post_id, 'vi', 'Chao'))

    def test_an_edit_during_the_call_keeps_the_old_text_out_of_the_cache(self):
        post_id = self.post.id

        def edit_meanwhile(prompt, **kwargs):
            db.session.execute(sa.update(Post).where(Post.id == post_id)
                               .values(body='changed'))
            db.session.commit()
            return gemini_answer('Xin chao')

        self.call.side_effect = edit_meanwhile
        result = translate_post(self.bob, self.post, 'vi')
        self.assertEqual(result, Translation('Xin chao', False))
        self.assertIsNone(db.session.get(PostTranslation, (post_id, 'vi')))


class ContentWarningCase(PostExtCase):
    def setUp(self):
        super().setUp()
        self.post = self.add_post(self.alice)

    def audit_rows(self, action):
        return db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == action)).all()

    def notices(self, kind):
        return db.session.scalars(
            sa.select(Notice).where(Notice.kind == kind)).all()

    def test_an_admin_sets_a_warning(self):
        result = set_content_warning(self.admin, self.post, 'spoilers')
        self.assertIs(result, self.post)
        self.assertEqual(db.session.get(Post, self.post.id).content_warning,
                         'spoilers')

    def test_the_author_is_notified_and_an_audit_row_is_written(self):
        set_content_warning(self.admin, self.post, 'spoilers')
        [notice] = self.notices('content_warning_added')
        self.assertEqual(notice.user_id, self.alice.id)
        self.assertEqual(notice.post_id, self.post.id)
        [entry] = self.audit_rows('content_warning_added')
        self.assertEqual(entry.actor_id, self.admin.id)
        self.assertEqual(entry.post_id, self.post.id)

    def test_an_admin_removes_a_warning(self):
        set_content_warning(self.admin, self.post, 'spoilers')
        set_content_warning(self.admin, self.post, None)
        self.assertIsNone(db.session.get(Post, self.post.id).content_warning)
        [notice] = self.notices('content_warning_removed')
        self.assertEqual(notice.user_id, self.alice.id)
        self.assertEqual(notice.post_id, self.post.id)
        [entry] = self.audit_rows('content_warning_removed')
        self.assertEqual(entry.actor_id, self.admin.id)

    def test_a_warning_the_author_set_can_be_replaced_and_removed(self):
        post = self.add_post(self.alice, 'mine', content_warning='long')
        set_content_warning(self.admin, post, 'loud')
        self.assertEqual(post.content_warning, 'loud')
        set_content_warning(self.admin, post, None)
        self.assertIsNone(post.content_warning)
        self.assertEqual(len(self.notices('content_warning_added')), 1)
        self.assertEqual(len(self.notices('content_warning_removed')), 1)

    def test_the_text_is_trimmed(self):
        set_content_warning(self.admin, self.post, '  spoilers  ')
        self.assertEqual(self.post.content_warning, 'spoilers')

    def test_a_non_admin_is_403(self):
        for user in (self.alice, self.bob):
            self.assertRefused(
                403, 'Only admins can change content warnings.',
                set_content_warning, user, self.post, 'spoilers')
        self.assertIsNone(self.post.content_warning)
        self.assertEqual(self.notices('content_warning_added'), [])
        self.assertEqual(self.audit_rows('content_warning_added'), [])

    def test_a_non_text_warning_is_400(self):
        for text in (5, ['a']):
            self.assertRefused(
                400, 'Write a content warning, or remove it.',
                set_content_warning, self.admin, self.post, text)

    def test_a_blank_warning_removes_the_warning(self):
        post = self.add_post(self.alice, 'mine', content_warning='long')
        set_content_warning(self.admin, post, '   ')
        self.assertIsNone(db.session.get(Post, post.id).content_warning)
        [notice] = self.notices('content_warning_removed')
        self.assertEqual(notice.user_id, self.alice.id)
        [entry] = self.audit_rows('content_warning_removed')
        self.assertEqual(entry.actor_id, self.admin.id)

    def test_a_blank_warning_on_a_post_without_one_writes_nothing(self):
        for text in ('', '   '):
            set_content_warning(self.admin, self.post, text)
        self.assertIsNone(self.post.content_warning)
        self.assertEqual(self.notices('content_warning_removed'), [])
        self.assertEqual(self.audit_rows('content_warning_removed'), [])

    def test_a_warning_with_a_nul_character_is_400(self):
        self.assertRefused(400, NUL_REFUSED, set_content_warning, self.admin,
                           self.post, 'spoi\x00lers')
        self.assertIsNone(self.post.content_warning)
        set_content_warning(self.admin, self.post, 'spoilers')
        self.assertEqual(self.post.content_warning, 'spoilers')

    def test_an_admin_warning_their_own_post_sends_no_notice(self):
        post = self.add_post(self.admin, 'my own post')
        set_content_warning(self.admin, post, 'spoilers')
        set_content_warning(self.admin, post, None)
        self.assertEqual(self.notices('content_warning_added'), [])
        self.assertEqual(self.notices('content_warning_removed'), [])
        self.assertEqual(len(self.audit_rows('content_warning_added')), 1)
        self.assertEqual(len(self.audit_rows('content_warning_removed')), 1)
        self.assertIsNone(post.content_warning)

    def test_a_warning_is_at_most_60_characters(self):
        self.assertRefused(400, WARNING_TOO_LONG, set_content_warning,
                           self.admin, self.post, 'x' * 61)
        self.assertIsNone(self.post.content_warning)
        set_content_warning(self.admin, self.post, 'x' * 60)
        self.assertEqual(self.post.content_warning, 'x' * 60)

    def test_setting_the_same_warning_again_writes_nothing(self):
        set_content_warning(self.admin, self.post, 'spoilers')
        set_content_warning(self.admin, self.post, 'spoilers')
        self.assertEqual(len(self.notices('content_warning_added')), 1)
        self.assertEqual(len(self.audit_rows('content_warning_added')), 1)

    def test_removing_a_warning_that_is_not_there_writes_nothing(self):
        set_content_warning(self.admin, self.post, None)
        self.assertEqual(self.notices('content_warning_removed'), [])
        self.assertEqual(self.audit_rows('content_warning_removed'), [])


class EditCase(PostExtCase):
    def setUp(self):
        super().setUp()
        self.post = self.add_post(self.alice, 'first draft')

    def age(self, post, minutes):
        post.timestamp = utcnow() - timedelta(minutes=minutes)
        db.session.commit()

    def stored_edits(self, post):
        return db.session.scalars(
            sa.select(PostEdit).where(PostEdit.post_id == post.id)
            .order_by(PostEdit.version)).all()

    def audit_actions(self):
        return [entry.action for entry in db.session.scalars(
            sa.select(AuditLog).order_by(AuditLog.id)).all()]

    def removal_notices(self):
        return db.session.scalars(sa.select(Notice).where(
            Notice.kind == 'content_warning_removed')).all()

    def warning_rows(self, post):
        """The warning entries of the post's audit log, oldest first, as
        (action, actor id, text)."""
        return [(entry.action, entry.actor_id,
                 json.loads(entry.detail_json)['text'])
                for entry in db.session.scalars(
                    sa.select(AuditLog).where(
                        AuditLog.post_id == post.id,
                        AuditLog.action.in_((
                            'content_warning_added',
                            'content_warning_removed')))
                    .order_by(AuditLog.id)).all()]

    def test_an_edit_replaces_the_body_and_keeps_the_old_version(self):
        result = edit_post(self.alice, self.post, 'second draft', None)
        self.assertIs(result, self.post)
        self.assertEqual(self.post.body, 'second draft')
        [stored] = self.stored_edits(self.post)
        self.assertEqual(stored.version, 1)
        self.assertEqual(stored.body, 'first draft')
        self.assertIsNone(stored.content_warning)

    def test_an_edit_sets_edited_at(self):
        self.assertIsNone(self.post.edited_at)
        moment = utcnow()
        edit_post(self.alice, self.post, 'second draft', None, now=moment)
        self.assertEqual(self.post.edited_at, moment)

    def test_the_content_warning_is_replaced_with_the_body(self):
        post = self.add_post(self.alice, 'with warning', content_warning='old')
        edit_post(self.alice, post, 'with new warning', ' new ')
        self.assertEqual(post.content_warning, 'new')
        [stored] = self.stored_edits(post)
        self.assertEqual(stored.content_warning, 'old')

    def test_a_blank_or_missing_warning_removes_it(self):
        post = self.add_post(self.alice, 'with warning', content_warning='old')
        edit_post(self.alice, post, 'without warning', '  ')
        self.assertIsNone(post.content_warning)
        edit_post(self.alice, post, 'still without', None)
        self.assertIsNone(post.content_warning)

    def test_the_edit_is_audited(self):
        edit_post(self.alice, self.post, 'second draft', None)
        [entry] = db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == 'post_edited')).all()
        self.assertEqual(entry.actor_id, self.alice.id)
        self.assertEqual(entry.post_id, self.post.id)

    def test_an_edit_clears_the_translations_of_that_post_only(self):
        other = self.add_post(self.bob, 'unrelated')
        db.session.add_all([
            PostTranslation(post_id=self.post.id, lang='vi', text='a'),
            PostTranslation(post_id=self.post.id, lang='fr', text='b'),
            PostTranslation(post_id=other.id, lang='vi', text='c')])
        db.session.commit()
        edit_post(self.alice, self.post, 'second draft', None)
        rows = db.session.scalars(sa.select(PostTranslation)).all()
        self.assertEqual([(row.post_id, row.lang) for row in rows],
                         [(other.id, 'vi')])

    def test_the_language_is_detected_again(self):
        with mock.patch('app.posts_ext.edits.detect',
                        return_value='fr') as detect:
            edit_post(self.alice, self.post, 'bonjour tout le monde', None)
        detect.assert_called_once_with('bonjour tout le monde')
        self.assertEqual(self.post.language, 'fr')

    def test_an_undetectable_language_is_empty(self):
        self.post.language = 'en'
        db.session.commit()
        with mock.patch('app.posts_ext.edits.detect',
                        side_effect=LangDetectException(0, 'no features')):
            edit_post(self.alice, self.post, '12345', None)
        self.assertEqual(self.post.language, '')

    def test_an_edit_that_changes_nothing_is_not_stored(self):
        edit_post(self.alice, self.post, '  first draft ', None)
        self.assertEqual(self.stored_edits(self.post), [])
        self.assertIsNone(self.post.edited_at)

    def test_only_the_author_may_edit(self):
        for user in (self.bob, self.admin):
            self.assertRefused(403, 'You can only edit your own posts.',
                               edit_post, user, self.post, 'hijacked', None)
        self.assertEqual(self.post.body, 'first draft')
        self.assertEqual(self.stored_edits(self.post), [])

    def test_an_edit_29_minutes_in_is_allowed(self):
        self.age(self.post, 29)
        edit_post(self.alice, self.post, 'second draft', None)
        self.assertEqual(self.post.body, 'second draft')

    def test_an_edit_at_31_minutes_is_409(self):
        self.age(self.post, 31)
        self.assertRefused(409, WINDOW_PASSED, edit_post, self.alice,
                           self.post, 'late', None)
        self.assertEqual(self.post.body, 'first draft')
        self.assertIsNone(self.post.edited_at)
        self.assertEqual(self.stored_edits(self.post), [])

    def test_the_window_runs_from_the_post_time_not_the_last_edit(self):
        edit_post(self.alice, self.post, 'second draft', None)
        self.age(self.post, 31)
        self.assertRefused(409, WINDOW_PASSED, edit_post, self.alice,
                           self.post, 'third draft', None)

    def test_the_window_follows_the_now_it_is_given(self):
        moment = self.post.timestamp + timedelta(minutes=31)
        self.assertRefused(409, WINDOW_PASSED, edit_post, self.alice,
                           self.post, 'late', None, now=moment)
        edit_post(self.alice, self.post, 'in time', None,
                  now=self.post.timestamp + timedelta(minutes=29))
        self.assertEqual(self.post.body, 'in time')

    def test_exactly_30_minutes_is_allowed_and_a_second_more_is_not(self):
        written = self.post.timestamp
        self.assertRefused(
            409, WINDOW_PASSED, edit_post, self.alice, self.post, 'late',
            None, now=written + timedelta(minutes=30, seconds=1))
        self.assertEqual(self.post.body, 'first draft')
        edit_post(self.alice, self.post, 'on the dot', None,
                  now=written + timedelta(minutes=30))
        self.assertEqual(self.post.body, 'on the dot')

    def test_a_hidden_post_cannot_be_edited(self):
        self.post.hidden = True
        self.post.moderation_status = 'hidden_pending'
        db.session.commit()
        self.assertRefused(409, 'This post can no longer be edited.',
                           edit_post, self.alice, self.post, 'second', None)

    def test_a_removed_post_cannot_be_edited(self):
        self.post.hidden = True
        self.post.moderation_status = 'removed'
        db.session.commit()
        self.assertRefused(409, 'This post can no longer be edited.',
                           edit_post, self.alice, self.post, 'second', None)
        self.assertEqual(self.post.body, 'first draft')

    def test_the_body_must_be_text_and_not_empty(self):
        for body in ('', '   ', None, 7):
            self.assertRefused(400, 'A post cannot be empty.', edit_post,
                               self.alice, self.post, body, None)

    def test_the_140_character_limit_holds(self):
        self.assertRefused(400, BODY_TOO_LONG, edit_post, self.alice,
                           self.post, 'x' * 141, None)
        self.assertEqual(self.post.body, 'first draft')
        edit_post(self.alice, self.post, 'x' * 140, None)
        self.assertEqual(self.post.body, 'x' * 140)

    def test_the_content_warning_is_at_most_60_characters(self):
        self.assertRefused(400, WARNING_TOO_LONG, edit_post, self.alice,
                           self.post, 'second draft', 'x' * 61)
        self.assertRefused(400, 'The content warning must be text.',
                           edit_post, self.alice, self.post, 'second draft',
                           3)
        self.assertEqual(self.post.body, 'first draft')
        edit_post(self.alice, self.post, 'second draft', 'x' * 60)
        self.assertEqual(self.post.content_warning, 'x' * 60)

    def test_a_text_with_a_nul_character_is_400_and_leaves_the_session_usable(
            self):
        for body in ('first\x00draft', '\x00'):
            self.assertRefused(400, NUL_REFUSED, edit_post, self.alice,
                               self.post, body, None)
        self.assertRefused(400, NUL_REFUSED, edit_post, self.alice,
                           self.post, 'second draft', 'spoi\x00lers')
        self.assertEqual(self.post.body, 'first draft')
        edit_post(self.alice, self.post, 'second draft', None)
        self.assertEqual(self.post.body, 'second draft')

    def test_the_companion_post_of_an_article_is_409(self):
        article = self.add_article(self.alice, 'an-article', 'published')
        post = self.add_post(self.alice, 'An article', article_id=article.id)
        self.assertRefused(409, 'Edit the article instead.', edit_post,
                           self.alice, post, 'Another title', None)
        self.assertEqual(post.body, 'An article')
        self.assertEqual(self.stored_edits(post), [])

    def test_a_content_warning_only_edit_keeps_the_translations_and_language(
            self):
        self.post.language = 'en'
        db.session.add(PostTranslation(post_id=self.post.id, lang='vi',
                                       text='a'))
        db.session.commit()
        with mock.patch('app.posts_ext.edits.detect') as detect:
            edit_post(self.alice, self.post, 'first draft', 'spoilers')
        detect.assert_not_called()
        self.assertEqual(self.post.content_warning, 'spoilers')
        self.assertEqual(self.post.body, 'first draft')
        self.assertEqual(self.post.language, 'en')
        self.assertIsNotNone(self.post.edited_at)
        self.assertEqual(
            db.session.scalar(sa.select(sa.func.count())
                              .select_from(PostTranslation)), 1)
        [stored] = self.stored_edits(self.post)
        self.assertEqual((stored.version, stored.body, stored.content_warning),
                         (1, 'first draft', None))

    def test_a_removal_committed_after_the_post_was_loaded_is_seen(self):
        self.assertFalse(self.post.hidden)
        db.session.execute(
            sa.update(Post).where(Post.id == self.post.id)
            .values(hidden=True, moderation_status='removed')
            .execution_options(synchronize_session=False))
        self.assertRefused(409, 'This post can no longer be edited.',
                           edit_post, self.alice, self.post, 'second', None)
        self.assertEqual(self.post.body, 'first draft')
        self.assertEqual(self.stored_edits(self.post), [])

    def test_a_stale_instance_does_not_lose_the_edit_that_landed_first(self):
        stale = self.post
        self.assertEqual(stale.body, 'first draft')
        db.session.expunge(stale)
        fresh = db.session.get(Post, stale.id)
        edit_post(self.alice, fresh, 'second draft', None)
        db.session.expunge(fresh)
        db.session.add(stale)
        self.assertEqual(stale.body, 'first draft')
        edit_post(self.alice, stale, 'third draft', None)
        self.assertEqual(stale.body, 'third draft')
        self.assertEqual(
            [(v.version, v.body, v.current) for v in post_history(stale, self.alice)],
            [(1, 'first draft', False), (2, 'second draft', False),
             (3, 'third draft', True)])

    def test_an_edit_locks_the_post_row(self):
        locks = self.watch_locks()
        edit_post(self.alice, self.post, 'second draft', None)
        self.assertEqual(len(locks), 1)
        self.assertIn('FROM post', locks[0])
        self.assertIn('FOR NO KEY UPDATE', locks[0])

    def test_nobody_but_the_author_takes_the_lock(self):
        locks = self.watch_locks()
        for user in (self.bob, self.admin):
            self.assertRefused(403, 'You can only edit your own posts.',
                               edit_post, user, self.post, 'hijacked', None)
        self.assertEqual(locks, [])

    def test_a_refusal_lets_go_of_the_lock_and_the_transaction(self):
        fresh = self.add_post(self.alice, 'fresh')
        self.age(self.post, 31)
        cases = (
            (403, 'You can only edit your own posts.', self.bob, self.post,
             'x', None),
            (409, WINDOW_PASSED, self.alice, self.post, 'late', None),
            (400, 'A post cannot be empty.', self.alice, fresh, ' ', None),
            (400, BODY_TOO_LONG, self.alice, fresh, 'x' * 141, None),
            (400, WARNING_TOO_LONG, self.alice, fresh, 'fresh', 'w' * 61))
        for status, message, user, post, body, warning in cases:
            with self.subTest(status=status, message=message):
                self.assertRefused(status, message, edit_post, user, post,
                                   body, warning)
                self.assertFalse(db.session.in_transaction())

    def test_an_edit_that_changes_nothing_lets_go_of_the_lock(self):
        edit_post(self.alice, self.post, 'first draft', None)
        self.assertFalse(db.session.in_transaction())

    def test_a_post_that_is_gone_is_404(self):
        post_id = self.post.id
        db.session.execute(sa.delete(Post).where(Post.id == post_id))
        db.session.commit()
        self.assertRefused(404, NOT_FOUND, edit_post, self.alice, self.post,
                           'second draft', None)
        self.assertFalse(db.session.in_transaction())

    def test_a_post_deleted_after_it_was_loaded_is_404(self):
        self.assertEqual(self.post.user_id, self.alice.id)
        db.session.execute(
            sa.delete(Post).where(Post.id == self.post.id)
            .execution_options(synchronize_session=False))
        self.assertRefused(404, NOT_FOUND, edit_post, self.alice, self.post,
                           'second draft', None)
        self.assertFalse(db.session.in_transaction())

    def test_a_broken_session_is_not_taken_for_a_missing_post(self):
        with mock.patch.object(
                db.session, 'execute',
                side_effect=PendingRollbackError('the session is broken')):
            with self.assertRaises(PendingRollbackError):
                edit_post(self.alice, self.post, 'second draft', None)

    def set_by_admin(self, post, text='spoilers'):
        set_content_warning(self.admin, post, text)
        self.assertEqual(post.content_warning, text)

    def test_an_edit_without_a_warning_keeps_one_an_admin_set(self):
        self.set_by_admin(self.post)
        edit_post(self.alice, self.post, 'second draft', None)
        self.assertEqual(self.post.body, 'second draft')
        self.assertEqual(self.post.content_warning, 'spoilers')
        self.assertEqual(self.audit_actions(),
                         ['content_warning_added', 'post_edited'])
        self.assertEqual(self.removal_notices(), [])

    def test_an_edit_of_nothing_but_the_missing_warning_changes_nothing(self):
        self.set_by_admin(self.post)
        edit_post(self.alice, self.post, 'first draft', None)
        self.assertEqual(self.post.content_warning, 'spoilers')
        self.assertIsNone(self.post.edited_at)
        self.assertEqual(self.stored_edits(self.post), [])

    def test_a_blank_warning_cannot_remove_one_an_admin_set(self):
        for blank in ('', '   '):
            with self.subTest(blank=blank):
                post = self.add_post(self.alice, 'with warning')
                self.set_by_admin(post)
                edit_post(self.alice, post, 'without warning', blank)
                self.assertEqual(post.body, 'without warning')
                self.assertEqual(post.content_warning, 'spoilers')
                [stored] = self.stored_edits(post)
                self.assertEqual(stored.content_warning, 'spoilers')
                self.assertEqual(self.warning_rows(post), [
                    ('content_warning_added', self.admin.id, 'spoilers')])

    def test_new_text_cannot_replace_a_warning_an_admin_set(self):
        self.set_by_admin(self.post)
        for warning in ('mine', 'w' * 61, 'two\nlines'):
            with self.subTest(warning=warning):
                edit_post(self.alice, self.post, 'draft ' + warning[:3],
                          warning)
                self.assertEqual(self.post.content_warning, 'spoilers')
        self.assertTrue(admin_set_warning(self.post))
        self.assertEqual(self.warning_rows(self.post), [
            ('content_warning_added', self.admin.id, 'spoilers')])

    def test_an_edit_that_only_asks_to_change_an_admin_warning_changes_nothing(
            self):
        self.set_by_admin(self.post)
        edit_post(self.alice, self.post, 'first draft', '')
        edit_post(self.alice, self.post, 'first draft', 'mine')
        self.assertEqual(self.post.content_warning, 'spoilers')
        self.assertIsNone(self.post.edited_at)
        self.assertEqual(self.stored_edits(self.post), [])

    def test_keep_warning_leaves_any_warning_as_it_is(self):
        warned = self.add_post(self.alice, 'with warning',
                               content_warning='old')
        edit_post(self.alice, warned, 'a new body', KEEP_WARNING)
        self.assertEqual((warned.body, warned.content_warning),
                         ('a new body', 'old'))
        self.set_by_admin(self.post)
        edit_post(self.alice, self.post, 'a new body', KEEP_WARNING)
        self.assertEqual(self.post.content_warning, 'spoilers')
        edit_post(self.alice, warned, 'a newer body', None)
        self.assertIsNone(warned.content_warning)
        self.assertEqual(self.removal_notices(), [])
        self.assertEqual(self.warning_rows(self.post), [
            ('content_warning_added', self.admin.id, 'spoilers')])

    def test_none_removes_a_warning_the_author_wrote(self):
        post = self.add_post(self.alice, 'with warning', content_warning='old')
        edit_post(self.alice, post, 'without warning', None)
        self.assertIsNone(post.content_warning)

    def test_none_removes_a_warning_the_author_wrote_after_the_admins_went(
            self):
        self.set_by_admin(self.post)
        set_content_warning(self.admin, self.post, None)
        edit_post(self.alice, self.post, 'second draft', 'mine')
        edit_post(self.alice, self.post, 'third draft', None)
        self.assertIsNone(self.post.content_warning)

    def test_none_removes_a_warning_an_admin_set_on_their_own_post(self):
        post = self.add_post(self.admin, 'admin post')
        self.set_by_admin(post)
        edit_post(self.admin, post, 'edited admin post', None)
        self.assertIsNone(post.content_warning)

    def test_a_warning_an_admin_set_again_is_kept_again(self):
        self.set_by_admin(self.post)
        edit_post(self.alice, self.post, 'second draft', '')
        self.assertEqual(self.post.content_warning, 'spoilers')
        set_content_warning(self.admin, self.post, None)
        self.set_by_admin(self.post, 'graphic')
        edit_post(self.alice, self.post, 'third draft', None)
        self.assertEqual(self.post.content_warning, 'graphic')

    def test_an_edit_that_changes_the_warning_audits_it_under_the_author(self):
        post = self.add_post(self.alice, 'with warning', content_warning='old')
        edit_post(self.alice, post, 'with warning', ' new ')
        self.assertEqual(self.warning_rows(post),
                         [('content_warning_added', self.alice.id, 'new')])
        edit_post(self.alice, post, 'with warning', '')
        edit_post(self.alice, post, 'with warning', 'again')
        edit_post(self.alice, post, 'with warning', None)
        self.assertEqual(self.warning_rows(post), [
            ('content_warning_added', self.alice.id, 'new'),
            ('content_warning_removed', self.alice.id, 'new'),
            ('content_warning_added', self.alice.id, 'again'),
            ('content_warning_removed', self.alice.id, 'again')])
        self.assertEqual(self.removal_notices(), [])

    def test_an_edit_that_leaves_the_warning_as_it_is_writes_no_warning_row(
            self):
        warned = self.add_post(self.alice, 'with warning',
                               content_warning='old')
        edit_post(self.alice, warned, 'a new body', ' old ')
        edit_post(self.alice, self.post, 'a new body', None)
        edit_post(self.alice, self.post, 'a newer body', '  ')
        self.assertEqual(self.warning_rows(warned), [])
        self.assertEqual(self.warning_rows(self.post), [])

    def test_a_warning_set_after_the_admin_removed_theirs_is_the_authors(self):
        self.set_by_admin(self.post)
        self.assertTrue(admin_set_warning(self.post))
        set_content_warning(self.admin, self.post, None)
        self.assertFalse(admin_set_warning(self.post))
        edit_post(self.alice, self.post, 'third draft', 'mine')
        self.assertEqual(self.warning_rows(self.post), [
            ('content_warning_added', self.admin.id, 'spoilers'),
            ('content_warning_removed', self.admin.id, 'spoilers'),
            ('content_warning_added', self.alice.id, 'mine')])
        self.assertFalse(admin_set_warning(self.post))
        edit_post(self.alice, self.post, 'fourth draft', 'again')
        self.assertEqual(self.post.content_warning, 'again')
        edit_post(self.alice, self.post, 'fifth draft', None)
        self.assertIsNone(self.post.content_warning)

    def test_the_length_is_checked_before_the_text_is_scanned(self):
        with mock.patch('app.posts_ext.edits.refuse_nul') as scan:
            self.assertRefused(400, BODY_TOO_LONG, edit_post, self.alice,
                               self.post, 'x' * 141 + '\x00', None)
            scan.assert_not_called()
            self.assertRefused(400, WARNING_TOO_LONG, edit_post, self.alice,
                               self.post, 'second draft', 'w' * 61 + '\x00')
            scan.assert_called_once_with('second draft')
        self.assertFalse(db.session.in_transaction())
        self.assertEqual(self.post.body, 'first draft')

    def test_a_warning_is_one_line(self):
        for warning in ('two\nlines', 'cr\rhere', 'tab\there', 'one\r\ntwo'):
            with self.subTest(warning=warning):
                self.assertRefused(400, ONE_LINE, edit_post, self.alice,
                                   self.post, 'second draft', warning)
        self.assertEqual(self.post.body, 'first draft')
        self.assertIsNone(self.post.content_warning)
        self.assertEqual(self.stored_edits(self.post), [])
        self.assertEqual(self.warning_rows(self.post), [])
        edit_post(self.alice, self.post, 'second draft', ' spoilers\n')
        self.assertEqual(self.post.content_warning, 'spoilers')

    def test_a_stored_warning_that_was_not_changed_is_not_checked_again(self):
        for warning in ('two\nlines', 'bell\x07'):
            with self.subTest(warning=warning):
                post = self.add_post(self.alice, 'with warning',
                                     content_warning=warning)
                edit_post(self.alice, post, 'a new body', warning)
                self.assertEqual(post.body, 'a new body')
                self.assertEqual(post.content_warning, warning)
                self.assertEqual(self.warning_rows(post), [])

    def test_a_changed_warning_is_checked_even_when_the_stored_one_was_not(
            self):
        post = self.add_post(self.alice, 'with warning',
                             content_warning='two\nlines')
        self.assertRefused(400, ONE_LINE, edit_post, self.alice, post,
                           'a new body', 'three\nlines')
        self.assertEqual(post.content_warning, 'two\nlines')

    def test_an_edit_reindexes_the_post_with_its_new_body(self):
        indexed = []
        with mock.patch(
                'app.models.add_to_index',
                side_effect=lambda table, obj: indexed.append(
                    (table, obj.id, obj.body))):
            edit_post(self.alice, self.post, 'second draft', None)
        self.assertEqual(indexed, [('post', self.post.id, 'second draft')])

    def test_a_clash_with_another_edit_is_409_and_changes_nothing(self):
        db.session.add(PostEdit(post_id=self.post.id, version=1,
                                body='first draft'))
        db.session.commit()
        with mock.patch('app.posts_ext.edits.last_version', return_value=0):
            self.assertRefused(
                409, 'This post was just edited. Reload it and try again.',
                edit_post, self.alice, self.post, 'second draft', None)
        self.assertEqual(self.post.body, 'first draft')
        self.assertIsNone(self.post.edited_at)
        self.assertEqual(len(self.stored_edits(self.post)), 1)


class HistoryCase(PostExtCase):
    def test_a_stale_instance_does_not_show_the_previous_version_twice(self):
        post = self.add_post(self.alice, 'draft one')
        written = post.timestamp
        edited = written + timedelta(minutes=5)
        db.session.add(PostEdit(post_id=post.id, version=1, body='draft one',
                                created_at=written))
        db.session.execute(
            sa.update(Post).where(Post.id == post.id)
            .values(body='draft two', content_warning='warned',
                    edited_at=edited)
            .execution_options(synchronize_session=False))
        self.assertEqual(post.body, 'draft one')
        self.assertEqual(
            [(v.version, v.body, v.content_warning, v.timestamp, v.current)
             for v in post_history(post, self.alice)],
            [(1, 'draft one', None, written, False),
             (2, 'draft two', 'warned', edited, True)])

    def test_an_unedited_post_has_one_current_version(self):
        post = self.add_post(self.alice, 'only draft', content_warning='cw')
        [version] = post_history(post, self.alice)
        self.assertEqual(version, PostVersion(
            1, 'only draft', 'cw', post.timestamp, True))

    def test_the_history_lists_every_version_oldest_to_current(self):
        post = self.add_post(self.alice, 'draft one')
        written = post.timestamp
        first = written + timedelta(minutes=5)
        second = written + timedelta(minutes=10)
        edit_post(self.alice, post, 'draft two', 'warned', now=first)
        edit_post(self.alice, post, 'draft three', None, now=second)
        history = post_history(post, self.alice)
        self.assertEqual(
            [(v.version, v.body, v.content_warning, v.timestamp, v.current)
             for v in history],
            [(1, 'draft one', None, written, False),
             (2, 'draft two', 'warned', first, False),
             (3, 'draft three', None, second, True)])

    def test_the_history_of_one_post_leaves_out_the_others(self):
        post = self.add_post(self.alice, 'mine')
        other = self.add_post(self.bob, 'theirs')
        edit_post(self.bob, other, 'theirs, edited', None)
        self.assertEqual([v.body for v in post_history(post, self.alice)], ['mine'])

    def test_a_hidden_or_removed_post_has_no_history(self):
        post = self.add_post(self.alice, 'draft one')
        edit_post(self.alice, post, 'draft two', 'warned')
        for status in ('hidden_pending', 'removed'):
            post.hidden = True
            post.moderation_status = status
            db.session.commit()
            self.assertRefused(404, NOT_FOUND, post_history, post, self.alice)
        post.hidden = False
        post.moderation_status = 'visible'
        db.session.commit()
        self.assertEqual([v.body for v in post_history(post, self.alice)],
                         ['draft one', 'draft two'])

    def test_a_post_hidden_after_it_was_loaded_has_no_history(self):
        post = self.add_post(self.alice, 'draft one')
        self.assertFalse(post.hidden)
        db.session.execute(
            sa.update(Post).where(Post.id == post.id).values(hidden=True)
            .execution_options(synchronize_session=False))
        self.assertRefused(404, NOT_FOUND, post_history, post, self.alice)

    def test_the_companion_of_an_unpublished_article_has_no_history(self):
        article = self.add_article(self.alice, 'draft-article', 'draft')
        companion = self.add_post(self.alice, 'An article',
                                  article_id=article.id)
        self.assertRefused(404, NOT_FOUND, post_history, companion, self.alice)
        article.status = 'published'
        db.session.commit()
        self.assertEqual([v.body for v in post_history(companion, self.alice)],
                         ['An article'])

    def test_a_version_serializes_with_an_iso_z_timestamp(self):
        post = self.add_post(self.alice, 'draft one')
        moment = utcnow()
        edit_post(self.alice, post, 'draft two', None, now=moment)
        first, current = [v.to_dict() for v in post_history(post, self.alice)]
        self.assertEqual(set(first), {'version', 'body', 'content_warning',
                                      'timestamp', 'current'})
        self.assertTrue(first['timestamp'].endswith('Z'))
        self.assertEqual(current['timestamp'],
                         moment.isoformat() + 'Z')
        self.assertEqual((first['current'], current['current']),
                         (False, True))


if __name__ == '__main__':
    unittest.main(verbosity=2)
