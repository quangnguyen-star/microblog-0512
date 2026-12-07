#!/usr/bin/env python
from datetime import date, datetime, timedelta, timezone
import json
import unittest
from unittest import mock
from flask_login import AnonymousUserMixin
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm.attributes import set_committed_value
from app import create_app, db, holidays
from app.articles import ArticleError, publish, seo, service
from app.articles.slugs import Redirect
from app.models import (
    Article, ArticleRevision, ArticleSlug, ArticleTag, AuditLog, CtaDomain,
    Notice, Post, PostTag, Tag, User)
from app.moderation import utcnow
from app.moderation.decisions import decide_reports
from app.moderation.reports import report_post
from app.moderation.rules import AUTO_HIDE_REPORTS
from app.search import OPEN_TIER
from config import Config

NOW = datetime(2026, 3, 10, 12, 0, 0)
COVER = 'https://media.giphy.com/media/abc123/giphy.gif'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    PUBLIC_BASE_URL = 'https://blog.example.com'


def future():
    return utcnow() + timedelta(days=2)


def lookup_only_before_the_commit(real):
    """A stand-in for service.companion_of that works the first time and then
    fails like a lost database connection: a publish makes one lookup, before
    its commit, so a second one is a lookup after the publish was saved."""
    lookups = []

    def lookup(article):
        if lookups:
            raise OperationalError(
                'SELECT post', {}, Exception('connection lost'))
        lookups.append(article.id)
        return real(article)

    lookup.lookups = lookups
    return lookup


class ArticleCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.author = self.add_user('writer')
        self.other = self.add_user('reader')
        self.moderator = self.add_user('moderator', is_moderator=True)
        db.session.add(CtaDomain(domain='example.com'))
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def add_user(self, username, **fields):
        user = User(username=username, email=f'{username}@example.com',
                    **fields)
        db.session.add(user)
        db.session.commit()
        return user

    def draft(self, title='My first article', body='Some **bold** words.',
              **kwargs):
        return service.create_article(
            self.author, title=title, body_md=body, **kwargs)

    def in_status(self, status):
        article = self.draft()
        if status == 'scheduled':
            service.schedule_article(self.author, article, future())
        elif status in ('published', 'unpublished'):
            service.publish_article(self.author, article)
        if status == 'unpublished':
            service.unpublish_article(self.author, article)
        self.assertEqual(article.status, status)
        return article

    def due(self, title='Due article', when=None, author=None, **fields):
        """A scheduled article whose time has come, made without the
        future-only rule of schedule_article."""
        author = author or self.author
        article = service.create_article(
            author, title=title, body_md='Body.', **fields)
        article.status = 'scheduled'
        article.scheduled_for = when or NOW - timedelta(hours=1)
        db.session.commit()
        return article

    def refused(self, status, call, *args, **kwargs):
        with self.assertRaises(ArticleError) as raised:
            call(*args, **kwargs)
        self.assertEqual(raised.exception.status, status)
        return raised.exception

    def companion(self, article):
        return db.session.get(Post, article.companion_post_id)

    def report(self, post, count=AUTO_HIDE_REPORTS):
        """`count` reports from new users, three of which hide the post."""
        for _ in range(count):
            reporter = self.add_user('reporter%d' % self.count(User))
            report_post(reporter, post, 'spam')

    def change_behind(self, article, **values):
        """Write `values` to the article row and commit, and leave the loaded
        object as it was: the article of a request that read it before
        another request or the job changed it."""
        before = {key: getattr(article, key) for key in values}
        db.session.execute(
            sa.update(Article).where(Article.id == article.id)
            .values(**values).execution_options(synchronize_session=False))
        db.session.commit()
        for key, value in before.items():
            set_committed_value(article, key, value)

    def count(self, model, *conditions):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model).where(*conditions))

    def audit(self, action):
        return db.session.scalars(
            sa.select(AuditLog).where(AuditLog.action == action)).all()


class CreateTests(ArticleCase):
    def test_a_new_article_is_a_draft_with_a_slug_from_its_title(self):
        article = self.draft(title='Hello, World!')
        self.assertEqual(article.status, 'draft')
        self.assertEqual(article.slug, 'hello-world')
        self.assertEqual(article.author_id, self.author.id)
        self.assertIsNone(article.companion_post_id)
        self.assertEqual(self.count(Post), 0)

    def test_the_title_is_trimmed_and_its_spaces_collapsed(self):
        article = self.draft(title='  Two   words\n ')
        self.assertEqual(article.title, 'Two words')

    def test_a_title_is_required_and_at_most_120_characters(self):
        for title in ('', '   ', None, 5):
            with self.subTest(title=title):
                self.refused(400, self.draft, title=title)
        self.refused(400, self.draft, title='x' * 121)
        self.assertEqual(len(self.draft(title='x' * 120).title), 120)

    def test_the_body_is_at_most_20000_characters(self):
        self.refused(400, self.draft, body='x' * 20001)
        self.assertEqual(len(self.draft(body='x' * 20000).body_md), 20000)
        self.refused(400, self.draft, body=['not text'])

    def test_a_draft_may_have_no_body_yet(self):
        self.assertEqual(self.draft(body='').body_md, '')

    def test_the_cover_must_be_a_giphy_gif_of_at_most_512_characters(self):
        self.assertEqual(self.draft(cover_gif_url=COVER).cover_gif_url, COVER)
        self.assertIsNone(self.draft(cover_gif_url='').cover_gif_url)
        for cover in ('https://example.com/a.gif', 'http://giphy.com/a.gif',
                      'https://evilgiphy.com/a.gif',
                      COVER + 'a' * 512, 7):
            with self.subTest(cover=cover):
                self.refused(400, self.draft, cover_gif_url=cover)

    def test_tags_are_lowercase_words_without_the_hash_and_without_repeats(
            self):
        article = self.draft(tags=['#Python', 'python', ' web ', ''])
        self.assertEqual(service.tag_names_of(article), ['python', 'web'])
        self.assertEqual(self.count(ArticleTag), 2)

    def test_tags_can_be_given_as_one_string(self):
        article = self.draft(tags='#one, two  three')
        self.assertEqual(service.tag_names_of(article),
                         ['one', 'three', 'two'])

    def test_a_bad_tag_or_too_many_tags_is_a_400(self):
        self.refused(400, self.draft, tags=['two words'])
        self.refused(400, self.draft, tags=['a' * 31])
        self.refused(400, self.draft, tags=[3])
        self.refused(400, self.draft, tags=[f't{n}' for n in range(11)])
        self.assertEqual(self.count(Article), 0)

    def test_a_tag_that_exists_is_reused(self):
        db.session.add(Tag(name='python'))
        db.session.commit()
        self.draft(tags=['python'])
        self.assertEqual(self.count(Tag), 1)

    def test_nothing_is_saved_when_a_field_is_refused(self):
        self.refused(400, self.draft, cover_gif_url='nope')
        self.assertEqual(self.count(Article), 0)


