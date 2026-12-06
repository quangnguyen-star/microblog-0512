#!/usr/bin/env python
from datetime import datetime, timedelta
from html import unescape
import re
import unittest
from unittest import mock
from flask import url_for
import sqlalchemy as sa
from app import create_app, db
from app.models import User, Post, Report, Decision, Appeal, Bookmark
from app.moderation import utcnow
from app.moderation.appeals import decide_appeal
from app.moderation.decisions import decide_reports
from config import Config

REASONS = {'spam': 'Spam', 'harassment': 'Harassment',
           'false_information': 'False information', 'other': 'Other'}
HIDDEN_BY_MODERATION = ('hidden_pending', 'removed')
UNHIDE_REFUSED = 'This post is under moderation and cannot be unhidden.'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def testid_text(html, testid):
    match = re.search(r'data-testid="%s"[^>]*>(.*?)</' % re.escape(testid),
                      html, re.S)
    return unescape(match.group(1)).strip() if match else None


def has_testid(html, testid):
    return 'data-testid="%s"' % testid in html


class AuthorWebCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
        self.add_user('alice')
        self.add_user('bob')
        self.add_user('carol', is_admin=True)
        self.add_user('dave', is_moderator=True)
        self.add_user('reporter_zed')
        self.alice_client = self.sign_in('alice')
        self.bob_client = self.sign_in('bob')
        self.carol_client = self.sign_in('carol')
        self.zed_client = self.sign_in('reporter_zed')
        with self.app.test_request_context():
            self.index_url = url_for('main.index')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def add_user(self, username, **fields):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com',
                        **fields)
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            return user.id

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def make_post(self, username, body, status='visible', hidden=None,
                  reason=None, note=None, removed_ago=timedelta(0)):
        if hidden is None:
            hidden = status in HIDDEN_BY_MODERATION
        with self.app.app_context():
            author = db.session.scalar(
                sa.select(User).where(User.username == username))
            post = Post(body=body, author=author, language='en',
                        hidden=hidden)
            db.session.add(post)
            db.session.flush()
            if status == 'removed':
                moderator = db.session.scalar(
                    sa.select(User).where(User.username == 'dave'))
                decision = Decision(post=post, moderator=moderator,
                                    action='remove', reason=reason, note=note,
                                    created_at=utcnow() - removed_ago)
                db.session.add(decision)
                db.session.flush()
                post.removal_decision = decision
            post.moderation_status = status
            db.session.commit()
            return post.id

    def open_appeal(self, post_id, status='open'):
        with self.app.app_context():
            post = db.session.get(Post, post_id)
            db.session.add(Appeal(
                post=post, author=post.author, note='it was fine',
                removal_decision_id=post.removal_decision_id, status=status))
            db.session.commit()

    def use_elasticsearch(self, post_ids):
        self.app.elasticsearch = mock.Mock()
        self.app.elasticsearch.search.return_value = {
            'hits': {'total': {'value': len(post_ids)},
                     'hits': [{'_id': str(post_id)} for post_id in post_ids]}}

    def get_html(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def reports(self):
        with self.app.app_context():
            return [(report.reporter.username, report.post_id, report.reason,
                     report.note)
                    for report in db.session.scalars(
                        sa.select(Report).order_by(Report.id))]

    def appeals(self):
        with self.app.app_context():
            return [(appeal.post_id, appeal.status, appeal.note)
                    for appeal in db.session.scalars(
                        sa.select(Appeal).order_by(Appeal.id))]

    def post_state(self, post_id):
        with self.app.app_context():
            post = db.session.get(Post, post_id)
            return post.hidden, post.moderation_status

    def post_count(self, body):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(Post).where(
                    Post.body == body))

    def send_report(self, client, post_id, **data):
        return client.post('/post/%d/report' % post_id, data=data)

    def send_appeal(self, client, post_id, **data):
        return client.post('/post/%d/appeal' % post_id, data=data)

    def assertFlashed(self, client, message):
        self.assertIn(message, self.get_html(client, '/index'))


