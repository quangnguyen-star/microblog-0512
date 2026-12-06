#!/usr/bin/env python
from datetime import datetime, timedelta
import os
import tempfile
from threading import Event, Thread
import unittest
from unittest import mock
import requests
import sqlalchemy as sa
from app import create_app, db, gemini, usage
from app.feed import summary
from app.feed.summary import Summary, get_summary, summarise_tag
from app.models import (
    Article, GeminiCall, Post, PostTag, Tag, TagSummary, UsageCounter, User)
from config import Config

FAKE_KEY = 'test-gemini-key'
POST_TARGET = 'app.gemini.requests.post'
CLOCK_TARGET = 'app.feed.summary.utcnow'
NOW = datetime(2026, 12, 6, 10, 30, 15)
ANSWER = 'People are sharing tips and photos.'
SEED = ['snakes are not for everyone', 'a post about code',
        'a post about tea']
BUCKET = 'hour:2026-12-06T10'
NEXT_BUCKET = 'hour:2026-12-06T11'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = FAKE_KEY
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'


class FakeGemini:
    """Stands in for gemini.call: records every prompt, whether the session
    had a transaction open at the time, and either answers with `text` or
    raises `error`."""

    def __init__(self, text=ANSWER):
        self.text = text
        self.error = None
        self.calls = []
        self.in_transaction = []

    def __call__(self, prompt, **options):
        self.calls.append((prompt, options))
        self.in_transaction.append(db.session.in_transaction())
        if self.error is not None:
            raise self.error
        return gemini.GeminiResult(self.text, 200, 10, 5)

    def prompts(self):
        return [prompt for prompt, _ in self.calls]


def upstream(text=ANSWER):
    response = mock.Mock(status_code=200)
    response.json.return_value = {
        'candidates': [{'content': {'parts': [{'text': text}]}}]}
    return response


def stored_summaries():
    return db.session.scalars(sa.select(TagSummary)).all()


def gemini_rows():
    return db.session.scalars(
        sa.select(GeminiCall).order_by(GeminiCall.id)).all()


def posts_of(prompt):
    """The lines of the prompt that carry a post."""
    return [line[2:] for line in prompt.splitlines()
            if line.startswith('- ')]


class SummaryCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.python = Tag(name='python')
        self.other = Tag(name='cooking')
        db.session.add_all([self.python, self.other])
        db.session.commit()
        self.tag_id = self.python.id
        self.addCleanup(summary._generating.clear)
        self.addCleanup(summary.cooldown.clear)
        self.addCleanup(summary.spent_buckets.clear)

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
        self.app_context.pop()

    def add_user(self, username):
        user = User(username=username, email=username + '@example.com')
        db.session.add(user)
        return user

    def add_post(self, author, body, minutes=0, tag=True, **fields):
        """A post `minutes` before NOW, with the python tag unless `tag` is
        another Tag or None. The bodies carry no #tag, so a listener that
        tags from the body adds nothing to the rows written here."""
        post = Post(body=body, author=author, **fields,
                    timestamp=NOW - timedelta(minutes=minutes))
        db.session.add(post)
        db.session.flush()
        if tag is True:
            tag = self.python
        if tag is not None:
            db.session.add(PostTag(post_id=post.id, tag_id=tag.id))
        db.session.commit()
        return post

    def seed(self, tag=True):
        """The least a summary is made from: three posts by two authors,
        older than any post a test adds."""
        self.add_post(self.alice, SEED[0], minutes=500, tag=tag)
        self.add_post(self.bob, SEED[1], minutes=501, tag=tag)
        self.add_post(self.alice, SEED[2], minutes=502, tag=tag)

    def add_summary(self, text, age):
        db.session.add(TagSummary(
            tag_id=self.tag_id, text=text, generated_at=NOW - age))
        db.session.commit()

    def clock(self, moment=NOW):
        return mock.patch(CLOCK_TARGET, return_value=moment)

    def rest_is_over(self):
        """A minute goes by: no tag rests after a failed answer any more."""
        summary.cooldown.clear()


class BareFakeCase(SummaryCase):
    """A fake gemini.call and a tag with no post."""

    def setUp(self):
        super().setUp()
        self.fake = FakeGemini()
        patcher = mock.patch.object(gemini, 'call', self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)


class FakeGeminiCase(BareFakeCase):
    def setUp(self):
        super().setUp()
        self.seed()

    def prompt(self):
        """The one prompt that get_summary sends."""
        get_summary(self.python)
        [prompt] = self.fake.prompts()
        return prompt