class CtaTests(ArticleCase):
    def cta(self, url, **fields):
        return {'label': 'Buy it', 'url': url, **fields}

    def test_a_link_on_a_listed_domain_or_its_subdomain_is_accepted(self):
        for url in ('https://example.com', 'https://example.com/buy?x=1',
                    'https://shop.example.com/x',
                    'https://A.B.Example.com/x'):
            with self.subTest(url=url):
                article = self.draft(cta=self.cta(url))
                self.assertEqual(article.cta_url, url)

    def test_a_link_off_the_list_is_refused(self):
        for url in ('https://evil.com', 'https://notexample.com',
                    'https://example.com.evil.com',
                    'https://example.com@evil.com',
                    'https://evil.com/example.com',
                    'https://evil.com#example.com',
                    'https://example.com:8443/x',
                    'https://example.com\\@evil.com',
                    'https://exa mple.com', 'https://example.com./x'):
            with self.subTest(url=url):
                self.refused(400, self.draft, cta=self.cta(url))
        self.assertEqual(self.count(Article), 0)

    def test_a_link_that_is_not_https_is_refused(self):
        for url in ('http://example.com', 'ftp://example.com',
                    'javascript:alert(1)', '//example.com', 'example.com',
                    '', None, 12):
            with self.subTest(url=url):
                self.refused(400, self.draft, cta=self.cta(url))

    def test_with_no_listed_domain_every_link_is_refused(self):
        db.session.execute(sa.delete(CtaDomain))
        db.session.commit()
        self.refused(400, self.draft, cta=self.cta('https://example.com'))

    def test_the_label_and_the_link_are_required_and_the_fields_are_capped(
            self):
        self.refused(400, self.draft, cta={'url': 'https://example.com'})
        self.refused(400, self.draft, cta={'label': 'Go'})
        self.refused(400, self.draft, cta='https://example.com')
        self.refused(400, self.draft, cta=self.cta(
            'https://example.com', heading='h' * 81))
        self.refused(400, self.draft, cta=self.cta(
            'https://example.com', text='t' * 301))
        self.refused(400, self.draft, cta=self.cta(
            'https://example.com', label='l' * 41))

    def test_the_call_to_action_is_stored_with_a_click_token(self):
        article = self.draft(cta=self.cta(
            'https://example.com/buy', heading='Ready?', text='Join us.'))
        self.assertEqual(article.cta_heading, 'Ready?')
        self.assertEqual(article.cta_text, 'Join us.')
        self.assertEqual(article.cta_label, 'Buy it')
        self.assertTrue(article.cta_token)
        self.assertLessEqual(len(article.cta_token), 64)

    def test_the_token_stays_while_the_call_to_action_is_edited(self):
        article = self.draft(cta=self.cta('https://example.com/a'))
        token = article.cta_token
        service.update_article(self.author, article,
                               cta=self.cta('https://example.com/b'))
        self.assertEqual(article.cta_url, 'https://example.com/b')
        self.assertEqual(article.cta_token, token)

    def test_removing_the_call_to_action_clears_it_and_its_token(self):
        article = self.draft(cta=self.cta('https://example.com/a'))
        service.update_article(self.author, article, cta=None)
        self.assertIsNone(article.cta_url)
        self.assertIsNone(article.cta_label)
        self.assertIsNone(article.cta_token)

    def test_the_dict_shows_the_call_to_action_but_not_its_token(self):
        article = self.draft(cta=self.cta('https://example.com/a'))
        shown = service.article_dict(article)
        self.assertEqual(shown['cta'], {
            'heading': None, 'text': None, 'label': 'Buy it',
            'url': 'https://example.com/a'})
        self.assertNotIn(article.cta_token, json.dumps(shown))

    def test_an_article_whose_domain_was_removed_cannot_go_out(self):
        article = self.draft(cta=self.cta('https://example.com/a'))
        db.session.execute(sa.delete(CtaDomain))
        db.session.commit()
        self.refused(400, service.publish_article, self.author, article)
        self.refused(400, service.schedule_article, self.author, article,
                     future())
        self.assertEqual(article.status, 'draft')


class SlugTests(ArticleCase):
    def test_a_second_article_with_the_same_title_gets_a_number(self):
        slugs = [self.draft(title='Same title').slug for _ in range(3)]
        self.assertEqual(slugs, ['same-title', 'same-title-2',
                                 'same-title-3'])

    def test_accents_fold_and_a_title_with_no_letters_gets_a_fallback(self):
        self.assertEqual(self.draft(title='Crème brûlée à Paris').slug,
                         'creme-brulee-a-paris')
        self.assertEqual(self.draft(title='!!!').slug, 'article')
        self.assertEqual(self.draft(title='Another one').slug,
                         'another-one')

    def test_a_long_title_gives_a_slug_that_fits_with_its_number(self):
        first = self.draft(title='a' * 120)
        second = self.draft(title='a' * 120)
        self.assertEqual(first.slug, 'a' * 100)
        self.assertEqual(second.slug, 'a' * 98 + '-2')

    def test_editing_the_title_leaves_the_slug_alone(self):
        article = self.draft(title='First title')
        service.update_article(self.author, article, title='Second title')
        self.assertEqual(article.title, 'Second title')
        self.assertEqual(article.slug, 'first-title')

    def test_the_author_can_change_the_slug_and_the_old_one_redirects(self):
        article = self.in_status('published')
        old = article.slug
        service.set_slug(self.author, article, 'My New Slug')
        self.assertEqual(article.slug, 'my-new-slug')
        self.assertEqual(
            service.get_public_article(old, None), Redirect('my-new-slug'))
        self.assertEqual(
            service.get_public_article('my-new-slug', None), article)

    def test_changing_the_slug_twice_redirects_both_old_ones(self):
        article = self.in_status('published')
        first = article.slug
        service.set_slug(self.author, article, 'second')
        service.set_slug(self.author, article, 'third')
        for old in (first, 'second'):
            self.assertEqual(service.get_public_article(old, None),
                             Redirect('third'))

    def test_a_slug_in_use_or_once_used_by_another_article_is_a_409(self):
        mine = self.draft(title='Mine')
        theirs = self.draft(title='Theirs')
        self.refused(409, service.set_slug, self.author, mine, 'theirs')
        service.set_slug(self.author, theirs, 'renamed')
        self.refused(409, service.set_slug, self.author, mine, 'theirs')
        self.assertEqual(mine.slug, 'mine')
        self.assertEqual(self.draft(title='Theirs').slug, 'theirs-2')

    def test_an_author_can_take_back_one_of_their_old_slugs(self):
        article = self.draft(title='Original')
        service.set_slug(self.author, article, 'changed')
        service.set_slug(self.author, article, 'original')
        self.assertEqual(article.slug, 'original')
        self.assertEqual(
            service.get_public_article('changed', self.author),
            Redirect('original'))
        self.assertEqual(self.count(ArticleSlug), 1)

    def test_setting_the_slug_it_has_changes_nothing(self):
        article = self.draft(title='Same')
        service.set_slug(self.author, article, 'same')
        self.assertEqual(self.count(ArticleSlug), 0)

    def test_a_slug_with_no_letters_or_too_long_is_a_400(self):
        article = self.draft()
        for slug in ('', '  ', '!!!', None, 5, 'a' * 101):
            with self.subTest(slug=slug):
                self.refused(400, service.set_slug, self.author, article,
                             slug)
        self.assertEqual(self.count(ArticleSlug), 0)

    def test_only_the_author_can_change_the_slug(self):
        article = self.draft()
        self.refused(404, service.set_slug, self.other, article, 'mine-now')
        self.assertEqual(article.slug, 'my-first-article')

    def test_losing_the_race_for_a_slug_is_a_409_and_changes_nothing(self):
        mine = self.draft(title='Mine')
        self.draft(title='Theirs')
        with mock.patch('app.articles.slugs.article_id_of',
                        return_value=None):
            self.refused(409, service.set_slug, self.author, mine, 'theirs')
        self.assertEqual(mine.slug, 'mine')
        self.assertEqual(self.count(ArticleSlug), 0)
        service.set_slug(self.author, mine, 'free')
        self.assertEqual(mine.slug, 'free')
        self.assertEqual(self.count(ArticleSlug), 1)