class ReportFormCase(AuthorWebCase):
    def setUp(self):
        super().setUp()
        self.post_id = self.make_post('alice', 'a post worth a look')

    def test_the_page_shows_the_post_and_the_form(self):
        html = self.get_html(self.bob_client,
                             '/post/%d/report' % self.post_id)
        self.assertIn('a post worth a look', html)
        self.assertRegex(
            html, r'<label[^>]*for="reason"[^>]*>\s*Reason\s*</label>')
        for value, label in REASONS.items():
            self.assertRegex(html, r'<option[^>]*value="%s"[^>]*>\s*%s\s*'
                                   r'</option>' % (value, label))
        self.assertRegex(
            html, r'<label[^>]*for="note"[^>]*>\s*Note \(optional\)\s*'
                  r'</label>')
        self.assertRegex(html, r'<textarea[^>]*maxlength="300"')
        self.assertEqual(testid_text(html, 'report-note-counter'), '0 / 300')
        self.assertRegex(html, r'<input[^>]*type="submit"[^>]*'
                               r'value="Send report"')

    def test_a_report_is_filed_and_the_reporter_is_thanked(self):
        response = self.send_report(self.bob_client, self.post_id,
                                    reason='harassment', note='  rude  ')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], self.index_url)
        self.assertFlashed(self.bob_client,
                           'Your report was sent. Thank you.')
        self.assertEqual(self.reports(),
                         [('bob', self.post_id, 'harassment', 'rude')])

    def test_every_reason_is_accepted(self):
        for index, reason in enumerate(REASONS):
            with self.subTest(reason=reason):
                post_id = self.make_post('alice', 'post %d' % index)
                response = self.send_report(self.bob_client, post_id,
                                            reason=reason)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.reports()[-1][1:3], (post_id, reason))

    def test_a_blank_or_missing_note_is_kept_as_none(self):
        other_id = self.make_post('alice', 'another post')
        self.send_report(self.bob_client, self.post_id, reason='spam',
                         note='   ')
        self.send_report(self.bob_client, other_id, reason='spam')
        self.assertEqual(
            self.reports(),
            [('bob', self.post_id, 'spam', None),
             ('bob', other_id, 'spam', None)])

    def test_a_missing_or_unknown_reason_is_answered_with_a_message(self):
        for data in ({}, {'reason': ''}, {'reason': 'nonsense'}):
            with self.subTest(data=data):
                response = self.send_report(self.bob_client, self.post_id,
                                            **data)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers['Location'],
                                 self.index_url)
                self.assertFlashed(self.bob_client,
                                   'Pick a reason for the report.')
                self.assertEqual(self.reports(), [])

    def test_a_note_over_300_characters_is_answered_with_a_message(self):
        response = self.send_report(self.bob_client, self.post_id,
                                    reason='spam', note='x' * 301)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], self.index_url)
        self.assertFlashed(self.bob_client,
                           'The note can be at most 300 characters.')
        self.assertEqual(self.reports(), [])

    def test_a_note_of_exactly_300_characters_is_accepted(self):
        self.send_report(self.bob_client, self.post_id, reason='spam',
                         note='x' * 300)
        self.assertEqual(self.reports(),
                         [('bob', self.post_id, 'spam', 'x' * 300)])

    def test_a_line_break_counts_once_toward_the_limit(self):
        # A browser submits a line break as two characters but counts it as
        # one against maxlength.
        response = self.send_report(self.bob_client, self.post_id,
                                    reason='spam', note='ab\r\n' * 100)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.reports()), 1)

    def test_a_second_report_on_the_same_post_is_refused(self):
        self.send_report(self.bob_client, self.post_id, reason='spam')
        response = self.send_report(self.bob_client, self.post_id,
                                    reason='other')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], self.index_url)
        self.assertFlashed(self.bob_client,
                           'You have already reported this post.')
        self.assertEqual(len(self.reports()), 1)

    def test_your_own_post_cannot_be_reported(self):
        url = '/post/%d/report' % self.post_id
        self.assertEqual(self.alice_client.get(url).status_code, 403)
        self.assertEqual(
            self.send_report(self.alice_client, self.post_id,
                             reason='spam').status_code, 403)
        self.assertEqual(self.reports(), [])

    def test_a_post_that_is_not_reportable_is_not_found(self):
        cases = {
            'admin hid it': self.make_post('alice', 'h1', hidden=True),
            'hidden pending': self.make_post(
                'alice', 'h2', status='hidden_pending'),
            'removed': self.make_post(
                'alice', 'h3', status='removed', reason='spam'),
        }
        cases['missing'] = max(cases.values()) + 100
        for name, post_id in cases.items():
            with self.subTest(case=name):
                url = '/post/%d/report' % post_id
                self.assertEqual(self.bob_client.get(url).status_code, 404)
                self.assertEqual(
                    self.send_report(self.bob_client, post_id,
                                     reason='spam').status_code, 404)
        self.assertEqual(self.reports(), [])

    def test_a_restored_post_can_be_reported(self):
        post_id = self.make_post('alice', 'back again', status='restored')
        response = self.send_report(self.bob_client, post_id, reason='spam')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.reports()), 1)

    def test_a_visitor_who_is_not_signed_in_is_sent_to_sign_in(self):
        client = self.app.test_client()
        url = '/post/%d/report' % self.post_id
        for response in (client.get(url), client.post(
                url, data={'reason': 'spam'})):
            self.assertEqual(response.status_code, 302)
            self.assertTrue(
                response.headers['Location'].startswith('/auth/login'))
        self.assertEqual(self.reports(), [])

    def test_nothing_tells_the_author_who_reported(self):
        self.send_report(self.zed_client, self.post_id, reason='spam',
                         note='please look')
        for url in ('/index', '/explore', '/user/alice', '/notifications',
                    '/post/%d/report' % self.make_post('bob', 'bobs post')):
            with self.subTest(page=url):
                response = self.alice_client.get(url)
                self.assertNotIn('reporter_zed',
                                 response.get_data(as_text=True))