class GetSummaryTests(FakeGeminiCase):
    def test_it_asks_gemini_in_plain_text_and_stores_the_answer(self):
        with self.clock():
            result = get_summary(self.python)
        self.assertEqual(result, Summary(ANSWER, NOW))
        [(prompt, options)] = self.fake.calls
        self.assertEqual(options['feature'], 'tag_summary')
        self.assertEqual(options['timeout'], 60)
        self.assertFalse(options.get('json_mode', False))
        self.assertIn('#python', prompt)
        [row] = stored_summaries()
        self.assertEqual((row.tag_id, row.text, row.generated_at),
                         (self.tag_id, ANSWER, NOW))

    def test_a_tag_name_works_as_well_as_a_tag(self):
        for value in ('python', '#Python', ' PYTHON '):
            with self.subTest(value=value):
                self.assertEqual(get_summary(value).text, ANSWER)
        self.assertEqual(len(self.fake.calls), 1)

    def test_an_unknown_tag_has_no_summary_and_costs_no_call(self):
        self.assertIsNone(get_summary('nosuchtag'))
        self.assertIsNone(get_summary(''))
        self.assertIsNone(get_summary(None))
        self.assertIsNone(summarise_tag('nosuchtag'))
        self.assertEqual(self.fake.calls, [])

    def test_a_tag_with_no_visible_post_has_no_summary_and_costs_no_call(self):
        self.assertIsNone(get_summary(self.other))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(stored_summaries(), [])

    def test_the_text_is_cut_to_sixty_words(self):
        self.fake.text = ' '.join('word%d' % number for number in range(100))
        result = get_summary(self.python)
        words = result.text.split(' ')
        self.assertEqual(len(words), 60)
        self.assertEqual((words[0], words[-1]), ('word0', 'word59'))
        self.assertEqual(stored_summaries()[0].text, result.text)

    def test_the_text_is_one_line(self):
        self.fake.text = '  First line.\n\nSecond   line.  '
        self.assertEqual(get_summary(self.python).text,
                         'First line. Second line.')

    def test_an_answer_of_sixty_words_is_kept_whole(self):
        self.fake.text = ' '.join('word%d' % number for number in range(60))
        self.assertEqual(get_summary(self.python).text, self.fake.text)

    def test_no_transaction_is_open_while_gemini_answers(self):
        get_summary(self.python)
        self.assertEqual(self.fake.in_transaction, [False])

    def test_summarise_tag_does_the_same_work(self):
        with self.clock():
            self.assertEqual(summarise_tag('python'), Summary(ANSWER, NOW))
        self.assertEqual(len(self.fake.calls), 1)


class StagedSessionTests(FakeGeminiCase):
    """A session with staged rows is refused the same way whether or not a
    summary is stored, and is left as the caller had it."""

    def setUp(self):
        super().setUp()
        self.seed(tag=self.other)
        self.carol = self.add_user('carol')
        db.session.commit()
        self.add_summary('Stored earlier.', timedelta(minutes=10))
        self.stagings = {
            'new': lambda: db.session.add(Tag(name='staged')),
            'changed': lambda: setattr(self.alice, 'email', 'new@example.com'),
            'deleted': lambda: db.session.delete(self.carol),
        }

    def test_staged_rows_are_refused_on_a_hit_and_on_a_miss(self):
        for kind, stage in self.stagings.items():
            for stored, tag in ((True, self.python), (False, self.other)):
                for call in (summarise_tag, get_summary):
                    with self.subTest(kind=kind, stored=stored,
                                      call=call.__name__):
                        stage()
                        with self.clock():
                            with self.assertRaises(RuntimeError):
                                call(tag)
                        self.assertTrue(db.session.new or db.session.dirty
                                        or db.session.deleted)
                        db.session.rollback()
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(usage.used('tag_summary', 0, 'hour'), 0)
        self.assertEqual(len(stored_summaries()), 1)

    def test_a_tag_name_is_refused_too_before_any_query_flushes_the_rows(self):
        db.session.add(Tag(name='staged'))
        with self.clock():
            with self.assertRaises(RuntimeError):
                summarise_tag('python')
        self.assertEqual([tag.name for tag in db.session.new], ['staged'])

    def test_a_session_with_nothing_staged_is_served_on_a_hit_and_a_miss(self):
        with self.clock():
            self.assertEqual(summarise_tag(self.python).text,
                             'Stored earlier.')
            self.assertEqual(summarise_tag(self.other).text, ANSWER)
        self.assertEqual(len(self.fake.calls), 1)


class CacheTests(FakeGeminiCase):
    def test_a_second_call_within_the_hour_makes_no_call_and_keeps_the_time(
            self):
        with self.clock(NOW) as clock:
            first = get_summary(self.python)
            clock.return_value = NOW + timedelta(minutes=59, seconds=59)
            second = get_summary(self.python)
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(second, first)
        self.assertEqual(second.generated_at, NOW)

    def test_summarise_tag_also_takes_a_fresh_summary_as_it_is(self):
        with self.clock():
            first = summarise_tag(self.python)
            second = summarise_tag(self.python)
        self.assertEqual(second, first)
        self.assertEqual(len(self.fake.calls), 1)

    def test_a_stored_summary_is_served_without_asking_gemini(self):
        self.add_summary('Stored earlier.', timedelta(minutes=10))
        with self.clock():
            result = get_summary(self.python)
        self.assertEqual(
            result, Summary('Stored earlier.', NOW - timedelta(minutes=10)))
        self.assertEqual(self.fake.calls, [])

    def test_after_an_hour_the_summary_is_made_again_over_the_same_row(self):
        with self.clock(NOW) as clock:
            get_summary(self.python)
            clock.return_value = NOW + timedelta(hours=1)
            self.fake.text = 'A newer summary.'
            result = get_summary(self.python)
        self.assertEqual(
            result, Summary('A newer summary.', NOW + timedelta(hours=1)))
        self.assertEqual(len(self.fake.calls), 2)
        [row] = stored_summaries()
        self.assertEqual((row.text, row.generated_at),
                         ('A newer summary.', NOW + timedelta(hours=1)))

    def test_each_tag_has_its_own_summary(self):
        self.seed(tag=self.other)
        get_summary(self.python)
        get_summary(self.other)
        self.assertEqual(len(self.fake.calls), 2)
        self.assertEqual(len(stored_summaries()), 2)