class MoveTests(ArticleCase):
    def move(self, target, article):
        actions = {
            'scheduled': lambda: service.schedule_article(
                self.author, article, future()),
            'published': lambda: service.publish_article(
                self.author, article),
            'unpublished': lambda: service.unpublish_article(
                self.author, article),
            'draft': lambda: service.unschedule_article(
                self.author, article),
        }
        return actions[target]()

    def test_every_move_in_the_table_works_and_every_other_is_a_409(self):
        for start in service.STATUSES:
            for target in service.STATUSES:
                with self.subTest(start=start, target=target):
                    article = self.in_status(start)
                    if target in service.MOVES[start]:
                        self.move(target, article)
                        self.assertEqual(article.status, target)
                    else:
                        self.refused(409, self.move, target, article)
                        self.assertEqual(article.status, start)

    def test_the_table_is_the_one_the_design_fixes(self):
        self.assertEqual(service.MOVES, {
            'draft': ('scheduled', 'published'),
            'scheduled': ('draft', 'published'),
            'published': ('unpublished',),
            'unpublished': ('published',),
        })

    def test_scheduling_sets_the_time_and_publishing_clears_it(self):
        article = self.draft()
        when = future().replace(microsecond=0)
        service.schedule_article(self.author, article, when)
        self.assertEqual(article.scheduled_for, when)
        service.publish_article(self.author, article)
        self.assertIsNone(article.scheduled_for)

    def test_taking_a_schedule_back_clears_the_time(self):
        article = self.in_status('scheduled')
        service.unschedule_article(self.author, article)
        self.assertEqual(article.status, 'draft')
        self.assertIsNone(article.scheduled_for)

    def test_an_aware_time_is_converted_to_utc_and_a_naive_one_is_utc(self):
        zone = timezone(timedelta(hours=5))
        when = (utcnow() + timedelta(days=3)).replace(microsecond=0)
        article = self.draft()
        service.schedule_article(
            self.author, article,
            when.replace(tzinfo=timezone.utc).astimezone(zone))
        self.assertEqual(article.scheduled_for, when)

    def test_the_time_must_be_a_datetime_in_the_future(self):
        article = self.draft()
        for when in (utcnow() - timedelta(minutes=1), utcnow(), None,
                     '2030-01-01', date(2030, 1, 1)):
            with self.subTest(when=when):
                self.refused(400, service.schedule_article, self.author,
                             article, when)
        self.assertEqual(article.status, 'draft')

    def test_an_article_with_no_body_cannot_go_out(self):
        article = self.draft(body='  ')
        self.refused(400, service.publish_article, self.author, article)
        self.refused(400, service.schedule_article, self.author, article,
                     future())
        self.assertEqual(article.status, 'draft')

    def test_a_409_is_given_before_a_400(self):
        article = self.in_status('published')
        self.refused(409, service.schedule_article, self.author, article,
                     'not a time')

    def test_an_author_who_cannot_post_cannot_publish_but_can_take_down(
            self):
        published = self.in_status('published')
        article = self.draft(title='Another')
        self.author.posting_blocked_until = utcnow() + timedelta(days=1)
        db.session.commit()
        error = self.refused(403, service.publish_article, self.author,
                             article)
        with self.app.test_request_context():
            self.assertIn('UTC', str(error.message))
        service.unpublish_article(self.author, published)
        self.assertEqual(published.status, 'unpublished')
        self.assertEqual(article.status, 'draft')

    def test_only_the_author_can_move_an_article(self):
        article = self.draft()
        for call in (service.publish_article, service.unpublish_article,
                     service.unschedule_article, service.delete_article):
            with self.subTest(call=call.__name__):
                self.refused(404, call, self.other, article)
        self.refused(404, service.schedule_article, self.other, article,
                     future())
        self.assertEqual(article.status, 'draft')

    def test_a_move_that_lost_the_race_is_a_409_and_changes_nothing(self):
        article = self.draft()
        self.assertEqual(article.status, 'draft')
        db.session.execute(
            sa.update(Article).where(Article.id == article.id)
            .values(status='unpublished')
            .execution_options(synchronize_session=False))
        self.refused(409, service.publish_article, self.author, article)
        self.assertEqual(self.count(Post), 0)
        self.assertEqual(self.count(ArticleRevision), 0)


class DeleteTests(ArticleCase):
    def test_a_draft_is_deleted_with_what_hangs_on_it(self):
        article = self.draft(tags=['one'])
        service.set_slug(self.author, article, 'renamed')
        service.delete_article(self.author, article)
        self.assertEqual(self.count(Article), 0)
        self.assertEqual(self.count(ArticleSlug), 0)
        self.assertEqual(self.count(ArticleTag), 0)

    def test_a_scheduled_or_published_article_is_a_409(self):
        for status in ('scheduled', 'published'):
            with self.subTest(status=status):
                article = self.in_status(status)
                self.refused(409, service.delete_article, self.author,
                             article)
                self.assertIsNotNone(db.session.get(Article, article.id))

    def test_an_unpublished_article_is_deleted_and_its_post_stays_hidden(
            self):
        article = self.in_status('unpublished')
        post_id = article.companion_post_id
        service.delete_article(self.author, article)
        self.assertEqual(self.count(Article), 0)
        self.assertEqual(self.count(ArticleRevision), 0)
        post = db.session.get(Post, post_id)
        self.assertTrue(post.hidden)
        self.assertIsNone(post.article_id)

    def test_deleting_hides_a_post_that_was_showing_again(self):
        article = self.in_status('unpublished')
        post = self.companion(article)
        post.hidden = False
        db.session.commit()
        service.delete_article(self.author, article)
        self.assertTrue(post.hidden)
        self.assertIsNone(post.article_id)

    def test_a_delete_that_lost_the_race_is_a_409_and_changes_nothing(self):
        article = self.draft(tags=['one'])
        service.set_slug(self.author, article, 'renamed')
        self.change_behind(article, status='published')
        self.refused(409, service.delete_article, self.author, article)
        self.assertEqual(self.count(Article), 1)
        self.assertEqual(self.count(ArticleSlug), 1)
        self.assertEqual(self.count(ArticleTag), 1)

    def test_reports_holding_the_post_hold_the_delete_until_decided(self):
        article = self.in_status('published')
        post = self.companion(article)
        self.report(post)
        self.assertEqual(post.moderation_status, 'hidden_pending')
        service.unpublish_article(self.author, article)
        self.refused(409, service.delete_article, self.author, article)
        self.assertIsNotNone(db.session.get(Article, article.id))
        self.assertEqual(post.article_id, article.id)
        decide_reports(self.moderator, post, 'dismiss')
        self.assertFalse(post.hidden)
        self.assertEqual(post.moderation_status, 'visible')
        service.delete_article(self.author, article)
        self.assertTrue(post.hidden)
        self.assertIsNone(post.article_id)

    def test_a_removed_post_holds_the_delete_for_good(self):
        article = self.in_status('published')
        post = self.companion(article)
        self.report(post)
        decide_reports(self.moderator, post, 'remove', reason='spam')
        service.unpublish_article(self.author, article)
        error = self.refused(409, service.delete_article, self.author,
                             article)
        with self.app.test_request_context():
            self.assertIn('Moderators', str(error.message))
        self.assertIsNotNone(db.session.get(Article, article.id))
        self.assertEqual(post.moderation_status, 'removed')
        self.assertTrue(post.hidden)

    def test_dismissing_reports_does_not_show_a_deleted_articles_post(self):
        article = self.in_status('published')
        post = self.companion(article)
        self.report(post, count=1)
        service.unpublish_article(self.author, article)
        service.delete_article(self.author, article)
        decide_reports(self.moderator, post, 'dismiss')
        self.assertTrue(post.hidden)
        self.assertIsNone(post.article_id)
        self.assertEqual(post.moderation_status, 'visible')

    def test_deleting_leaves_the_other_articles_alone(self):
        keep = self.draft(title='Keep', tags=['one'])
        gone = self.draft(title='Gone', tags=['one'])
        service.delete_article(self.author, gone)
        self.assertEqual(db.session.scalars(sa.select(Article.id)).all(),
                         [keep.id])
        self.assertEqual(service.tag_names_of(keep), ['one'])