class ReportLinkCase(AuthorWebCase):
    def setUp(self):
        super().setUp()
        self.visible = self.make_post('alice', 'a visible post')
        self.restored = self.make_post('alice', 'a restored post',
                                       status='restored')
        self.admin_hidden = self.make_post('alice', 'an admin hid this',
                                           hidden=True)
        self.pending = self.make_post('alice', 'a pending post',
                                      status='hidden_pending')
        self.removed = self.make_post('alice', 'a removed post',
                                      status='removed', reason='spam')
        self.bobs = self.make_post('bob', 'bob wrote this')

    def test_the_link_is_on_other_peoples_visible_and_restored_posts(self):
        for url in ('/user/alice', '/explore'):
            with self.subTest(page=url):
                html = self.get_html(self.bob_client, url)
                for post_id in (self.visible, self.restored):
                    self.assertTrue(
                        has_testid(html, 'report-post-%d' % post_id))
                    self.assertIn('href="/post/%d/report"' % post_id, html)
                    self.assertEqual(
                        testid_text(html, 'report-post-%d' % post_id),
                        'Report')

    def test_the_link_is_never_on_your_own_post(self):
        alices = [self.visible, self.restored, self.admin_hidden,
                  self.pending, self.removed]
        for client, url, own in ((self.alice_client, '/user/alice', alices),
                                 (self.alice_client, '/explore', alices),
                                 (self.bob_client, '/user/bob', [self.bobs]),
                                 (self.bob_client, '/explore', [self.bobs])):
            with self.subTest(page=url):
                html = self.get_html(client, url)
                for post_id in own:
                    self.assertFalse(
                        has_testid(html, 'report-post-%d' % post_id))
        self.assertNotIn('report-post-',
                         self.get_html(self.alice_client, '/user/alice'))
        self.assertNotIn('report-post-',
                         self.get_html(self.bob_client, '/user/bob'))

    def test_the_link_is_not_on_a_hidden_post_even_for_an_admin(self):
        html = self.get_html(self.carol_client, '/user/alice')
        for post_id in (self.visible, self.restored):
            self.assertTrue(has_testid(html, 'report-post-%d' % post_id))
        for post_id in (self.admin_hidden, self.pending, self.removed):
            self.assertFalse(has_testid(html, 'report-post-%d' % post_id))