class PromptTests(FakeGeminiCase):
    def test_it_carries_the_bodies_and_nothing_of_who_wrote_them(self):
        self.add_post(self.alice, 'loving the new release @bob', minutes=1)
        self.add_post(self.bob, 'thanks @alice, @carol for the tips',
                      minutes=2)
        prompt = self.prompt()
        self.assertEqual(
            posts_of(prompt),
            ['loving the new release', 'thanks for the tips', *SEED])
        for username in ('alice', 'bob', 'carol'):
            self.assertNotIn(username, prompt)
        self.assertNotIn('@bob', prompt)

    def test_a_handle_goes_to_the_next_space_and_a_body_is_one_line(self):
        self.add_post(self.bob, 'cheers @alice.smith, see\nyou   soon',
                      minutes=1)
        self.assertEqual(posts_of(self.prompt()),
                         ['cheers see you soon', *SEED])

    def test_a_post_that_is_only_a_handle_is_left_out(self):
        self.add_post(self.bob, '@alice', minutes=1)
        self.assertEqual(posts_of(self.prompt()), SEED)

    def test_with_nothing_left_after_the_handles_it_asks_nothing(self):
        db.session.execute(sa.update(Post).values(body='@bob'))
        db.session.commit()
        self.assertIsNone(get_summary(self.python))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(stored_summaries(), [])

    def test_a_hidden_post_is_never_sent(self):
        self.add_post(self.bob, 'a hidden remark', minutes=1, hidden=True)
        self.add_post(self.bob, 'a removed remark', minutes=2, hidden=True,
                      moderation_status='removed')
        prompt = self.prompt()
        self.assertNotIn('hidden remark', prompt)
        self.assertNotIn('removed remark', prompt)
        self.assertEqual(posts_of(prompt), SEED)

    def test_a_post_of_another_tag_is_never_sent(self):
        self.add_post(self.bob, 'a recipe for soup', minutes=1,
                      tag=self.other)
        self.add_post(self.bob, 'no tag at all', minutes=2, tag=None)
        self.assertEqual(posts_of(self.prompt()), SEED)

    def test_only_the_latest_thirty_posts_are_sent_newest_first(self):
        for number in range(1, 33):
            self.add_post(self.bob, 'post number %d' % number, minutes=number)
        posts = posts_of(self.prompt())
        self.assertEqual(len(posts), 30)
        self.assertEqual(posts[0], 'post number 1')
        self.assertEqual(posts[-1], 'post number 30')
        self.assertNotIn('post number 31', posts)
        self.assertNotIn('post number 32', posts)
        self.assertNotIn(SEED[0], posts)

    def test_a_hidden_post_does_not_use_up_one_of_the_thirty(self):
        self.add_post(self.bob, 'a hidden remark', minutes=0, hidden=True)
        for number in range(1, 31):
            self.add_post(self.bob, 'post number %d' % number, minutes=number)
        posts = posts_of(self.prompt())
        self.assertEqual(len(posts), 30)
        self.assertEqual(posts[-1], 'post number 30')

    def test_posts_with_nothing_left_do_not_use_up_the_thirty(self):
        for number in range(30):
            body = ('@alice' if number % 2
                    else 'https://example.com/%d' % number)
            self.add_post(self.bob, body, minutes=number)
        self.assertEqual(posts_of(self.prompt()), SEED)

    def test_blank_posts_among_the_latest_are_skipped_and_thirty_are_the_most(
            self):
        for number in range(1, 71):
            body = ('https://example.com/%d' % number if number % 2 == 0
                    else 'post number %d' % number)
            self.add_post(self.bob, body, minutes=number)
        self.assertEqual(
            posts_of(self.prompt()),
            ['post number %d' % number for number in range(1, 60, 2)])

    def test_it_looks_at_ninety_posts_and_no_further(self):
        for number in range(90):
            self.add_post(self.bob, '@alice', minutes=number)
        self.assertIsNone(get_summary(self.python))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(usage.used('tag_summary', 0, 'hour'), 0)

    def test_the_author_of_a_post_with_nothing_left_is_still_a_name_to_avoid(
            self):
        carol = self.add_user('carol')
        self.add_post(carol, 'https://example.com/carol', minutes=1)
        self.fake.text = 'Carol shared a link.'
        self.assertIsNone(get_summary(self.python))
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(stored_summaries(), [])

    def test_it_asks_for_sixty_words_without_naming_anyone(self):
        prompt = self.prompt()
        self.assertIn('60 words', prompt)
        self.assertIn('no usernames', prompt)