class PublishTests(ArticleCase):
    def test_the_first_publish_makes_the_companion_post(self):
        article = self.draft(title='A fine title', tags=['news', 'python'])
        service.publish_article(self.author, article)
        post = self.companion(article)
        self.assertEqual(article.status, 'published')
        self.assertIsNotNone(article.published_at)
        self.assertEqual(post.body, 'A fine title')
        self.assertEqual(post.article_id, article.id)
        self.assertEqual(post.user_id, self.author.id)
        self.assertFalse(post.hidden)
        names = db.session.scalars(
            sa.select(Tag.name).join(PostTag, PostTag.tag_id == Tag.id)
            .where(PostTag.post_id == post.id).order_by(Tag.name)).all()
        self.assertEqual(names, ['news', 'python'])

    def test_publishing_writes_an_audit_row_and_the_first_revision(self):
        article = self.draft()
        service.publish_article(self.author, article)
        rows = self.audit('article_published')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].actor_id, self.author.id)
        self.assertEqual(rows[0].post_id, article.companion_post_id)
        self.assertEqual(rows[0].target_type, 'article')
        self.assertEqual(rows[0].target_id, article.id)
        revisions = service.list_revisions(self.author, article)
        self.assertEqual([r.number for r in revisions], [1])
        self.assertEqual(revisions[0].title, article.title)

    def test_publishing_again_keeps_the_one_post_and_the_first_date(self):
        article = self.in_status('published')
        first = article.published_at
        post_id = article.companion_post_id
        service.unpublish_article(self.author, article)
        service.publish_article(self.author, article)
        self.assertEqual(article.published_at, first)
        self.assertEqual(article.companion_post_id, post_id)
        self.assertEqual(self.count(Post), 1)
        self.assertEqual(len(self.audit('article_published')), 2)
        self.assertEqual(len(self.audit('article_unpublished')), 1)

    def test_a_scheduled_article_can_be_published_at_once(self):
        article = self.in_status('scheduled')
        service.publish_article(self.author, article)
        self.assertEqual(article.status, 'published')
        self.assertIsNone(article.scheduled_for)

    def test_unpublishing_hides_the_post_and_publishing_brings_it_back(self):
        article = self.in_status('published')
        post = self.companion(article)
        service.unpublish_article(self.author, article)
        self.assertTrue(post.hidden)
        self.assertTrue(article.companion_held)
        service.publish_article(self.author, article)
        self.assertFalse(post.hidden)
        self.assertFalse(article.companion_held)

    def test_a_post_an_admin_hid_is_not_held_and_stays_hidden(self):
        article = self.in_status('published')
        post = self.companion(article)
        post.hidden = True
        db.session.commit()
        service.unpublish_article(self.author, article)
        self.assertFalse(article.companion_held)
        service.publish_article(self.author, article)
        self.assertTrue(post.hidden)

    def test_a_post_moderation_hid_meanwhile_stays_hidden(self):
        for status in ('hidden_pending', 'removed'):
            with self.subTest(status=status):
                article = self.in_status('published')
                post = self.companion(article)
                service.unpublish_article(self.author, article)
                post.moderation_status = status
                db.session.commit()
                service.publish_article(self.author, article)
                self.assertTrue(post.hidden)
                self.assertFalse(article.companion_held)

    def test_a_post_restored_on_appeal_comes_back_with_the_article(self):
        article = self.in_status('published')
        post = self.companion(article)
        service.unpublish_article(self.author, article)
        post.moderation_status = 'restored'
        db.session.commit()
        service.publish_article(self.author, article)
        self.assertFalse(post.hidden)

    def test_unpublishing_an_article_that_never_had_a_post_is_safe(self):
        article = self.in_status('published')
        post = self.companion(article)
        article.companion_post_id = None
        post.article_id = None
        db.session.commit()
        service.unpublish_article(self.author, article)
        self.assertFalse(article.companion_held)
        self.assertEqual(article.status, 'unpublished')


class EditTests(ArticleCase):
    def test_a_draft_is_edited_in_place_with_no_revision(self):
        article = self.draft()
        service.update_article(
            self.author, article, title='New title', body_md='New body',
            cover_gif_url=COVER, tags=['fresh'])
        self.assertEqual(article.title, 'New title')
        self.assertEqual(article.body_md, 'New body')
        self.assertEqual(article.cover_gif_url, COVER)
        self.assertEqual(service.tag_names_of(article), ['fresh'])
        self.assertEqual(self.count(ArticleRevision), 0)

    def test_fields_that_are_not_given_are_kept(self):
        article = self.draft(tags=['keep'], cover_gif_url=COVER)
        service.update_article(self.author, article, body_md='Only this')
        self.assertEqual(article.title, 'My first article')
        self.assertEqual(article.cover_gif_url, COVER)
        self.assertEqual(service.tag_names_of(article), ['keep'])

    def test_the_cover_can_be_removed_and_the_tags_cleared(self):
        article = self.draft(tags=['gone'], cover_gif_url=COVER)
        service.update_article(self.author, article, cover_gif_url=None,
                               tags=[])
        self.assertIsNone(article.cover_gif_url)
        self.assertEqual(service.tag_names_of(article), [])

    def test_a_bad_field_changes_nothing(self):
        article = self.draft()
        self.refused(400, service.update_article, self.author, article,
                     title='Fine', cover_gif_url='nope')
        self.assertEqual(article.title, 'My first article')

    def test_editing_a_published_article_makes_a_new_revision(self):
        article = self.in_status('published')
        service.update_article(self.author, article, title='Better title',
                               body_md='Better body')
        revisions = service.list_revisions(self.author, article)
        self.assertEqual([r.number for r in revisions], [2, 1])
        self.assertEqual(revisions[0].title, 'Better title')
        self.assertEqual(revisions[0].body_md, 'Better body')
        self.assertEqual(revisions[1].title, 'My first article')
        self.assertEqual(revisions[1].body_md, 'Some **bold** words.')

    def test_a_revision_keeps_the_cover_and_the_call_to_action(self):
        article = self.in_status('published')
        service.update_article(
            self.author, article, cover_gif_url=COVER,
            cta={'label': 'Go', 'url': 'https://example.com/x'})
        newest = service.list_revisions(self.author, article)[0]
        self.assertEqual(newest.cover_gif_url, COVER)
        self.assertEqual(json.loads(newest.cta_json)['url'],
                         'https://example.com/x')
        self.assertEqual(service.revision_dict(newest)['cta']['label'], 'Go')

    def test_an_edit_that_changes_nothing_makes_no_revision(self):
        article = self.in_status('published')
        service.update_article(self.author, article, title=article.title,
                               body_md=article.body_md, tags=[])
        self.assertEqual(self.count(ArticleRevision), 1)

    def test_a_tag_only_edit_makes_no_revision_but_moves_the_post_tags(self):
        article = self.in_status('published')
        service.update_article(self.author, article, tags=['alpha'])
        self.assertEqual(self.count(ArticleRevision), 1)
        post = self.companion(article)
        self.assertEqual(self.count(PostTag, PostTag.post_id == post.id), 1)
        service.update_article(self.author, article, tags=['beta'])
        names = db.session.scalars(
            sa.select(Tag.name).join(PostTag, PostTag.tag_id == Tag.id)
            .where(PostTag.post_id == post.id)).all()
        self.assertEqual(names, ['beta'])

    def test_the_post_follows_a_title_edit_of_a_published_article(self):
        article = self.in_status('published')
        service.update_article(self.author, article, title='Renamed')
        self.assertEqual(self.companion(article).body, 'Renamed')
        self.assertEqual(article.slug, 'my-first-article')

    def test_a_scheduled_article_is_edited_in_place(self):
        article = self.in_status('scheduled')
        when = article.scheduled_for
        service.update_article(self.author, article, body_md='Changed')
        self.assertEqual(article.body_md, 'Changed')
        self.assertEqual(article.scheduled_for, when)
        self.assertEqual(self.count(ArticleRevision), 0)

    def test_an_edit_while_unpublished_is_recorded_when_it_goes_out_again(
            self):
        article = self.in_status('unpublished')
        service.update_article(self.author, article, body_md='While away')
        self.assertEqual(self.count(ArticleRevision), 1)
        service.publish_article(self.author, article)
        revisions = service.list_revisions(self.author, article)
        self.assertEqual([r.body_md for r in revisions],
                         ['While away', 'Some **bold** words.'])
        self.assertEqual(self.companion(article).body, article.title)

    def test_republishing_what_was_already_recorded_adds_no_revision(self):
        article = self.in_status('unpublished')
        service.publish_article(self.author, article)
        self.assertEqual(self.count(ArticleRevision), 1)

    def test_a_live_article_cannot_lose_its_body(self):
        for status in ('scheduled', 'published'):
            with self.subTest(status=status):
                article = self.in_status(status)
                self.refused(400, service.update_article, self.author,
                             article, body_md=' ')

    def test_only_the_author_can_edit_or_read_the_revisions(self):
        article = self.in_status('published')
        self.refused(404, service.update_article, self.other, article,
                     title='Mine now')
        self.refused(404, service.list_revisions, self.other, article)
        self.assertEqual(article.title, 'My first article')

    def test_an_edit_of_what_the_job_published_meanwhile_is_a_409(self):
        article = self.in_status('scheduled')
        self.change_behind(article, status='published')
        self.refused(409, service.update_article, self.author, article,
                     body_md='Too late', tags=['late'])
        db.session.expire_all()
        self.assertEqual(article.body_md, 'Some **bold** words.')
        self.assertEqual(service.tag_names_of(article), [])
        self.assertEqual(self.count(ArticleRevision), 0)

    def test_an_edit_of_what_was_unpublished_meanwhile_is_a_409(self):
        article = self.in_status('published')
        post = self.companion(article)
        self.change_behind(article, status='unpublished')
        self.refused(409, service.update_article, self.author, article,
                     title='Too late')
        db.session.expire_all()
        self.assertEqual(article.title, 'My first article')
        self.assertEqual(post.body, 'My first article')
        self.assertEqual(self.count(ArticleRevision), 1)

    def test_a_revision_number_another_transaction_took_is_read_again(self):
        article = self.in_status('published')
        for revision in db.session.scalars(sa.select(ArticleRevision)).all():
            db.session.expunge(revision)
        real = service.newest_revision
        reads = []

        def stale_at_first(article):
            reads.append(article.id)
            return None if len(reads) == 1 else real(article)

        with mock.patch.object(service, 'newest_revision',
                               side_effect=stale_at_first):
            service.update_article(self.author, article, body_md='Edited')
        self.assertEqual(len(reads), 2)
        revisions = service.list_revisions(self.author, article)
        self.assertEqual([r.number for r in revisions], [2, 1])
        self.assertEqual(revisions[0].body_md, 'Edited')

    def test_a_nul_character_is_a_400_not_a_database_error(self):
        link = 'https://example.com/x'
        refused = (
            {'title': 'a\x00b'}, {'body_md': 'a\x00b'},
            {'cta': {'label': 'G\x00o', 'url': link}},
            {'cta': {'label': 'Go', 'heading': '\x00', 'url': link}},
            {'cta': {'label': 'Go', 'text': 'a\x00', 'url': link}},
            {'cta': {'label': 'Go', 'url': link + '\x00'}})
        article = self.draft()
        for fields in refused:
            with self.subTest(fields=fields):
                self.refused(400, service.update_article, self.author,
                             article, **fields)
                self.refused(400, service.create_article, self.author,
                             **{'title': 'Fine', 'body_md': 'Fine', **fields})
        self.assertEqual(self.count(Article), 1)
        self.assertEqual(article.title, 'My first article')