class AuthorProfileCase(AuthorWebCase):
    def setUp(self):
        super().setUp()
        self.visible = self.make_post('alice', 'a plain visible post')
        self.pending = self.make_post('alice', 'a post held for review',
                                      status='hidden_pending')
        self.removed = self.make_post('alice', 'a post that was removed',
                                      status='removed', reason='harassment',
                                      note='Targeted a user, see rule 3')
        self.removed_bare = self.make_post(
            'alice', 'a removal with no note', status='removed',
            reason='false_information')
        self.admin_hidden = self.make_post('alice', 'an admin hid this one',
                                           hidden=True)
        self.restored_hidden = self.make_post(
            'alice', 'restored but then hidden', status='restored',
            hidden=True)

    def test_the_author_sees_them_labelled_on_their_own_profile(self):
        html = self.get_html(self.alice_client, '/user/alice')
        for body in ('a plain visible post', 'a post held for review',
                     'a post that was removed', 'a removal with no note'):
            self.assertIn(body, html)
        self.assertEqual(
            testid_text(html, 'post-status-%d' % self.pending),
            'Hidden while under review')
        self.assertEqual(
            testid_text(html, 'post-status-%d' % self.removed), 'Removed')
        self.assertEqual(
            testid_text(html, 'removal-reason-%d' % self.removed),
            'Reason: Harassment')
        self.assertEqual(
            testid_text(html, 'removal-note-%d' % self.removed),
            'Targeted a user, see rule 3')
        self.assertEqual(
            testid_text(html, 'removal-reason-%d' % self.removed_bare),
            'Reason: False information')
        self.assertFalse(
            has_testid(html, 'removal-note-%d' % self.removed_bare))
        self.assertFalse(has_testid(html, 'post-status-%d' % self.visible))
        self.assertFalse(
            has_testid(html, 'removal-reason-%d' % self.pending))

    def test_posts_an_admin_hid_stay_invisible_to_their_author(self):
        html = self.get_html(self.alice_client, '/user/alice')
        self.assertNotIn('an admin hid this one', html)
        self.assertNotIn('restored but then hidden', html)

    def test_nobody_else_sees_them_on_the_profile(self):
        html = self.get_html(self.bob_client, '/user/alice')
        self.assertIn('a plain visible post', html)
        for body in ('a post held for review', 'a post that was removed',
                     'a removal with no note', 'an admin hid this one'):
            self.assertNotIn(body, html)
        self.assertNotIn('post-status-', html)
        self.assertNotIn('Hidden while under review', html)
        response = self.app.test_client().get('/user/alice')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers['Location'].startswith('/auth/login'))
        self.assertNotIn('a post that was removed',
                         response.get_data(as_text=True))

    def test_an_admin_sees_the_same_list_as_before_without_author_labels(
            self):
        html = self.get_html(self.carol_client, '/user/alice')
        for body in ('a post held for review', 'a post that was removed',
                     'an admin hid this one'):
            self.assertIn(body, html)
        self.assertNotIn('post-status-', html)
        self.assertNotIn('appeal-form-', html)
        self.assertEqual(html.count('class="badge text-bg-secondary">Hidden'),
                         5)

    def test_they_are_never_on_home_explore_search_or_bookmarks(self):
        moderated = [self.pending, self.removed, self.removed_bare,
                     self.admin_hidden]
        with self.app.app_context():
            alice = db.session.scalar(
                sa.select(User).where(User.username == 'alice'))
            bob = db.session.scalar(
                sa.select(User).where(User.username == 'bob'))
            bob.follow(alice)
            for user in (alice, bob):
                for post_id in moderated:
                    db.session.add(Bookmark(user=user, post_id=post_id))
            db.session.commit()
        self.use_elasticsearch([self.visible] + moderated)
        for name, client in (('alice', self.alice_client),
                             ('bob', self.bob_client)):
            for url in ('/index', '/explore', '/bookmarks',
                        '/search?q=post'):
                with self.subTest(viewer=name, page=url):
                    html = self.get_html(client, url)
                    for body in ('a post held for review',
                                 'a post that was removed',
                                 'a removal with no note',
                                 'an admin hid this one'):
                        self.assertNotIn(body, html)
                    self.assertNotIn('post-status-', html)

    def test_the_authors_own_hidden_posts_have_no_bookmark_toggle(self):
        html = self.get_html(self.alice_client, '/user/alice')
        self.assertTrue(has_testid(html, 'bookmark-toggle-%d' % self.visible))
        for post_id in (self.pending, self.removed, self.removed_bare):
            self.assertFalse(
                has_testid(html, 'bookmark-toggle-%d' % post_id))