class PrivacyTests(FakeGeminiCase):
    def test_a_full_width_at_sign_does_not_hide_a_handle(self):
        self.add_post(self.bob, 'thanks ＠carol for the tips', minutes=1)
        self.add_post(self.bob, 'cheers ﹫carol again', minutes=2)
        prompt = self.prompt()
        self.assertEqual(
            posts_of(prompt),
            ['thanks for the tips', 'cheers again', *SEED])
        self.assertNotIn('carol', prompt)

    def test_a_link_with_a_username_in_it_is_not_sent(self):
        self.add_post(self.bob, 'see https://example.com/@carol now',
                      minutes=1)
        self.add_post(self.bob, 'and www.example.org/u/carol today',
                      minutes=2)
        self.add_post(self.bob, 'or http://carol:pw@example.net/ later',
                      minutes=3)
        prompt = self.prompt()
        self.assertEqual(
            posts_of(prompt),
            ['see now', 'and today', 'or later', *SEED])
        self.assertNotIn('carol', prompt)
        self.assertNotIn('example', prompt)

    def test_an_email_address_is_not_sent(self):
        self.add_post(self.bob, 'write to carol@example.com or @dave@x.org',
                      minutes=1)
        prompt = self.prompt()
        self.assertEqual(posts_of(prompt), ['write to or', *SEED])
        for text in ('carol', 'dave', 'example'):
            self.assertNotIn(text, prompt)

    def test_a_post_behind_a_content_warning_is_not_sent(self):
        self.add_post(self.bob, 'spoilers ahead', minutes=1,
                      content_warning='film spoilers')
        self.add_post(self.bob, 'an empty warning', minutes=2,
                      content_warning='')
        self.add_post(self.bob, 'a blank warning', minutes=3,
                      content_warning='   ')
        prompt = self.prompt()
        self.assertNotIn('spoilers', prompt)
        self.assertEqual(
            posts_of(prompt),
            ['an empty warning', 'a blank warning', *SEED])

    def test_a_content_warning_post_does_not_use_up_one_of_the_thirty(self):
        self.add_post(self.bob, 'spoilers ahead', minutes=0,
                      content_warning='film spoilers')
        for number in range(1, 31):
            self.add_post(self.bob, 'post number %d' % number, minutes=number)
        posts = posts_of(self.prompt())
        self.assertEqual(len(posts), 30)
        self.assertEqual(posts[-1], 'post number 30')

    def test_the_companion_post_of_an_unpublished_article_is_not_sent(self):
        post = self.add_post(self.bob, 'a draft announcement', minutes=1)
        article = Article(author_id=self.bob.id, title='Draft', slug='draft',
                          status='draft', companion_post_id=post.id)
        db.session.add(article)
        db.session.commit()
        self.assertEqual(posts_of(self.prompt()), SEED)

    def test_the_companion_post_of_a_published_article_is_sent(self):
        post = self.add_post(self.bob, 'a published announcement', minutes=1)
        article = Article(author_id=self.bob.id, title='News', slug='news',
                          status='published', companion_post_id=post.id)
        db.session.add(article)
        db.session.commit()
        self.assertEqual(posts_of(self.prompt()),
                         ['a published announcement', *SEED])


class CleaningTests(unittest.TestCase):
    def test_clean_body_takes_out_handles_links_and_addresses(self):
        cases = {
            'thanks ＠carol': 'thanks',
            'x https://a.example/c @bob y': 'x y',
            'see HTTP://EXAMPLE.COM/carol now': 'see now',
            'mail carol@example.com or @dave@example.org': 'mail or',
            'cheers @alice.smith, see\nyou   soon': 'cheers see you soon',
            '@bob': '',
        }
        for body, expected in cases.items():
            with self.subTest(body=body):
                self.assertEqual(summary.clean_body(body), expected)

    def test_clean_answer_drops_nul_and_lone_surrogates(self):
        self.assertEqual(summary.clean_answer('a\x00b \ud800c  d\n'),
                         'ab c d')
        self.assertEqual(summary.clean_answer('\x00 \udfff'), '')

    def test_cap_chars_cuts_at_a_word_boundary(self):
        self.assertEqual(summary.cap_chars('short text'), 'short text')
        self.assertEqual(summary.cap_chars('x' * 500), 'x' * 500)
        self.assertEqual(summary.cap_chars('x' * 500 + ' tail'), 'x' * 500)
        self.assertEqual(summary.cap_chars('x' * 498 + ' tail'), 'x' * 498)
        self.assertEqual(summary.cap_chars('x' * 600), 'x' * 500)

    def test_a_handle_in_an_answer_always_counts(self):
        self.assertTrue(summary.names_a_user(
            'Thanks @python for the tips', {'python'}, 'python'))
        self.assertTrue(summary.names_a_user(
            'Thanks @someone', set(), 'python'))
        self.assertTrue(summary.names_a_user(
            'Thanks ＠someone', set(), 'python'))

    def test_short_and_common_usernames_are_not_looked_for(self):
        names = {'a', 'i', 'the', 'to', 'it', 'you', 'they', 'me'}
        self.assertFalse(summary.names_a_user(
            'The tip is to share a tip with you and me, they say.',
            names, 'python'))
        self.assertFalse(summary.names_a_user('anything at all', names,
                                              'python'))

    def test_a_username_of_three_characters_or_more_is_a_word_to_find(self):
        for text in ('Carol shared it.', 'It was CAROL.', 'by (carol)'):
            with self.subTest(text=text):
                self.assertTrue(summary.names_a_user(
                    text, {'the', 'carol'}, 'python'))
        self.assertFalse(summary.names_a_user(
            'carols and scarol', {'carol'}, 'python'))

    def test_the_tag_name_is_not_a_username_but_a_longer_word_is(self):
        self.assertFalse(summary.names_a_user(
            'Python and #python fans share tips.', {'python'}, 'python'))
        self.assertTrue(summary.names_a_user(
            'Pythons are shared.', {'pythons'}, 'python'))