class PublicTests(ArticleCase):
    def test_a_published_article_is_found_by_anyone(self):
        article = self.in_status('published')
        for viewer in (None, AnonymousUserMixin(), self.other, self.author):
            with self.subTest(viewer=viewer):
                self.assertEqual(
                    service.get_public_article(article.slug, viewer),
                    article)

    def test_a_draft_or_scheduled_article_is_found_only_by_its_author(self):
        for status in ('draft', 'scheduled', 'unpublished'):
            with self.subTest(status=status):
                article = self.in_status(status)
                for viewer in (None, AnonymousUserMixin(), self.other):
                    self.assertIsNone(
                        service.get_public_article(article.slug, viewer))
                self.assertEqual(
                    service.get_public_article(article.slug, self.author),
                    article)

    def test_a_hidden_or_removed_companion_hides_the_article_but_not_from_its_author(
            self):
        article = self.in_status('published')
        post = self.companion(article)
        for status in ('hidden_pending', 'removed'):
            with self.subTest(status=status):
                post.hidden = True
                post.moderation_status = status
                db.session.commit()
                for viewer in (None, self.other):
                    self.assertIsNone(
                        service.get_public_article(article.slug, viewer))
                self.assertEqual(
                    service.get_public_article(article.slug, self.author),
                    article)
        post.hidden = True
        post.moderation_status = 'visible'
        db.session.commit()
        self.assertIsNone(service.get_public_article(article.slug, None))

    def test_the_article_is_back_when_the_companion_is_restored(self):
        article = self.in_status('published')
        post = self.companion(article)
        post.hidden = True
        post.moderation_status = 'removed'
        db.session.commit()
        post.hidden = False
        post.moderation_status = 'restored'
        db.session.commit()
        self.assertEqual(service.get_public_article(article.slug, None),
                         article)

    def test_an_old_slug_redirects_only_where_the_article_itself_shows(self):
        article = self.in_status('published')
        old = article.slug
        service.set_slug(self.author, article, 'newer')
        self.assertEqual(service.get_public_article(old, self.other),
                         Redirect('newer'))
        service.unpublish_article(self.author, article)
        self.assertIsNone(service.get_public_article(old, self.other))
        self.assertEqual(service.get_public_article(old, self.author),
                         Redirect('newer'))

    def test_an_unknown_slug_is_none(self):
        self.assertIsNone(service.get_public_article('nothing-here', None))
        self.assertIsNone(service.get_public_article('x' * 300, None))


class DictTests(ArticleCase):
    def test_the_dict_has_the_article_in_the_api_shape(self):
        article = self.draft(tags=['b', 'a'], cover_gif_url=COVER)
        shown = service.article_dict(article)
        self.assertEqual(set(shown), {
            'id', 'title', 'slug', 'url', 'status', 'body_md', 'body_html',
            'cover_gif_url', 'tags', 'cta', 'author_id', 'username',
            'scheduled_for', 'published_at', 'created_at', 'updated_at',
            'companion_post_id'})
        self.assertEqual(shown['tags'], ['a', 'b'])
        self.assertEqual(shown['username'], 'writer')
        self.assertEqual(shown['url'],
                         'https://blog.example.com/a/my-first-article')
        self.assertIn('<strong>bold</strong>', shown['body_html'])
        self.assertIsNone(shown['cta'])
        self.assertIsNone(shown['published_at'])
        self.assertTrue(shown['created_at'].endswith('Z'))

    def test_dicts_of_several_articles_keep_their_own_tags(self):
        first = self.draft(title='One', tags=['x'])
        second = self.draft(title='Two', tags=['y', 'z'])
        shown = service.article_dicts([first, second])
        self.assertEqual([item['tags'] for item in shown],
                         [['x'], ['y', 'z']])
        self.assertEqual(service.article_dicts([]), [])

    def test_the_body_is_markdown_and_raw_html_is_escaped(self):
        html = service.render_markdown(
            '# Title\n\n<script>alert(1)</script>\n\n'
            '[bad](javascript:alert(1)) [good](https://example.com)')
        self.assertIn('<h1>Title</h1>', html)
        self.assertNotIn('<script>', html)
        self.assertNotIn('href="javascript:', html)
        self.assertIn('href="https://example.com"', html)

    def test_an_image_shows_only_when_it_is_from_giphy(self):
        html = service.render_markdown(
            '![a cat](https://media.giphy.com/media/abc123/giphy.gif)')
        self.assertIn('<img', html)
        self.assertIn('src="https://media.giphy.com/media/abc123/giphy.gif"',
                      html)
        self.assertIn('alt="a cat"', html)
        for source in ('https://example.com/cat.png',
                       'http://media.giphy.com/media/abc123/giphy.gif',
                       'https://evilgiphy.com/a.gif', '/local.png'):
            with self.subTest(source=source):
                html = service.render_markdown(
                    'before ![a cat](%s) after' % source)
                self.assertNotIn('<img', html)
                self.assertNotIn(source, html)
                self.assertIn('before a cat after', html)

    def test_the_alt_text_of_an_image_that_is_left_out_is_escaped(self):
        html = service.render_markdown(
            '![<b>x</b> & "y"](https://example.com/a.png)')
        self.assertNotIn('<b>', html)
        self.assertNotIn('<img', html)
        self.assertIn('&lt;b&gt;x&lt;/b&gt; &amp; &quot;y&quot;', html)

    def test_an_outbound_link_is_marked_nofollow_ugc_noopener(self):
        html = service.render_markdown(
            '[out](https://example.com/x) [in](/a/other) [top](#top) '
            '<https://example.com/auto>')
        rel = 'rel="nofollow ugc noopener"'
        self.assertIn('<a href="https://example.com/x" %s>out</a>' % rel,
                      html)
        self.assertIn('<a href="https://example.com/auto" %s>' % rel, html)
        self.assertIn('<a href="/a/other">in</a>', html)
        self.assertIn('<a href="#top">top</a>', html)
        self.assertIn(rel, service.article_dict(self.draft(
            body='[out](https://example.com/x)'))['body_html'])