class AppealCase(AuthorWebCase):
    def setUp(self):
        super().setUp()
        self.removed = self.make_post('alice', 'a post that was removed',
                                      status='removed', reason='spam')
        self.pending = self.make_post('alice', 'a post held for review',
                                      status='hidden_pending')

    def profile(self, client=None):
        return self.get_html(client or self.alice_client, '/user/alice')

    def test_the_form_shows_on_a_removed_post_with_no_appeal(self):
        html = self.profile()
        self.assertIn('action="/post/%d/appeal"' % self.removed, html)
        self.assertRegex(
            html, r'<label[^>]*for="appeal-note-%d"[^>]*>\s*Appeal note\s*'
                  r'</label>' % self.removed)
        self.assertRegex(html, r'<textarea[^>]*id="appeal-note-%d"[^>]*'
                               r'maxlength="500"' % self.removed)
        self.assertEqual(testid_text(html, 'appeal-note-counter'), '0 / 500')
        self.assertRegex(html, r'<button[^>]*>\s*Appeal removal\s*</button>')
        self.assertFalse(
            has_testid(html, 'appeal-status-%d' % self.removed))

    def test_the_form_is_not_on_a_post_that_is_only_held_for_review(self):
        html = self.profile()
        self.assertNotIn('action="/post/%d/appeal"' % self.pending, html)
        self.assertEqual(html.count('Appeal removal'), 1)

    def test_nobody_but_the_author_gets_the_form(self):
        for client in (self.bob_client, self.carol_client):
            html = self.profile(client)
            self.assertNotIn('/appeal"', html)
            self.assertNotIn('Appeal removal', html)

    def test_the_form_closes_after_the_appeal_window(self):
        old = self.make_post('alice', 'removed long ago', status='removed',
                             reason='spam', removed_ago=timedelta(days=8))
        recent = self.make_post('alice', 'removed a while ago',
                                status='removed', reason='spam',
                                removed_ago=timedelta(days=6))
        html = self.profile()
        self.assertNotIn('action="/post/%d/appeal"' % old, html)
        self.assertIn('action="/post/%d/appeal"' % recent, html)
        self.assertEqual(testid_text(html, 'post-status-%d' % old), 'Removed')

    def test_the_status_follows_the_appeal(self):
        for status, label in (('open', 'Appeal: open'),
                              ('restored', 'Appeal: restored'),
                              ('upheld', 'Appeal: upheld')):
            with self.subTest(status=status):
                post_id = self.make_post(
                    'alice', 'removed, appeal ' + status, status='removed',
                    reason='spam')
                self.open_appeal(post_id, status=status)
                html = self.profile()
                self.assertEqual(
                    testid_text(html, 'appeal-status-%d' % post_id), label)
                self.assertNotIn('action="/post/%d/appeal"' % post_id, html)

    def test_the_status_stays_after_the_window_has_closed(self):
        old = self.make_post('alice', 'removed long ago', status='removed',
                             reason='spam', removed_ago=timedelta(days=30))
        self.open_appeal(old, status='upheld')
        self.assertEqual(
            testid_text(self.profile(), 'appeal-status-%d' % old),
            'Appeal: upheld')

    def test_an_appeal_is_filed(self):
        response = self.send_appeal(self.alice_client, self.removed,
                                    note='  I was quoting someone  ')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], '/user/alice')
        self.assertFlashed(self.alice_client, 'Your appeal was sent.')
        self.assertEqual(
            self.appeals(),
            [(self.removed, 'open', 'I was quoting someone')])
        html = self.profile()
        self.assertEqual(
            testid_text(html, 'appeal-status-%d' % self.removed),
            'Appeal: open')
        self.assertNotIn('action="/post/%d/appeal"' % self.removed, html)

    def test_a_second_appeal_is_refused(self):
        self.send_appeal(self.alice_client, self.removed, note='first')
        response = self.send_appeal(self.alice_client, self.removed,
                                    note='second')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], self.index_url)
        self.assertFlashed(self.alice_client,
                           'This removal has already been appealed.')
        self.assertEqual(len(self.appeals()), 1)

    def test_a_missing_note_is_answered_with_a_message(self):
        for data in ({}, {'note': '   '}):
            with self.subTest(data=data):
                response = self.send_appeal(self.alice_client, self.removed,
                                            **data)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers['Location'],
                                 self.index_url)
                self.assertFlashed(self.alice_client,
                                   'Say why the removal was wrong.')
        self.assertEqual(self.appeals(), [])

    def test_a_note_over_500_characters_is_answered_with_a_message(self):
        response = self.send_appeal(self.alice_client, self.removed,
                                    note='x' * 501)
        self.assertEqual(response.headers['Location'], self.index_url)
        self.assertFlashed(self.alice_client,
                           'The note can be at most 500 characters.')
        self.send_appeal(self.alice_client, self.removed, note='x' * 500)
        self.assertEqual(len(self.appeals()), 1)

    def test_an_appeal_after_the_window_is_answered_with_a_message(self):
        old = self.make_post('alice', 'removed long ago', status='removed',
                             reason='spam', removed_ago=timedelta(days=8))
        response = self.send_appeal(self.alice_client, old, note='too late')
        self.assertEqual(response.headers['Location'], self.index_url)
        self.assertFlashed(self.alice_client,
                           'The appeal window of 7 days has closed.')
        self.assertEqual(self.appeals(), [])

    def test_a_post_that_was_not_removed_cannot_be_appealed(self):
        response = self.send_appeal(self.alice_client, self.pending,
                                    note='unfair')
        self.assertEqual(response.headers['Location'], self.index_url)
        self.assertFlashed(self.alice_client,
                           'This post has not been removed.')
        self.assertEqual(self.appeals(), [])

    def test_only_the_author_can_appeal_and_the_post_must_exist(self):
        self.assertEqual(
            self.send_appeal(self.bob_client, self.removed,
                             note='not mine').status_code, 403)
        self.assertEqual(
            self.send_appeal(self.alice_client, self.removed + 100,
                             note='nothing').status_code, 404)
        self.assertEqual(
            self.app.test_client().post(
                '/post/%d/appeal' % self.removed,
                data={'note': 'anon'}).status_code, 302)
        self.assertEqual(self.appeals(), [])