class RejectionRuleTests(BareFakeCase):
    def setUp(self):
        super().setUp()
        for minutes, username in enumerate(('a', 'the', 'it', 'python')):
            self.add_post(self.add_user(username),
                          'post %d about code' % minutes, minutes=minutes)

    def test_short_and_common_usernames_do_not_fail_the_answer(self):
        self.fake.text = 'The tip is to share a tip in it, and I like it.'
        self.assertEqual(get_summary(self.python).text, self.fake.text)

    def test_the_tag_name_does_not_fail_the_answer(self):
        self.fake.text = 'Python and #python fans share tips.'
        self.assertEqual(get_summary(self.python).text, self.fake.text)

    def test_the_handle_of_a_user_named_like_the_tag_still_fails(self):
        self.fake.text = 'People thank @python for the tips.'
        self.assertIsNone(get_summary(self.python))
        self.assertEqual(stored_summaries(), [])

    def test_a_full_width_handle_fails(self):
        self.fake.text = 'People thank ＠someone for the tips.'
        self.assertIsNone(get_summary(self.python))
        self.assertEqual(stored_summaries(), [])

    def test_a_longer_username_still_fails(self):
        self.add_post(self.add_user('carol'), 'a post by carol', minutes=9)
        self.fake.text = 'Carol shared a tip.'
        self.assertIsNone(get_summary(self.python))
        self.assertEqual(stored_summaries(), [])


class RejectedAnswerTests(FakeGeminiCase):
    def test_an_answer_with_a_handle_is_unavailable_and_not_cached(self):
        self.fake.text = 'People are thanking @someone for the tips.'
        self.assertIsNone(get_summary(self.python))
        self.assertEqual(stored_summaries(), [])
        self.rest_is_over()
        self.fake.text = ANSWER
        self.assertEqual(get_summary(self.python).text, ANSWER)
        self.assertEqual(len(self.fake.calls), 2)

    def test_an_answer_naming_an_author_is_unavailable_in_any_case(self):
        texts = ('Alice shared a tip.', 'A tip from BOB.',
                 'Thanks, bob: it helped.', 'The tip by (alice) helped.')
        for text in texts:
            with self.subTest(text=text):
                self.rest_is_over()
                self.fake.text = text
                self.assertIsNone(get_summary(self.python))
                self.assertEqual(stored_summaries(), [])
        self.assertEqual(len(self.fake.calls), len(texts))

    def test_a_username_inside_another_word_is_not_a_name(self):
        self.fake.text = 'People discuss malice, bobcats and the alicen.'
        self.assertEqual(get_summary(self.python).text, self.fake.text)

    def test_the_rejection_is_logged_without_the_answer(self):
        self.fake.text = 'Alice shared a secret tip.'
        with self.assertLogs(self.app.logger, 'WARNING') as logs:
            get_summary(self.python)
        self.assertNotIn('secret', ' '.join(logs.output))
        self.assertNotIn('Alice', ' '.join(logs.output))

    def test_an_empty_answer_is_unavailable(self):
        self.fake.text = '   '
        self.assertIsNone(get_summary(self.python))
        self.assertEqual(stored_summaries(), [])


class OutputHygieneTests(FakeGeminiCase):
    def test_a_nul_character_is_removed(self):
        self.fake.text = 'People share\x00 tips\x00.'
        self.assertEqual(get_summary(self.python).text,
                         'People share tips.')
        self.assertEqual(stored_summaries()[0].text, 'People share tips.')

    def test_a_lone_surrogate_is_removed(self):
        self.fake.text = 'People share \ud800tips.'
        self.assertEqual(get_summary(self.python).text,
                         'People share tips.')
        self.assertEqual(stored_summaries()[0].text, 'People share tips.')

    def test_an_answer_of_nothing_but_those_is_unavailable(self):
        self.fake.text = '\x00 \ud800'
        self.assertIsNone(get_summary(self.python))
        self.assertEqual(stored_summaries(), [])

    def test_a_long_answer_is_cut_at_a_word_under_500_characters(self):
        self.fake.text = ' '.join(['abcdefghijkl'] * 50)
        result = get_summary(self.python)
        self.assertEqual(result.text.split(' '), ['abcdefghijkl'] * 38)
        self.assertEqual(len(result.text), 493)
        self.assertEqual(stored_summaries()[0].text, result.text)

    def test_a_row_the_database_refuses_is_returned_and_not_stored(self):
        errors = (sa.exc.IntegrityError('insert', {}, Exception('dup')),
                  sa.exc.DataError('insert', {}, Exception('long')))
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.rest_is_over()
                calls = len(self.fake.calls)
                with mock.patch.object(
                        summary, 'write_summary', side_effect=error):
                    with self.clock():
                        result = get_summary(self.python)
                self.assertEqual(result, Summary(ANSWER, NOW))
                self.assertEqual(stored_summaries(), [])
                self.assertEqual(len(self.fake.calls), calls + 1)
                self.assertIsNone(get_summary(self.python))
                self.assertEqual(len(self.fake.calls), calls + 1)

    def test_a_row_another_process_inserted_first_is_updated_instead(self):
        real = summary.write_summary
        seen = []

        def racing(tag_id, values):
            seen.append(tag_id)
            if len(seen) > 1:
                return real(tag_id, values)
            db.session.execute(sa.insert(TagSummary).values(
                tag_id=tag_id, text='Racer.', generated_at=NOW))
            return 0

        with mock.patch.object(summary, 'write_summary', racing):
            with self.clock():
                result = get_summary(self.python)
        self.assertEqual(result, Summary(ANSWER, NOW))
        self.assertEqual(len(seen), 2)
        [row] = stored_summaries()
        self.assertEqual((row.text, row.generated_at), (ANSWER, NOW))