class JobTests(ArticleCase):
    def run_job(self, now=NOW):
        return publish.articles_job(now)

    def counts(self, **given):
        return {'published': 0, 'moved': 0, 'returned': 0, 'failed': 0,
                **given}

    def test_a_due_article_is_published_with_its_post(self):
        article = self.due()
        self.assertEqual(self.run_job(), self.counts(published=1))
        self.assertEqual(article.status, 'published')
        self.assertEqual(article.published_at, NOW)
        self.assertIsNone(article.scheduled_for)
        post = self.companion(article)
        self.assertEqual(post.body, 'Due article')
        self.assertEqual(post.article_id, article.id)
        rows = self.audit('article_published')
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0].detail_json)['source'],
                         'schedule')

    def test_the_job_run_twice_publishes_once(self):
        article = self.due()
        self.assertEqual(self.run_job(), self.counts(published=1))
        self.assertEqual(self.run_job(), self.counts())
        self.assertEqual(self.run_job(NOW + timedelta(days=1)),
                         self.counts())
        self.assertEqual(self.count(Post), 1)
        self.assertEqual(len(self.audit('article_published')), 1)
        self.assertEqual(self.count(ArticleRevision), 1)
        self.assertEqual(article.status, 'published')

    def test_an_article_that_is_not_due_yet_is_left_alone(self):
        article = self.due(when=NOW + timedelta(seconds=1))
        self.assertEqual(self.run_job(), self.counts())
        self.assertEqual(article.status, 'scheduled')
        self.assertEqual(self.run_job(NOW + timedelta(seconds=1)),
                         self.counts(published=1))

    def test_only_scheduled_articles_are_published(self):
        draft = self.draft(title='Draft')
        gone = self.in_status('unpublished')
        self.assertEqual(self.run_job(), self.counts())
        self.assertEqual(draft.status, 'draft')
        self.assertEqual(gone.status, 'unpublished')

    def test_each_due_article_is_published_in_order_of_its_time(self):
        late = self.due('Late', NOW - timedelta(hours=1))
        early = self.due('Early', NOW - timedelta(hours=5))
        self.assertEqual(self.run_job(), self.counts(published=2))
        self.assertLess(self.companion(early).id, self.companion(late).id)

    def test_an_aware_now_is_read_as_utc(self):
        self.due()
        self.assertEqual(
            self.run_job(NOW.replace(tzinfo=timezone.utc)),
            self.counts(published=1))

    def test_the_job_without_a_time_uses_the_clock(self):
        article = self.due(when=utcnow() - timedelta(minutes=1))
        self.assertEqual(publish.articles_job(), self.counts(published=1))
        self.assertEqual(article.status, 'published')

    def test_a_publish_that_lost_the_claim_does_nothing(self):
        article = self.due()
        db.session.execute(sa.update(Article).where(
            Article.id == article.id).values(status='published'))
        db.session.commit()
        self.assertIsNone(publish.publish_due(article, self.author, NOW))
        self.assertEqual(self.count(Post), 0)
        self.assertEqual(len(self.audit('article_published')), 0)

    def test_a_failure_leaves_the_article_scheduled_for_the_next_run(self):
        article = self.due()
        with mock.patch('app.articles.publish.finish_publish',
                        side_effect=RuntimeError('boom')):
            self.assertEqual(self.run_job(), self.counts(failed=1))
        db.session.expire_all()
        self.assertEqual(article.status, 'scheduled')
        self.assertEqual(self.count(Post), 0)
        self.assertEqual(self.run_job(), self.counts(published=1))

    def test_one_failure_does_not_stop_the_others(self):
        first = self.due('First', NOW - timedelta(hours=3))
        second = self.due('Second', NOW - timedelta(hours=2))
        real = publish.finish_publish

        def fail_for_the_first(article, actor, **detail):
            if article.id == first.id:
                raise RuntimeError('boom')
            return real(article, actor, **detail)

        with mock.patch('app.articles.publish.finish_publish',
                        side_effect=fail_for_the_first):
            self.assertEqual(self.run_job(),
                             self.counts(published=1, failed=1))
        self.assertEqual(second.status, 'published')
        self.assertEqual(first.status, 'scheduled')

    def test_a_lookup_failing_after_the_commit_does_not_fail_the_job(self):
        article = self.due()
        lookup = lookup_only_before_the_commit(service.companion_of)
        with mock.patch('app.articles.service.companion_of',
                        side_effect=lookup):
            self.assertEqual(self.run_job(), self.counts(published=1))
        self.assertEqual(lookup.lookups, [article.id])
        self.assertEqual(article.status, 'published')

    def test_a_link_whose_domain_was_removed_is_not_published(self):
        article = self.due(cta={'label': 'Go', 'url': 'https://example.com/x'})
        db.session.execute(sa.delete(CtaDomain))
        db.session.commit()
        self.assertEqual(self.run_job(), self.counts(returned=1))
        self.assertEqual(article.status, 'draft')
        self.assertIsNone(article.scheduled_for)
        self.assertIsNone(article.companion_post_id)
        self.assertEqual(self.count(Post), 0)
        self.assertEqual(len(self.audit('article_published')), 0)
        notice = db.session.scalars(sa.select(Notice)).one()
        self.assertEqual(notice.kind, 'article_returned_to_draft')
        self.assertEqual(notice.user_id, self.author.id)
        data = json.loads(notice.data_json)
        self.assertEqual(data['article_id'], article.id)
        self.assertEqual(data['reason'], 'cta_not_allowed')
        rows = self.audit('article_returned_draft')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].target_id, article.id)
        self.assertIsNone(rows[0].actor_id)
        self.assertEqual(json.loads(rows[0].detail_json)['reason'],
                         'cta_not_allowed')
        self.assertEqual(self.run_job(), self.counts())
        self.assertEqual(self.count(Notice), 1)

    def test_a_link_that_is_still_listed_is_published(self):
        article = self.due(cta={'label': 'Go', 'url': 'https://example.com/x'})
        self.assertEqual(self.run_job(), self.counts(published=1))
        self.assertEqual(article.status, 'published')
        self.assertEqual(article.cta_url, 'https://example.com/x')
        self.assertEqual(self.count(Notice), 0)

    def test_an_article_with_no_link_is_published_with_no_domain(self):
        db.session.execute(sa.delete(CtaDomain))
        db.session.commit()
        article = self.due()
        self.assertEqual(self.run_job(), self.counts(published=1))
        self.assertEqual(article.status, 'published')

    def test_an_article_returned_for_its_link_publishes_once_fixed(self):
        article = self.due(cta={'label': 'Go', 'url': 'https://example.com/x'})
        db.session.execute(sa.delete(CtaDomain))
        db.session.commit()
        self.run_job()
        service.update_article(self.author, article, cta=None)
        article.status = 'scheduled'
        article.scheduled_for = NOW - timedelta(minutes=1)
        db.session.commit()
        self.assertEqual(self.run_job(), self.counts(published=1))


class BlockedAuthorTests(ArticleCase):
    def test_an_article_of_a_blocked_author_goes_back_to_draft(self):
        until = utcnow() + timedelta(days=2)
        blocked = self.add_user('blocked', posting_blocked_until=until)
        article = self.due(author=blocked)
        self.assertEqual(
            publish.articles_job(NOW),
            {'published': 0, 'moved': 0, 'returned': 1, 'failed': 0})
        self.assertEqual(article.status, 'draft')
        self.assertIsNone(article.scheduled_for)
        self.assertIsNone(article.companion_post_id)
        self.assertEqual(self.count(Post), 0)
        notice = db.session.scalars(sa.select(Notice)).one()
        self.assertEqual(notice.kind, 'article_returned_to_draft')
        self.assertEqual(notice.user_id, blocked.id)
        data = json.loads(notice.data_json)
        self.assertEqual(data['article_id'], article.id)
        self.assertEqual(data['title'], 'Due article')
        rows = self.audit('article_returned_draft')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].target_id, article.id)
        self.assertIsNone(rows[0].actor_id)

    def test_it_is_returned_once_and_publishes_when_scheduled_again(self):
        until = utcnow() + timedelta(days=2)
        blocked = self.add_user('blocked', posting_blocked_until=until)
        article = self.due(author=blocked)
        publish.articles_job(NOW)
        self.assertEqual(publish.articles_job(NOW), {
            'published': 0, 'moved': 0, 'returned': 0, 'failed': 0})
        self.assertEqual(self.count(Notice), 1)
        blocked.posting_blocked_until = None
        article.status = 'scheduled'
        article.scheduled_for = NOW - timedelta(minutes=1)
        db.session.commit()
        self.assertEqual(publish.articles_job(NOW)['published'], 1)

    def test_an_author_whose_block_has_ended_is_published(self):
        ended = self.add_user(
            'ended', posting_blocked_until=utcnow() - timedelta(days=1))
        article = self.due(author=ended)
        self.assertEqual(publish.articles_job(NOW)['published'], 1)
        self.assertEqual(article.status, 'published')