class PostingBlockCase(AuthorWebCase):
    UNTIL = datetime(2099, 1, 2, 3, 4, 59)

    def block(self, username, until):
        with self.app.app_context():
            user = db.session.scalar(
                sa.select(User).where(User.username == username))
            user.posting_blocked_until = until
            db.session.commit()

    def test_a_blocked_user_gets_no_post_form_and_sees_the_date(self):
        self.block('alice', self.UNTIL)
        html = self.get_html(self.alice_client, '/index')
        self.assertNotIn('Say something', html)
        self.assertNotRegex(html, r'<textarea[^>]*name="post"')
        self.assertEqual(testid_text(html, 'posting-blocked'),
                         'You cannot post until 2099-01-02 03:04 UTC.')

    def test_a_post_from_a_blocked_user_creates_nothing(self):
        self.block('alice', self.UNTIL)
        response = self.alice_client.post('/index',
                                          data={'post': 'sneaking one in'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], self.index_url)
        self.assertEqual(self.post_count('sneaking one in'), 0)
        self.assertFlashed(self.alice_client,
                           'You cannot post until 2099-01-02 03:04 UTC.')

    def test_a_block_that_has_ended_no_longer_applies(self):
        self.block('alice', utcnow() - timedelta(minutes=1))
        html = self.get_html(self.alice_client, '/index')
        self.assertIn('Say something', html)
        self.assertFalse(has_testid(html, 'posting-blocked'))
        self.alice_client.post('/index', data={'post': 'back again'})
        self.assertEqual(self.post_count('back again'), 1)

    def test_a_block_only_applies_to_the_blocked_user(self):
        self.block('alice', self.UNTIL)
        html = self.get_html(self.bob_client, '/index')
        self.assertIn('Say something', html)
        self.assertFalse(has_testid(html, 'posting-blocked'))
        self.bob_client.post('/index', data={'post': 'bob is free'})
        self.assertEqual(self.post_count('bob is free'), 1)

    def test_the_post_form_is_unchanged_for_an_unblocked_user(self):
        html = self.get_html(self.alice_client, '/index')
        self.assertRegex(
            html, r'<label[^>]*for="post"[^>]*>\s*Say something\s*</label>')
        self.assertRegex(html, r'<textarea[^>]*name="post"')
        self.assertRegex(html, r'<input[^>]*type="submit"[^>]*'
                               r'value="Submit"')
        self.assertIn('id="ai-improve"', html)
        self.assertIn('id="gif-picker"', html)
        self.assertIn('data-testid="post-tools"', html)
        self.assertFalse(has_testid(html, 'posting-blocked'))
        response = self.alice_client.post('/index',
                                          data={'post': 'a normal post'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.post_count('a normal post'), 1)

    def test_explore_never_shows_the_block_notice(self):
        self.block('alice', self.UNTIL)
        html = self.get_html(self.alice_client, '/explore')
        self.assertFalse(has_testid(html, 'posting-blocked'))


class UnhideGuardCase(AuthorWebCase):
    def unhide(self, post_id, **data):
        return self.carol_client.post('/post/%d/unhide' % post_id, data=data)

    def hide(self, post_id, **data):
        return self.carol_client.post('/post/%d/hide' % post_id, data=data)

    def test_an_admin_cannot_unhide_a_post_under_moderation(self):
        for status in HIDDEN_BY_MODERATION:
            with self.subTest(status=status):
                post_id = self.make_post('alice', 'held ' + status,
                                         status=status, reason='spam')
                response = self.unhide(post_id)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.post_state(post_id), (True, status))
                self.assertFlashed(self.carol_client, UNHIDE_REFUSED)

    def test_the_guard_keeps_the_next_url_and_anchor(self):
        post_id = self.make_post('alice', 'held', status='hidden_pending')
        response = self.unhide(post_id, next='/user/alice')
        self.assertEqual(response.headers['Location'],
                         '/user/alice#post%d' % post_id)

    def test_every_other_post_unhides_as_before(self):
        cases = {'visible': True, 'restored': True}
        for status, hidden in cases.items():
            with self.subTest(status=status):
                post_id = self.make_post('alice', 'hid ' + status,
                                         status=status, hidden=hidden)
                response = self.unhide(post_id)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.post_state(post_id), (False, status))
                self.assertNotIn(UNHIDE_REFUSED,
                                 self.get_html(self.carol_client, '/index'))

    def test_hide_is_unchanged(self):
        visible = self.make_post('alice', 'to hide')
        pending = self.make_post('alice', 'already held',
                                 status='hidden_pending')
        self.assertEqual(self.hide(visible).status_code, 302)
        self.assertEqual(self.hide(pending).status_code, 302)
        self.assertEqual(self.post_state(visible), (True, 'visible'))
        self.assertEqual(self.post_state(pending), (True, 'hidden_pending'))
        self.assertNotIn(UNHIDE_REFUSED,
                         self.get_html(self.carol_client, '/index'))

    def test_a_non_admin_still_cannot_unhide(self):
        post_id = self.make_post('alice', 'to keep', hidden=True)
        response = self.bob_client.post('/post/%d/unhide' % post_id)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.post_state(post_id), (True, 'visible'))