class CooldownTests(FakeGeminiCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]
        patcher = mock.patch.object(
            summary.cooldown, 'clock', lambda: self.now[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            usage, 'current_bucket', return_value=BUCKET)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_rests_for_a_minute(self):
        """The failed call took one use of the budget; the tag at rest takes
        none, because the rest is checked before a use is reserved."""
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(usage.used('tag_summary', 0, 'hour'), 1)
        self.fake.error = None
        self.fake.text = ANSWER
        self.now[0] += 59
        self.assertIsNone(get_summary(self.python))
        self.assertIsNone(summarise_tag(self.python))
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(usage.used('tag_summary', 0, 'hour'), 1)
        self.now[0] += 1
        self.assertEqual(get_summary(self.python).text, ANSWER)
        self.assertEqual(len(self.fake.calls), 2)
        self.assertEqual(usage.used('tag_summary', 0, 'hour'), 2)

    def test_a_failed_call_rests_the_tag_for_a_minute(self):
        self.fake.error = gemini.GeminiError('timeout')
        self.assertIsNone(get_summary(self.python))
        self.assert_rests_for_a_minute()

    def test_a_missing_key_error_from_the_call_rests_the_tag_too(self):
        self.fake.error = gemini.GeminiUnavailable()
        self.assertIsNone(get_summary(self.python))
        self.assert_rests_for_a_minute()

    def test_a_thrown_away_answer_rests_the_tag_for_a_minute(self):
        self.fake.text = 'Alice shared a tip.'
        self.assertIsNone(get_summary(self.python))
        self.assert_rests_for_a_minute()

    def test_an_empty_answer_rests_the_tag_for_a_minute(self):
        self.fake.text = '  '
        self.assertIsNone(get_summary(self.python))
        self.assert_rests_for_a_minute()

    def test_a_stored_fresh_summary_is_served_while_the_tag_rests(self):
        self.fake.error = gemini.GeminiError('timeout')
        self.assertIsNone(get_summary(self.python))
        self.add_summary('Stored meanwhile.', timedelta(minutes=5))
        with self.clock():
            self.assertEqual(get_summary(self.python).text,
                             'Stored meanwhile.')
        self.assertEqual(len(self.fake.calls), 1)

    def test_the_rest_is_for_that_tag_only(self):
        self.seed(tag=self.other)
        self.fake.error = gemini.GeminiError('timeout')
        self.assertIsNone(get_summary(self.python))
        self.fake.error = None
        self.assertEqual(get_summary(self.other).text, ANSWER)
        self.assertEqual(len(self.fake.calls), 2)


class UnavailableTests(FakeGeminiCase):
    def test_a_failed_call_gives_none_and_caches_nothing(self):
        errors = (gemini.GeminiError('timeout'),
                  gemini.GeminiError('http_error', 503),
                  gemini.GeminiError('bad_body', 200),
                  gemini.GeminiUnavailable())
        for error in errors:
            with self.subTest(error=repr(error)):
                self.rest_is_over()
                self.fake.error = error
                self.assertIsNone(get_summary(self.python))
                self.assertEqual(stored_summaries(), [])
        self.assertEqual(len(self.fake.calls), len(errors))

    def test_a_failure_is_tried_again_after_the_rest(self):
        self.fake.error = gemini.GeminiError('timeout')
        self.assertIsNone(get_summary(self.python))
        self.rest_is_over()
        self.fake.error = None
        self.assertEqual(get_summary(self.python).text, ANSWER)
        self.assertEqual(len(stored_summaries()), 1)

    def test_a_failure_leaves_an_old_summary_as_it_was_and_does_not_serve_it(
            self):
        self.add_summary('Stored earlier.', timedelta(hours=3))
        self.fake.error = gemini.GeminiError('http_error', 500)
        with self.clock():
            self.assertIsNone(get_summary(self.python))
        [row] = stored_summaries()
        self.assertEqual((row.text, row.generated_at),
                         ('Stored earlier.', NOW - timedelta(hours=3)))

    def test_an_error_of_another_kind_goes_on_and_frees_the_guard(self):
        self.fake.error = RuntimeError('broken')
        with self.assertRaises(RuntimeError):
            get_summary(self.python)
        self.assertEqual(summary._generating, set())
        self.fake.error = None
        self.assertEqual(get_summary(self.python).text, ANSWER)


class CostGuardTests(BareFakeCase):
    def assert_no_call(self):
        self.assertIsNone(get_summary(self.python))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(stored_summaries(), [])
        self.assertEqual(usage.used('tag_summary', 0, 'hour'), 0)

    def test_two_posts_are_not_enough(self):
        self.add_post(self.alice, 'first post about snakes')
        self.add_post(self.bob, 'second post about code', minutes=1)
        self.assert_no_call()

    def test_three_posts_by_one_author_are_not_enough(self):
        for minutes in range(3):
            self.add_post(self.alice, 'post %d about code' % minutes,
                          minutes=minutes)
        self.assert_no_call()

    def test_a_post_with_nothing_left_after_cleaning_does_not_count(self):
        self.add_post(self.alice, 'first post about snakes')
        self.add_post(self.bob, 'second post about code', minutes=1)
        self.add_post(self.bob, '@alice', minutes=2)
        self.assert_no_call()

    def test_a_post_behind_a_content_warning_does_not_count(self):
        self.add_post(self.alice, 'first post about snakes')
        self.add_post(self.bob, 'second post about code', minutes=1)
        self.add_post(self.bob, 'spoilers ahead', minutes=2,
                      content_warning='film spoilers')
        self.assert_no_call()

    def test_a_tag_that_was_not_asked_does_not_rest(self):
        self.add_post(self.alice, 'first post about snakes')
        self.add_post(self.bob, 'second post about code', minutes=1)
        self.assert_no_call()
        self.add_post(self.alice, 'third post about tea', minutes=2)
        self.assertEqual(get_summary(self.python).text, ANSWER)
        self.assertEqual(len(self.fake.calls), 1)

    def test_three_posts_by_two_authors_are_enough(self):
        self.seed()
        self.assertEqual(get_summary(self.python).text, ANSWER)
        self.assertEqual(len(self.fake.calls), 1)

    def test_it_reserves_one_use_of_the_hourly_budget_of_200(self):
        self.seed()
        with mock.patch.object(usage, 'reserve', return_value=True) as reserve:
            get_summary(self.python)
        reserve.assert_called_once_with('tag_summary', 0, 200, 'hour')

    def test_without_a_slot_it_makes_no_call(self):
        self.seed()
        with mock.patch.object(usage, 'reserve', return_value=False):
            self.assertIsNone(get_summary(self.python))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(stored_summaries(), [])

    def test_a_generation_takes_one_use_and_a_cached_read_takes_none(self):
        self.seed()
        with mock.patch.object(usage, 'current_bucket', return_value=BUCKET):
            get_summary(self.python)
            get_summary(self.python)
            self.assertEqual(usage.used('tag_summary', 0, 'hour'), 1)

    def spend_the_budget(self):
        db.session.add(UsageCounter(
            scope='tag_summary', subject_id=0, bucket=BUCKET, count=200))
        db.session.commit()

    def test_the_budget_of_the_hour_spent_makes_no_call(self):
        self.seed()
        self.spend_the_budget()
        with mock.patch.object(usage, 'current_bucket', return_value=BUCKET):
            self.assertIsNone(get_summary(self.python))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(stored_summaries(), [])

    def test_a_spent_budget_is_not_looked_into_again_until_the_next_hour(self):
        self.seed()
        self.seed(tag=self.other)
        self.spend_the_budget()
        with mock.patch.object(
                usage, 'current_bucket', return_value=BUCKET) as bucket:
            with mock.patch.object(summary, 'latest_posts',
                                   wraps=summary.latest_posts) as posts:
                with mock.patch.object(usage, 'reserve',
                                       wraps=usage.reserve) as reserve:
                    for tag in (self.python, self.python, self.other):
                        self.assertIsNone(get_summary(tag))
            self.assertEqual(posts.call_count, 1)
            self.assertEqual(reserve.call_count, 1)
            self.assertEqual(self.fake.calls, [])
            self.assertEqual(usage.used('tag_summary', 0, 'hour'), 200)
            bucket.return_value = NEXT_BUCKET
            self.assertEqual(get_summary(self.python).text, ANSWER)
            self.assertEqual(usage.used('tag_summary', 0, 'hour'), 1)
        self.assertEqual(len(self.fake.calls), 1)

    def test_a_stored_summary_is_still_served_when_the_budget_is_spent(self):
        self.seed()
        self.spend_the_budget()
        with mock.patch.object(usage, 'current_bucket', return_value=BUCKET):
            self.assertIsNone(get_summary(self.python))
            self.add_summary('Stored meanwhile.', timedelta(minutes=5))
            with self.clock():
                self.assertEqual(get_summary(self.python).text,
                                 'Stored meanwhile.')
        self.assertEqual(self.fake.calls, [])


class ThroughTheClientTests(SummaryCase):
    def setUp(self):
        super().setUp()
        self.seed()

    def test_it_sends_plain_text_mode_with_a_60_second_timeout(self):
        with mock.patch(POST_TARGET, return_value=upstream()) as post:
            result = get_summary(self.python)
        self.assertEqual(result.text, ANSWER)
        self.assertEqual(post.call_args.kwargs['timeout'], 60)
        body = post.call_args.kwargs['json']
        self.assertNotIn('responseMimeType', body['generationConfig'])
        self.assertIn(SEED[0], body['contents'][0]['parts'][0]['text'])
        [row] = gemini_rows()
        self.assertEqual((row.feature, row.prompt_version, row.outcome),
                         ('tag_summary', 'p1', 'ok'))

    def test_no_key_gives_none_sends_nothing_and_caches_nothing(self):
        for key in (None, '', '  '):
            with self.subTest(key=key):
                self.app.config['GEMINI_API_KEY'] = key
                with mock.patch(POST_TARGET) as post:
                    self.assertIsNone(get_summary(self.python))
                post.assert_not_called()
                self.assertEqual(stored_summaries(), [])
                self.assertEqual(gemini_rows(), [])
                self.assertEqual(usage.used('tag_summary', 0, 'hour'), 0)

    def test_a_stored_summary_is_still_served_without_a_key(self):
        self.app.config['GEMINI_API_KEY'] = None
        self.add_summary('Stored earlier.', timedelta(minutes=5))
        with self.clock():
            result = get_summary(self.python)
        self.assertEqual(result.text, 'Stored earlier.')

    def test_a_timeout_gives_none_and_caches_nothing(self):
        with mock.patch(POST_TARGET, side_effect=requests.Timeout()) as post:
            self.assertIsNone(get_summary(self.python))
        self.assertEqual(post.call_count, 1)
        self.assertEqual(stored_summaries(), [])
        [row] = gemini_rows()
        self.assertEqual(row.outcome, 'timeout')

    def test_an_error_status_gives_none_and_caches_nothing(self):
        response = mock.Mock(status_code=500)
        with mock.patch(POST_TARGET, return_value=response):
            self.assertIsNone(get_summary(self.python))
        self.assertEqual(stored_summaries(), [])


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(summary._generating.clear)

    def test_one_thread_at_a_time_may_generate_a_tag(self):
        self.assertTrue(summary.begin(1))
        self.assertTrue(summary.begin(2))
        results = []
        waiter = Thread(target=lambda: results.append(summary.begin(1)))
        waiter.start()
        waiter.join(timeout=0.3)
        self.assertTrue(waiter.is_alive())
        summary.finish(1)
        waiter.join(timeout=10)
        self.assertEqual(results, [False])
        self.assertTrue(summary.begin(1))

    def test_the_waiters_of_a_failed_generation_do_not_start_their_own(self):
        self.assertTrue(summary.begin(1))
        results = []
        waiters = [Thread(target=lambda: results.append(summary.begin(1)))
                   for _ in range(3)]
        for waiter in waiters:
            waiter.start()
        waiters[0].join(timeout=0.3)
        summary.finish(1)
        for waiter in waiters:
            waiter.join(timeout=10)
        self.assertEqual(results, [False] * 3)
        self.assertEqual(summary._generating, set())

    def test_a_waiter_gives_up_at_the_deadline_and_leaves_the_guard(self):
        self.assertTrue(summary.begin(1))
        results = []
        with mock.patch.object(summary, 'WAIT_TIMEOUT', 0.2):
            waiter = Thread(target=lambda: results.append(summary.begin(1)))
            waiter.start()
            waiter.join(timeout=10)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(results, [False])
        self.assertEqual(summary._generating, {1})

    def test_the_wait_is_a_little_longer_than_the_call_it_waits_for(self):
        self.assertGreater(summary.WAIT_TIMEOUT, summary.TIMEOUT)


class WaiterDeadlineTests(FakeGeminiCase):
    def test_a_waiter_that_times_out_without_a_summary_gets_none(self):
        self.assertTrue(summary.begin(self.tag_id))
        with mock.patch.object(summary, 'WAIT_TIMEOUT', 0.1):
            self.assertIsNone(summarise_tag(self.python))
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(summary._generating, {self.tag_id})

    def test_a_waiter_that_times_out_takes_the_summary_stored_by_then(self):
        stored = Summary('Stored meanwhile.', NOW)
        self.assertTrue(summary.begin(self.tag_id))
        with mock.patch.object(summary, 'WAIT_TIMEOUT', 0.1):
            with mock.patch.object(summary, 'fresh_summary',
                                   side_effect=[None, stored]):
                self.assertEqual(summarise_tag(self.python), stored)
        self.assertEqual(self.fake.calls, [])


class Gate:
    """A fake gemini.call that holds its caller until released, then answers
    with `outcome`: a string, or an exception to raise."""

    def __init__(self, outcome):
        self.outcome = outcome
        self.entered = Event()
        self.release = Event()
        self.calls = []

    def __call__(self, prompt, **options):
        self.calls.append(prompt)
        self.entered.set()
        self.release.wait(timeout=10)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return gemini.GeminiResult(self.outcome, 200, 10, 5)


class ConcurrentSummaryTests(SummaryCase):
    """A real file database, so that threads hold connections of their
    own."""

    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        uri = 'sqlite:///' + os.path.join(folder.name, 'summary.db')
        cls.config = type('FileConfig', (TestConfig,),
                          {'SQLALCHEMY_DATABASE_URI': uri})

    def setUp(self):
        super().setUp()
        self.seed()

    def together(self, gate, call=get_summary, count=3):
        """Run `count` callers of `call('python')` at once, the first one
        inside `gate`, and return what they returned."""
        results = []
        errors = []

        def run():
            try:
                with self.app.app_context():
                    results.append(call('python'))
            except Exception as exc:
                errors.append(repr(exc))

        with mock.patch.object(gemini, 'call', gate):
            threads = [Thread(target=run) for _ in range(count)]
            threads[0].start()
            self.assertTrue(gate.entered.wait(timeout=10))
            for thread in threads[1:]:
                thread.start()
            threads[1].join(timeout=0.3)
            gate.release.set()
            for thread in threads:
                thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), count)
        return results

    def test_callers_at_the_same_time_share_one_call(self):
        gate = Gate(ANSWER)
        results = self.together(gate)
        self.assertEqual(len(gate.calls), 1)
        self.assertEqual(len(set(results)), 1)
        self.assertEqual(results[0].text, ANSWER)

    def test_the_waiters_of_a_failed_generation_get_none_without_a_retry(self):
        gate = Gate(gemini.GeminiError('http_error', 503))
        results = self.together(gate, call=summarise_tag)
        self.assertEqual(results, [None] * 3)
        self.assertEqual(len(gate.calls), 1)
        self.assertEqual(stored_summaries(), [])

    def test_no_caller_holds_a_transaction_when_it_starts_to_wait(self):
        real_begin = summary.begin
        states = []

        def begin(tag_id):
            states.append(db.session.in_transaction())
            return real_begin(tag_id)

        with mock.patch.object(summary, 'begin', begin):
            self.together(Gate(ANSWER))
        self.assertEqual(states, [False] * 3)


if __name__ == '__main__':
    unittest.main(verbosity=2)