class HolidayShiftTests(ArticleCase):
    def setUp(self):
        super().setUp()
        self.author.country = 'DE'
        db.session.commit()

    def holidays(self, *days):
        return mock.patch(
            'app.articles.publish.holiday_on',
            side_effect=lambda day, country: (
                'A holiday' if day in days else None))

    def run_job(self, now=NOW):
        return publish.articles_job(now)

    def scheduled_for(self, article):
        db.session.refresh(article)
        return article.scheduled_for

    def test_a_holiday_moves_the_date_to_the_next_working_day(self):
        article = self.due(when=datetime(2026, 3, 10, 9, 30))
        with self.holidays(date(2026, 3, 10)) as lookup:
            result = self.run_job(datetime(2026, 3, 10, 12))
        self.assertEqual(result['moved'], 1)
        self.assertEqual(result['published'], 0)
        self.assertEqual(article.status, 'scheduled')
        self.assertEqual(self.scheduled_for(article),
                         datetime(2026, 3, 11, 9, 30))
        lookup.assert_any_call(date(2026, 3, 10), 'DE')
        self.assertEqual(self.count(Post), 0)

    def test_a_following_holiday_is_skipped_too(self):
        article = self.due(when=datetime(2026, 3, 10, 9, 0))
        with self.holidays(date(2026, 3, 10), date(2026, 3, 11)):
            self.run_job(datetime(2026, 3, 10, 12))
        self.assertEqual(self.scheduled_for(article),
                         datetime(2026, 3, 12, 9, 0))

    def test_a_weekend_is_skipped_too(self):
        article = self.due(when=datetime(2026, 3, 13, 9, 0))
        with self.holidays(date(2026, 3, 13)):
            self.run_job(datetime(2026, 3, 13, 12))
        self.assertEqual(self.scheduled_for(article),
                         datetime(2026, 3, 16, 9, 0))

    def test_a_date_on_a_weekend_that_is_no_holiday_is_published(self):
        article = self.due(when=datetime(2026, 3, 14, 9, 0))
        with self.holidays():
            result = self.run_job(datetime(2026, 3, 14, 12))
        self.assertEqual(result['published'], 1)
        self.assertEqual(article.status, 'published')

    def test_a_seventh_day_on_a_weekend_that_is_no_holiday_is_kept(self):
        article = self.due(when=datetime(2026, 3, 15, 9, 0))
        with self.holidays(*(date(2026, 3, day) for day in range(15, 21))):
            self.run_job(datetime(2026, 3, 15, 12))
            self.assertEqual(self.scheduled_for(article),
                             datetime(2026, 3, 22, 9, 0))
            self.assertEqual(
                self.run_job(datetime(2026, 3, 22, 12))['published'], 1)
        self.assertEqual(article.status, 'published')

    def test_the_search_stops_after_seven_days(self):
        article = self.due(when=datetime(2026, 3, 9, 9, 0))
        every_day = mock.patch('app.articles.publish.holiday_on',
                               return_value='A holiday')
        with every_day as lookup:
            self.run_job(datetime(2026, 3, 9, 12))
        self.assertEqual(self.scheduled_for(article),
                         datetime(2026, 3, 16, 9, 0))
        self.assertEqual(lookup.call_count, 1 + 5)

    def test_a_date_that_lands_on_a_holiday_is_shifted_again(self):
        article = self.due(when=datetime(2026, 3, 9, 9, 0))
        every_day = mock.patch('app.articles.publish.holiday_on',
                               return_value='A holiday')
        with every_day:
            self.run_job(datetime(2026, 3, 9, 12))
            self.assertEqual(self.scheduled_for(article),
                             datetime(2026, 3, 16, 9, 0))
            self.run_job(datetime(2026, 3, 16, 12))
        self.assertEqual(self.scheduled_for(article),
                         datetime(2026, 3, 23, 9, 0))
        self.assertEqual(article.status, 'scheduled')

    def test_the_moved_article_publishes_on_its_new_date(self):
        article = self.due(when=datetime(2026, 3, 10, 9, 0))
        with self.holidays(date(2026, 3, 10)):
            self.run_job(datetime(2026, 3, 10, 12))
            self.assertEqual(self.run_job(datetime(2026, 3, 10, 23)),
                             {'published': 0, 'moved': 0, 'returned': 0,
                              'failed': 0})
            self.assertEqual(self.run_job(datetime(2026, 3, 11, 9, 0))[
                'published'], 1)
        self.assertEqual(article.status, 'published')

    def test_a_failed_lookup_keeps_the_date(self):
        article = self.due(when=datetime(2026, 3, 10, 9, 0))
        holidays.reset_cache()
        self.addCleanup(holidays.reset_cache)
        with mock.patch('app.holidays.fetch_holidays', return_value=None):
            result = self.run_job(datetime(2026, 3, 10, 12))
        self.assertEqual(result['published'], 1)
        self.assertEqual(result['moved'], 0)
        self.assertEqual(article.status, 'published')

    def test_an_author_with_no_country_is_never_checked(self):
        self.author.country = None
        db.session.commit()
        article = self.due(when=datetime(2026, 3, 10, 9, 0))
        with self.holidays(date(2026, 3, 10)) as lookup:
            result = self.run_job(datetime(2026, 3, 10, 12))
        self.assertEqual(result['published'], 1)
        lookup.assert_not_called()
        self.assertEqual(article.status, 'published')

    def test_the_date_is_the_authors_own(self):
        self.author.timezone = 'Pacific/Auckland'
        db.session.commit()
        article = self.due(when=datetime(2026, 3, 10, 12, 0))
        with self.holidays(date(2026, 3, 11)) as lookup:
            self.run_job(datetime(2026, 3, 10, 13))
        lookup.assert_any_call(date(2026, 3, 11), 'DE')
        self.assertEqual(self.scheduled_for(article),
                         datetime(2026, 3, 11, 12, 0))

    def test_an_unknown_time_zone_counts_as_utc(self):
        self.author.timezone = 'Mars/Olympus'
        db.session.commit()
        article = self.due(when=datetime(2026, 3, 10, 9, 0))
        with self.holidays(date(2026, 3, 10)):
            self.run_job(datetime(2026, 3, 10, 12))
        self.assertEqual(self.scheduled_for(article),
                         datetime(2026, 3, 11, 9, 0))


class SearchIndexTests(ArticleCase):
    """The companion post is flushed before the commit, so the search hook of
    app.models does not see it; the service indexes it itself."""

    def setUp(self):
        super().setUp()
        self.app.elasticsearch = mock.Mock()

    def indexed(self, post):
        return [call.kwargs['document']
                for call in self.app.elasticsearch.index.call_args_list
                if call.kwargs['id'] == post.id]

    def document(self, body):
        """What the index holds of a visible post by the author."""
        return {'body': body, 'hidden': False, 'required_tier_id': OPEN_TIER,
                'user_id': self.author.id}

    def test_a_lookup_failing_after_the_commit_does_not_fail_the_publish(self):
        article = self.draft()
        lookup = lookup_only_before_the_commit(service.companion_of)
        with mock.patch('app.articles.service.companion_of',
                        side_effect=lookup):
            service.publish_article(self.author, article)
        self.assertEqual(lookup.lookups, [article.id])
        self.assertEqual(article.status, 'published')
        self.assertEqual(self.indexed(self.companion(article))[-1],
                         self.document('My first article'))

    def test_a_companion_that_cannot_be_loaded_is_logged_not_raised(self):
        class Unloadable:
            __tablename__ = 'post'

            @property
            def id(self):
                raise OperationalError(
                    'SELECT post', {}, Exception('connection lost'))

        with self.assertLogs(self.app.logger, 'WARNING') as logs:
            service.reindex_companion(Unloadable())
        self.assertIn('OperationalError', logs.output[0])
        self.app.elasticsearch.index.assert_not_called()

    def test_the_companion_of_a_published_article_is_indexed(self):
        article = self.draft(title='Findable title')
        service.publish_article(self.author, article)
        self.assertEqual(self.indexed(self.companion(article))[-1],
                         self.document('Findable title'))

    def test_an_edited_title_replaces_the_indexed_text(self):
        article = self.in_status('published')
        post = self.companion(article)
        service.update_article(self.author, article, title='Fresh title')
        self.assertEqual(self.indexed(post)[-1],
                         self.document('Fresh title'))

    def test_unpublishing_and_publishing_again_follow_the_hidden_flag(self):
        article = self.in_status('published')
        post = self.companion(article)
        service.unpublish_article(self.author, article)
        self.assertTrue(self.indexed(post)[-1]['hidden'])
        service.publish_article(self.author, article)
        self.assertFalse(self.indexed(post)[-1]['hidden'])

    def test_the_post_the_job_publishes_is_indexed(self):
        article = self.due()
        publish.articles_job(NOW)
        self.assertEqual(self.indexed(self.companion(article))[-1],
                         self.document('Due article'))

    def test_a_deleted_articles_post_is_indexed_as_hidden(self):
        article = self.in_status('unpublished')
        post = self.companion(article)
        post.hidden = False
        db.session.commit()
        service.delete_article(self.author, article)
        self.assertTrue(self.indexed(post)[-1]['hidden'])

    def test_the_post_goes_to_the_index_through_app_search(self):
        article = self.draft()
        with mock.patch('app.search.add_to_index') as add_to_index:
            service.publish_article(self.author, article)
        add_to_index.assert_called_once()
        index, post = add_to_index.call_args.args
        self.assertEqual(index, 'post')
        self.assertEqual(post.id, article.companion_post_id)

    def test_nothing_is_indexed_for_an_edit_that_leaves_the_title_alone(self):
        article = self.in_status('published')
        with mock.patch('app.search.add_to_index') as add_to_index:
            service.update_article(self.author, article, body_md='Other')
        add_to_index.assert_not_called()

    def test_a_search_outage_does_not_undo_the_change(self):
        article = self.draft()
        with mock.patch('app.search.add_to_index',
                        side_effect=RuntimeError('down')):
            with self.assertLogs(self.app.logger, 'WARNING') as logs:
                service.publish_article(self.author, article)
        self.assertIn('RuntimeError', logs.output[0])
        self.assertEqual(article.status, 'published')
        self.assertIsNotNone(self.companion(article))