class LandedServicesCase(AuthorWebCase):
    """The pages against the real report, decision and appeal services."""

    def user_named(self, username):
        return db.session.scalar(
            sa.select(User).where(User.username == username))

    def remove(self, post_id, reason, note=None):
        with self.app.app_context():
            decide_reports(self.user_named('dave'),
                           db.session.get(Post, post_id), 'remove',
                           reason=reason, note=note)

    def decide(self, post_id, outcome):
        with self.app.app_context():
            appeal = db.session.scalar(
                sa.select(Appeal).where(Appeal.post_id == post_id))
            decide_appeal(self.user_named('carol'), appeal, outcome)

    def profile(self):
        return self.get_html(self.alice_client, '/user/alice')

    def test_reports_hold_the_post_and_a_removal_is_labelled(self):
        post_id = self.make_post('alice', 'a post that gets reported')
        for client in (self.bob_client, self.zed_client, self.carol_client):
            response = self.send_report(client, post_id, reason='spam')
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.post_state(post_id), (True, 'hidden_pending'))
        self.assertEqual(
            testid_text(self.profile(), 'post-status-%d' % post_id),
            'Hidden while under review')

        self.remove(post_id, 'harassment', 'Targeted abuse')
        html = self.profile()
        self.assertEqual(testid_text(html, 'post-status-%d' % post_id),
                         'Removed')
        self.assertEqual(testid_text(html, 'removal-reason-%d' % post_id),
                         'Reason: Harassment')
        self.assertEqual(testid_text(html, 'removal-note-%d' % post_id),
                         'Targeted abuse')
        self.assertIn('action="/post/%d/appeal"' % post_id, html)

    def test_a_restored_appeal_shows_on_the_restored_post(self):
        post_id = self.make_post('alice', 'reported and removed')
        for client in (self.bob_client, self.zed_client):
            self.send_report(client, post_id, reason='spam')
        self.remove(post_id, 'spam')
        response = self.send_appeal(self.alice_client, post_id,
                                    note='It was a joke.')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            testid_text(self.profile(), 'appeal-status-%d' % post_id),
            'Appeal: open')

        self.decide(post_id, 'restore')
        self.assertEqual(self.post_state(post_id), (False, 'restored'))
        html = self.profile()
        self.assertEqual(testid_text(html, 'appeal-status-%d' % post_id),
                         'Appeal: restored')
        self.assertFalse(has_testid(html, 'post-status-%d' % post_id))
        self.assertFalse(has_testid(html, 'removal-reason-%d' % post_id))
        self.assertFalse(
            has_testid(self.get_html(self.bob_client, '/user/alice'),
                       'appeal-status-%d' % post_id))
        self.assertIn('reported and removed',
                      self.get_html(self.bob_client, '/explore'))

    def test_an_upheld_appeal_keeps_the_post_removed(self):
        post_id = self.make_post('alice', 'reported and upheld')
        for client in (self.bob_client, self.zed_client):
            self.send_report(client, post_id, reason='other')
        self.remove(post_id, 'other', 'Not welcome here')
        self.send_appeal(self.alice_client, post_id, note='Please look again.')
        self.decide(post_id, 'uphold')
        html = self.profile()
        self.assertEqual(testid_text(html, 'post-status-%d' % post_id),
                         'Removed')
        self.assertEqual(testid_text(html, 'appeal-status-%d' % post_id),
                         'Appeal: upheld')
        self.assertFalse(has_testid(html, 'appeal-note-counter'))

    def test_a_dismissed_hold_returns_the_post_to_everyone(self):
        post_id = self.make_post('alice', 'held, then cleared')
        for client in (self.bob_client, self.zed_client, self.carol_client):
            self.send_report(client, post_id, reason='spam')
        with self.app.app_context():
            decide_reports(self.user_named('dave'),
                           db.session.get(Post, post_id), 'dismiss')
        self.assertEqual(self.post_state(post_id), (False, 'visible'))
        self.assertFalse(
            has_testid(self.profile(), 'post-status-%d' % post_id))
        self.assertIn('held, then cleared',
                      self.get_html(self.bob_client, '/explore'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