class ModerationSequenceTests(ArticleCase):
    """The companion post through the real moderation services."""

    def test_a_post_the_reports_hid_stays_hidden_through_a_republish(self):
        article = self.in_status('published')
        post = self.companion(article)
        self.report(post)
        self.assertTrue(post.hidden)
        self.assertEqual(post.moderation_status, 'hidden_pending')
        service.unpublish_article(self.author, article)
        service.publish_article(self.author, article)
        self.assertTrue(post.hidden)
        self.assertEqual(post.moderation_status, 'hidden_pending')
        self.assertFalse(article.companion_held)
        self.assertIsNone(service.get_public_article(article.slug, None))

    def test_a_removed_post_stays_removed_through_unpublish_and_publish(
            self):
        article = self.in_status('published')
        post = self.companion(article)
        self.report(post)
        decide_reports(self.moderator, post, 'remove', reason='spam')
        self.assertEqual(post.moderation_status, 'removed')
        service.unpublish_article(self.author, article)
        service.publish_article(self.author, article)
        self.assertTrue(post.hidden)
        self.assertEqual(post.moderation_status, 'removed')
        self.assertFalse(article.companion_held)
        self.assertIsNone(service.get_public_article(article.slug, None))
        self.assertEqual(service.get_public_article(article.slug, self.author),
                         article)

    def test_a_post_that_showed_comes_back_after_a_dismissal(self):
        article = self.in_status('published')
        post = self.companion(article)
        self.report(post, count=1)
        service.unpublish_article(self.author, article)
        decide_reports(self.moderator, post, 'dismiss')
        service.publish_article(self.author, article)
        self.assertFalse(post.hidden)
        self.assertEqual(service.get_public_article(article.slug, None),
                         article)

    # Tags and body edited together with the M0N-102 tag listener wait for it.


class SeoTests(ArticleCase):
    def test_the_description_is_the_text_of_the_body(self):
        article = self.draft(body='Hello **world**\n\n- one\n- two\n\n'
                                  '`code` and [a link](https://example.com)')
        self.assertEqual(seo.seo_description(article),
                         'Hello world one two code and a link')
        self.assertEqual(seo.seo_title(article), 'My first article')

    def test_a_long_body_is_cut_between_words_to_at_most_160(self):
        article = self.draft(body=' '.join(['word'] * 100))
        description = seo.seo_description(article)
        self.assertLessEqual(len(description), 160)
        self.assertTrue(description.endswith('...'))
        self.assertTrue(description[:-3].rstrip().endswith('word'))

    def test_a_body_that_fits_is_not_cut(self):
        article = self.draft(body='Short and sweet.')
        self.assertEqual(seo.seo_description(article), 'Short and sweet.')

    def test_a_line_break_reads_as_a_space_in_every_description(self):
        self.assertEqual(service.plain_text('Line one\nline two'),
                         'Line one line two')
        for body in ('Line one\nline two', 'Line one  \nline two',
                     'Line one\\\nline two'):
            with self.subTest(body=body):
                article = self.draft(body=body)
                self.assertEqual(seo.seo_description(article),
                                 'Line one line two')
                self.assertEqual(seo.open_graph(article)['og:description'],
                                 'Line one line two')
                self.assertEqual(
                    json.loads(seo.json_ld(article))['description'],
                    'Line one line two')

    def test_an_article_with_no_text_is_described_by_its_title(self):
        article = self.draft(body='![](https://example.com/a.png)')
        self.assertEqual(seo.seo_description(article), article.title)
        article = self.draft(title='Long', body='x' * 300)
        self.assertEqual(seo.seo_description(article), 'Long')

    def test_the_canonical_address_is_built_on_the_public_base_url(self):
        article = self.draft(title='Canonical one')
        self.assertEqual(seo.canonical_url(article),
                         'https://blog.example.com/a/canonical-one')
        self.app.config['PUBLIC_BASE_URL'] = 'https://other.test/'
        self.assertEqual(seo.canonical_url(article),
                         'https://other.test/a/canonical-one')

    def test_the_open_graph_tags(self):
        article = self.draft(title='Shared', body='Share me.',
                             cover_gif_url=COVER)
        service.publish_article(self.author, article)
        tags = seo.open_graph(article)
        self.assertEqual(tags['og:type'], 'article')
        self.assertEqual(tags['og:title'], 'Shared')
        self.assertEqual(tags['og:description'], 'Share me.')
        self.assertEqual(tags['og:url'], 'https://blog.example.com/a/shared')
        self.assertEqual(tags['og:image'], COVER)
        self.assertEqual(tags['twitter:card'], 'summary_large_image')
        self.assertTrue(tags['article:published_time'].endswith('Z'))

    def test_an_article_without_a_cover_or_a_date_has_no_image_or_time(self):
        tags = seo.open_graph(self.draft())
        self.assertNotIn('og:image', tags)
        self.assertNotIn('article:published_time', tags)
        self.assertEqual(tags['twitter:card'], 'summary')

    def test_the_json_ld_describes_the_article(self):
        article = self.draft(title='Marked up', body='Body text.',
                             tags=['b', 'a'], cover_gif_url=COVER)
        service.publish_article(self.author, article)
        data = json.loads(seo.json_ld(article))
        self.assertEqual(data['@context'], 'https://schema.org')
        self.assertEqual(data['@type'], 'Article')
        self.assertEqual(data['headline'], 'Marked up')
        self.assertEqual(data['description'], 'Body text.')
        self.assertEqual(data['mainEntityOfPage'],
                         'https://blog.example.com/a/marked-up')
        self.assertEqual(data['author'], {
            '@type': 'Person', 'name': 'writer',
            'url': 'https://blog.example.com/user/writer'})
        self.assertEqual(data['image'], COVER)
        self.assertEqual(data['keywords'], 'a, b')
        self.assertIn('datePublished', data)
        self.assertIn('dateModified', data)

    def test_the_json_ld_cannot_close_the_script_tag(self):
        title = 'Break </script><script>alert(1)</script> out <!-- now'
        article = self.draft(title=title, body='</script> in the body')
        text = seo.json_ld(article)
        self.assertNotIn('</', text)
        self.assertNotIn('<!--', text)
        data = json.loads(text)
        self.assertEqual(data['headline'], title)
        self.assertEqual(data['description'], '</script> in the body')

    def test_the_context_has_everything_the_page_head_needs(self):
        article = self.draft()
        context = seo.seo_context(article)
        self.assertEqual(set(context), {
            'title', 'description', 'canonical', 'open_graph', 'json_ld'})
        self.assertEqual(context['canonical'], seo.canonical_url(article))


if __name__ == '__main__':
    unittest.main(verbosity=2)
