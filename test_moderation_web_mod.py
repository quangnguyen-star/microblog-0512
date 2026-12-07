#!/usr/bin/env python
from datetime import timedelta
import re
import unittest
from flask import url_for
import sqlalchemy as sa
from app import create_app, db
from app.models import Appeal, Decision, Notice, Post, Report, User
from app.moderation import utcnow
from app.moderation.appeals import file_appeal
from app.moderation.decisions import decide_reports
from app.moderation.reports import report_post
from config import Config

REPORTERS = ('zq_reporter_ann', 'zq_reporter_ben', 'zq_reporter_cy')
QUEUE = '/moderation'
NO_OPEN_REPORTS = 'This post has no open reports to decide on.'
ALREADY_DECIDED = 'This appeal has already been decided.'
NAV_LINK = re.compile(r'<a class="nav-link"([^>]*)>(.*?)</a>', re.S)
NAVBAR = re.compile(r'<nav class="navbar.*?</nav>', re.S)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def button_labels(html):
    return re.findall(r'<button[^>]*>\s*([^<]*?)\s*</button>', html)


def nav_links(html):
    links = []
    for attrs, inner in NAV_LINK.findall(html):
        href = re.search(r'href="([^"]*)"', attrs).group(1)
        testid = re.search(r'data-testid="([^"]*)"', attrs)
        text = ' '.join(re.sub(r'<[^>]+>', ' ', inner).split())
        links.append((text, href, testid.group(1) if testid else None))
    return links


def row_text(html, testid):
    match = re.search(
        r'data-testid="%s"[^>]*>\s*([^<]*?)\s*<' % re.escape(testid), html)
    return match.group(1) if match else None


class ModerationWebCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            self.add_user('ada', is_admin=True)
            self.add_user('mona', is_moderator=True)
            self.add_user('milo', is_moderator=True)
            for name in ('pat', 'alice', 'bella', 'cora') + REPORTERS:
                self.add_user(name)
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
        return user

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

    def make_post(self, author, body):
        with self.app.app_context():
            post = Post(body=body, author=self.user(author))
            db.session.add(post)
            db.session.commit()
            return post.id

    def make_report(self, post_id, reporter, reason='spam', note=None,
                    hours=0):
        with self.app.app_context():
            post = db.session.get(Post, post_id)
            report = report_post(self.user(reporter), post, reason, note)
            report.created_at = utcnow() - timedelta(hours=hours)
            db.session.commit()
            return report.id

    def escalate(self, post_id):
        with self.app.app_context():
            db.session.execute(
                sa.update(Report).where(Report.post_id == post_id)
                .values(escalated_at=utcnow()))
            db.session.commit()

    def make_appeal(self, author, remover='milo'):
        post_id = self.make_post(author, 'removed post by ' + author)
        self.make_report(post_id, REPORTERS[0])
        with self.app.app_context():
            post = db.session.get(Post, post_id)
            decide_reports(self.user(remover), post, 'remove',
                           reason='spam', note='REMOVAL-NOTE')
            appeal = file_appeal(self.user(author), post, 'APPEAL-NOTE')
            return post_id, appeal.id

    def post_state(self, post_id):
        with self.app.app_context():
            post = db.session.get(Post, post_id)
            return post.moderation_status, post.hidden

    def report_statuses(self, post_id):
        with self.app.app_context():
            return sorted(db.session.scalars(
                sa.select(Report.status).where(Report.post_id == post_id)))

    def appeal_status(self, appeal_id):
        with self.app.app_context():
            return db.session.get(Appeal, appeal_id).status

    def notice_kinds(self, username):
        with self.app.app_context():
            return sorted(db.session.scalars(
                sa.select(Notice.kind).join(User, Notice.user_id == User.id)
                .where(User.username == username)))

    def decisions_on(self, post_id):
        with self.app.app_context():
            return [(d.action, d.reason, d.note, d.moderator.username)
                    for d in db.session.scalars(
                        sa.select(Decision).where(Decision.post_id == post_id)
                        .order_by(Decision.id))]

    def get_html(self, username, url):
        response = self.client_of(username).get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def decide(self, username, post_id, **data):
        return self.client_of(username).post(
            '/moderation/post/%d' % post_id, data=data,
            follow_redirects=True)

    def rule_on_appeal(self, username, appeal_id, **data):
        return self.client_of(username).post(
            '/moderation/appeal/%d' % appeal_id, data=data,
            follow_redirects=True)

    def assert_no_reporters(self, html):
        for name in REPORTERS:
            self.assertNotIn(name, html)


class AccessCase(ModerationWebCase):
    def setUp(self):
        super().setUp()
        self.post_id = self.make_post('alice', 'reported post by alice')
        self.make_report(self.post_id, REPORTERS[0], 'spam')
        self.make_report(self.post_id, REPORTERS[1], 'harassment')
        _, self.appeal_id = self.make_appeal('bella')
        self.urls = [QUEUE, '/moderation/post/%d' % self.post_id,
                     '/moderation/appeal/%d' % self.appeal_id]

    def test_moderators_and_admins_reach_the_pages(self):
        for name in ('mona', 'ada'):
            for url in self.urls:
                with self.subTest(viewer=name, page=url):
                    self.get_html(name, url)

    def test_plain_users_get_403_on_every_page(self):
        for url in self.urls:
            with self.subTest(page=url):
                response = self.client_of('pat').get(url)
                self.assertEqual(response.status_code, 403)

    def test_anonymous_visitors_are_sent_to_login(self):
        for url in self.urls:
            with self.subTest(page=url):
                response = self.app.test_client().get(url)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(
                    response.headers['Location'].startswith('/auth/login'))

    def test_plain_users_and_anonymous_visitors_cannot_post(self):
        for url, data in ((self.urls[1], {'action': 'dismiss'}),
                          (self.urls[2], {'outcome': 'restore'})):
            with self.subTest(page=url):
                response = self.client_of('pat').post(url, data=data)
                self.assertEqual(response.status_code, 403)
                response = self.app.test_client().post(url, data=data)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(
                    response.headers['Location'].startswith('/auth/login'))
        self.assertEqual(self.report_statuses(self.post_id),
                         ['open', 'open'])
        self.assertEqual(self.appeal_status(self.appeal_id), 'open')

    def test_unknown_post_and_appeal_are_404(self):
        for url in ('/moderation/post/9999', '/moderation/appeal/9999'):
            with self.subTest(page=url):
                response = self.client_of('mona').get(url)
                self.assertEqual(response.status_code, 404)

    def test_an_id_no_row_can_have_is_404(self):
        for number in (2 ** 63, 2 ** 63 - 1):
            for url in ('/moderation/post/%d' % number,
                        '/moderation/appeal/%d' % number):
                with self.subTest(page=url):
                    client = self.client_of('mona')
                    self.assertEqual(client.get(url).status_code, 404)
                    response = client.post(
                        url, data={'action': 'dismiss', 'outcome': 'restore'})
                    self.assertEqual(response.status_code, 404)


class QueueCase(ModerationWebCase):
    def setUp(self):
        super().setUp()
        self.old = self.make_post('alice', 'old reported post')
        self.mid = self.make_post('bella', 'middle reported post')
        self.new = self.make_post('cora', 'new reported post')
        self.make_report(self.new, REPORTERS[2], 'spam', hours=2)
        self.make_report(self.old, REPORTERS[0], 'spam', hours=60)
        self.make_report(self.old, REPORTERS[1], 'harassment', hours=50)
        self.make_report(self.mid, REPORTERS[0], 'other', hours=10)

    def testid(self, kind, post_id):
        return 'data-testid="queue-%s-%d"' % (kind, post_id)

    def test_rows_are_listed_oldest_report_first(self):
        html = self.get_html('mona', QUEUE)
        positions = [html.index(self.testid('row', post_id))
                     for post_id in (self.old, self.mid, self.new)]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(html.count('data-testid="queue-row-'), 3)

    def test_a_row_shows_the_author_reasons_count_age_and_review_link(self):
        html = self.get_html('mona', QUEUE)
        self.assertRegex(html, r'<h1>\s*Moderation\s*</h1>')
        self.assertIn('Spam (1)', html)
        self.assertIn('Harassment (1)', html)
        self.assertEqual(row_text(html, 'queue-count-%d' % self.old), '2')
        self.assertEqual(row_text(html, 'queue-count-%d' % self.mid), '1')
        age = float(row_text(html, 'queue-age-%d' % self.old).split()[0])
        self.assertTrue(60 <= age < 60.2)
        link = re.search(
            r'<a[^>]*href="([^"]*)"[^>]*data-testid="queue-review-%d"[^>]*>'
            r'\s*Review\s*</a>' % self.old, html)
        self.assertIsNotNone(link)
        self.assertEqual(link.group(1), '/moderation/post/%d' % self.old)
        for author in ('alice', 'bella', 'cora'):
            self.assertIn('>%s</a>' % author, html)

    def test_only_a_row_past_the_target_is_marked_overdue(self):
        html = self.get_html('mona', QUEUE)
        self.assertIn(self.testid('overdue', self.old), html)
        self.assertNotIn(self.testid('overdue', self.mid), html)
        self.assertNotIn(self.testid('overdue', self.new), html)

    def test_escalated_rows_are_for_admins_only(self):
        self.escalate(self.old)
        moderator_html = self.get_html('mona', QUEUE)
        self.assertNotIn(self.testid('row', self.old), moderator_html)
        self.assertNotIn(self.testid('escalated', self.old), moderator_html)
        self.assertIn(self.testid('row', self.mid), moderator_html)
        admin_html = self.get_html('ada', QUEUE)
        self.assertIn(self.testid('row', self.old), admin_html)
        self.assertIn(self.testid('escalated', self.old), admin_html)
        self.assertNotIn(self.testid('escalated', self.mid), admin_html)

    def test_the_viewers_own_posts_are_left_out(self):
        own = self.make_post('mona', 'reported post by mona')
        self.make_report(own, REPORTERS[1], 'spam', hours=1)
        self.assertNotIn(self.testid('row', own),
                         self.get_html('mona', QUEUE))
        self.assertIn(self.testid('row', own), self.get_html('milo', QUEUE))
        self.assertIn(self.testid('row', own), self.get_html('ada', QUEUE))

    def test_a_long_body_is_cut_by_css_not_in_the_text(self):
        body = ('word ' * 28).strip()
        post_id = self.make_post('alice', body)
        self.make_report(post_id, REPORTERS[0], 'spam')
        html = self.get_html('mona', QUEUE)
        self.assertIn('>%s</div>' % body, html)
        self.assertIn('text-truncate', html)

    def test_the_queue_has_no_reporter_names(self):
        for name in ('mona', 'ada'):
            self.assert_no_reporters(self.get_html(name, QUEUE))


class EmptyQueueCase(ModerationWebCase):
    def test_empty_states_say_what_is_missing(self):
        html = self.get_html('mona', QUEUE)
        self.assertEqual(row_text(html, 'queue-empty'), 'No reported posts.')
        self.assertEqual(row_text(html, 'appeals-empty'),
                         'No appeals to review.')
        self.assertRegex(html, r'<h2[^>]*>\s*Appeals\s*</h2>')
        self.assertNotIn('data-testid="queue-row-', html)


class DecisionCase(ModerationWebCase):
    def setUp(self):
        super().setUp()
        self.post_id = self.make_post('alice', 'reported post by alice')
        self.make_report(self.post_id, REPORTERS[0], 'spam', 'NOTE-ONE')
        self.make_report(self.post_id, REPORTERS[1], 'harassment', 'NOTE-TWO')
        self.url = '/moderation/post/%d' % self.post_id

    def assert_recorded(self, response):
        self.assertEqual(response.request.path, QUEUE)
        html = response.get_data(as_text=True)
        self.assertIn('Decision recorded.', html)
        self.assert_no_reporters(html)

    def test_the_page_shows_reasons_notes_and_the_form(self):
        html = self.get_html('mona', self.url)
        self.assertRegex(html, r'<h1>\s*Reported post\s*</h1>')
        self.assertIn('reported post by alice', html)
        for text in ('Spam', 'Harassment', 'NOTE-ONE', 'NOTE-TWO'):
            self.assertIn(text, html)
        for label in ('Decision', 'Removal reason',
                      'Removal note (optional)'):
            self.assertRegex(html, r'<label[^>]*>\s*%s\s*</label>'
                             % re.escape(label))
        self.assertIn('Dismiss reports', html)
        self.assertIn('Remove post', html)
        self.assertIn('Warn author', html)
        self.assertIn('maxlength="300"', html)
        self.assertEqual(row_text(html, 'decision-note-length'), '0')
        self.assertIn('Record decision', button_labels(html))
        self.assert_no_reporters(html)

    def test_dismiss_closes_the_reports_and_keeps_the_post(self):
        response = self.decide('mona', self.post_id, action='dismiss')
        self.assert_recorded(response)
        self.assertEqual(self.report_statuses(self.post_id),
                         ['dismissed', 'dismissed'])
        self.assertEqual(self.post_state(self.post_id), ('visible', False))
        self.assertEqual(self.decisions_on(self.post_id),
                         [('dismiss', None, None, 'mona')])
        self.assertEqual(self.notice_kinds('alice'), [])
        self.assertEqual(self.notice_kinds(REPORTERS[0]),
                         ['report_dismissed'])

    def test_remove_hides_the_post_and_tells_the_author(self):
        response = self.decide('mona', self.post_id, action='remove',
                               reason='harassment',
                               note='  Cleaned up by hand  ')
        self.assert_recorded(response)
        self.assertEqual(self.report_statuses(self.post_id),
                         ['actioned', 'actioned'])
        self.assertEqual(self.post_state(self.post_id), ('removed', True))
        self.assertEqual(
            self.decisions_on(self.post_id),
            [('remove', 'harassment', 'Cleaned up by hand', 'mona')])
        self.assertEqual(self.notice_kinds('alice'), ['post_removed'])

    def test_remove_without_a_reason_is_said_on_the_page_not_a_500(self):
        response = self.decide('mona', self.post_id, action='remove',
                               reason='', note='')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, self.url)
        html = response.get_data(as_text=True)
        self.assertIn('Pick a reason for the removal.', html)
        self.assertNotIn('Decision recorded.', html)
        self.assert_no_reporters(html)
        self.assertEqual(self.report_statuses(self.post_id),
                         ['open', 'open'])
        self.assertEqual(self.post_state(self.post_id), ('visible', False))
        self.assertEqual(self.decisions_on(self.post_id), [])

    def test_warn_keeps_the_post_and_warns_the_author(self):
        response = self.decide('milo', self.post_id, action='warn')
        self.assert_recorded(response)
        self.assertEqual(self.report_statuses(self.post_id),
                         ['actioned', 'actioned'])
        self.assertEqual(self.post_state(self.post_id), ('visible', False))
        self.assertEqual(self.notice_kinds('alice'), ['user_warned'])
        self.assertEqual(self.decisions_on(self.post_id),
                         [('warn', None, None, 'milo')])

    def test_an_admin_can_decide_too(self):
        response = self.decide('ada', self.post_id, action='dismiss')
        self.assert_recorded(response)
        self.assertEqual(self.decisions_on(self.post_id),
                         [('dismiss', None, None, 'ada')])

    def test_a_second_decision_is_a_409_message_on_the_page(self):
        self.assert_recorded(
            self.decide('mona', self.post_id, action='dismiss'))
        response = self.decide('milo', self.post_id, action='remove',
                               reason='spam')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request.path, self.url)
        html = response.get_data(as_text=True)
        self.assertIn(NO_OPEN_REPORTS, html)
        self.assertEqual(len(self.decisions_on(self.post_id)), 1)
        self.assertEqual(self.post_state(self.post_id), ('visible', False))

    def test_a_bad_action_or_a_long_note_is_said_on_the_page(self):
        for data, message in (
                ({'action': 'ban'}, 'Pick a decision.'),
                ({'action': 'remove', 'reason': 'spam', 'note': 'x' * 301},
                 'The note can be at most 300 characters.')):
            with self.subTest(data=data):
                response = self.decide('mona', self.post_id, **data)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.request.path, self.url)
                self.assertIn(message, response.get_data(as_text=True))
        self.assertEqual(self.decisions_on(self.post_id), [])

    def test_a_decision_on_ones_own_post_is_403(self):
        own = self.make_post('mona', 'reported post by mona')
        self.make_report(own, REPORTERS[2], 'spam')
        client = self.client_of('mona')
        self.assertEqual(
            client.get('/moderation/post/%d' % own).status_code, 403)
        response = client.post('/moderation/post/%d' % own,
                               data={'action': 'dismiss'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.report_statuses(own), ['open'])
        self.assertEqual(self.decisions_on(own), [])

    def test_an_escalated_post_is_for_admins_only(self):
        self.escalate(self.post_id)
        client = self.client_of('mona')
        self.assertEqual(client.get(self.url).status_code, 403)
        response = client.post(self.url, data={'action': 'dismiss'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.report_statuses(self.post_id),
                         ['open', 'open'])
        self.get_html('ada', self.url)
        self.assert_recorded(
            self.decide('ada', self.post_id, action='dismiss'))

    def test_a_post_with_no_open_reports_offers_no_form(self):
        quiet = self.make_post('cora', 'quiet post by cora')
        html = self.get_html('mona', '/moderation/post/%d' % quiet)
        self.assertEqual(row_text(html, 'no-open-reports'),
                         'This post has no open reports.')
        self.assertNotIn('Record decision', button_labels(html))


class AppealCase(ModerationWebCase):
    def setUp(self):
        super().setUp()
        self.post_id, self.appeal_id = self.make_appeal('alice')
        self.url = '/moderation/appeal/%d' % self.appeal_id

    def test_the_page_shows_the_post_the_removal_and_the_appeal(self):
        html = self.get_html('mona', self.url)
        self.assertRegex(html, r'<h1>\s*Appeal review\s*</h1>')
        self.assertIn('removed post by alice', html)
        self.assertEqual(row_text(html, 'appeal-removal-reason'), 'Spam')
        self.assertEqual(row_text(html, 'appeal-removal-note'),
                         'REMOVAL-NOTE')
        self.assertEqual(row_text(html, 'appeal-note'), 'APPEAL-NOTE')
        labels = button_labels(html)
        self.assertIn('Restore post', labels)
        self.assertIn('Uphold removal', labels)
        self.assert_no_reporters(html)

    def test_restore_shows_the_post_again_and_tells_the_author(self):
        response = self.rule_on_appeal('mona', self.appeal_id,
                                       outcome='restore')
        self.assertEqual(response.request.path, QUEUE)
        html = response.get_data(as_text=True)
        self.assertIn('Appeal decided.', html)
        self.assert_no_reporters(html)
        self.assertEqual(self.appeal_status(self.appeal_id), 'restored')
        self.assertEqual(self.post_state(self.post_id), ('restored', False))
        self.assertIn('post_restored', self.notice_kinds('alice'))

    def test_uphold_keeps_the_post_removed_and_the_decision_final(self):
        response = self.rule_on_appeal('ada', self.appeal_id,
                                       outcome='uphold')
        self.assertEqual(response.request.path, QUEUE)
        self.assertIn('Appeal decided.', response.get_data(as_text=True))
        self.assertEqual(self.appeal_status(self.appeal_id), 'upheld')
        self.assertEqual(self.post_state(self.post_id), ('removed', True))
        self.assertIn('appeal_upheld', self.notice_kinds('alice'))

        html = self.get_html('mona', self.url)
        self.assertNotIn('Uphold removal', button_labels(html))
        self.assertNotIn('Restore post', button_labels(html))
        response = self.rule_on_appeal('mona', self.appeal_id,
                                       outcome='restore')
        self.assertEqual(response.request.path, self.url)
        self.assertIn(ALREADY_DECIDED, response.get_data(as_text=True))
        self.assertEqual(self.post_state(self.post_id), ('removed', True))

    def test_an_unknown_outcome_is_said_on_the_page(self):
        response = self.rule_on_appeal('mona', self.appeal_id,
                                       outcome='ignore')
        self.assertEqual(response.request.path, self.url)
        self.assertIn('Unknown outcome.', response.get_data(as_text=True))
        self.assertEqual(self.appeal_status(self.appeal_id), 'open')

    def test_the_moderator_who_removed_the_post_gets_403(self):
        client = self.client_of('milo')
        self.assertEqual(client.get(self.url).status_code, 403)
        response = client.post(self.url, data={'outcome': 'restore'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.appeal_status(self.appeal_id), 'open')
        self.assertEqual(self.post_state(self.post_id), ('removed', True))

    def test_a_moderator_who_is_the_appellant_gets_403(self):
        with self.app.app_context():
            self.add_user('moxie', is_moderator=True)
            db.session.commit()
        _, appeal_id = self.make_appeal('moxie')
        url = '/moderation/appeal/%d' % appeal_id
        client = self.client_of('moxie')
        self.assertEqual(client.get(url).status_code, 403)
        response = client.post(url, data={'outcome': 'restore'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.appeal_status(appeal_id), 'open')
        self.get_html('mona', url)

    def test_the_queue_lists_the_appeal_for_other_moderators_only(self):
        html = self.get_html('mona', QUEUE)
        self.assertIn('data-testid="appeal-row-%d"' % self.appeal_id, html)
        link = re.search(
            r'<a[^>]*href="([^"]*)"[^>]*data-testid="appeal-review-%d"[^>]*>'
            r'\s*Review appeal\s*</a>' % self.appeal_id, html)
        self.assertIsNotNone(link)
        self.assertEqual(link.group(1), self.url)
        self.assertIn('APPEAL-NOTE', html)
        self.assertNotIn('appeals-empty', html)
        self.assert_no_reporters(html)

        remover_html = self.get_html('milo', QUEUE)
        self.assertNotIn('data-testid="appeal-row-', remover_html)
        self.assertEqual(row_text(remover_html, 'appeals-empty'),
                         'No appeals to review.')


class NavCase(ModerationWebCase):
    def urls(self, username='pat'):
        with self.app.test_request_context():
            return {
                'home': url_for('main.index'),
                'explore': url_for('main.explore'),
                'messages': url_for('main.messages'),
                'bookmarks': url_for('main.bookmarks'),
                'profile': url_for('main.user', username=username),
                'logout': url_for('auth.logout'),
                'login': url_for('auth.login'),
                'transparency': url_for('main.transparency'),
                'moderation': url_for('main.moderation_queue'),
                'users': url_for('main.user_list'),
                'audit': url_for('main.audit_log'),
                'notifications': url_for('main.notices'),
                'events': url_for('main.events'),
                'trending': url_for('main.trending'),
                'articles': url_for('main.articles'),
                'agents': url_for('main.agents'),
                'practice': url_for('main.practice'),
                'settings': url_for('main.settings'),
                'message_reports': url_for('main.message_reports'),
                'ai_rubric': url_for('main.ai_rubric'),
                'ai_calibration': url_for('main.ai_calibration'),
                'live': url_for('main.live'),
                'creator': url_for('main.creator'),
                'brand': url_for('main.brand'),
                'creator_analytics': url_for('main.creator_analytics'),
                'lists': url_for('main.lists'),
                'list_reports': url_for('main.moderation_lists'),
            }

    def testids(self, html):
        """The navigation bar's links by testid. Only the <nav> element is
        read: the feed tabs on the home page use the same link markup but are
        not part of the bar, and a bar link is not left out for the name of
        its testid."""
        bar = NAVBAR.search(html)
        self.assertIsNotNone(bar, 'no navigation bar')
        return {testid: (text, href)
                for text, href, testid in nav_links(bar.group(0)) if testid}

    def test_the_feed_tabs_are_not_read_as_bar_links(self):
        html = self.get_html('pat', '/index')
        self.assertIn('data-testid="tab-for-you"', html)
        found = self.testids(html)
        self.assertNotIn('tab-for-you', found)
        self.assertNotIn('tab-lists', found)
        self.assertEqual(sorted(found), [
            'nav-agents', 'nav-articles', 'nav-brand', 'nav-creator',
            'nav-events', 'nav-lists', 'nav-live', 'nav-notifications',
            'nav-practice', 'nav-settings', 'nav-subscriptions',
            'nav-transparency', 'nav-trending'])

    def test_the_digest_link_is_for_an_admin_only(self):
        for name in ('pat', 'mona', 'alice'):
            with self.subTest(viewer=name):
                html = self.get_html(name, '/index')
                self.assertNotIn('nav-admin-digest', self.testids(html))
                self.assertNotIn('/admin/digest', html)
        signed_out = self.app.test_client().get('/auth/login').get_data(
            as_text=True)
        self.assertNotIn('/admin/digest', signed_out)
        self.assertIn('nav-admin-digest',
                      self.testids(self.get_html('ada', '/index')))

    def test_signed_out_visitors_see_transparency_only(self):
        html = self.app.test_client().get('/auth/login').get_data(
            as_text=True)
        found = self.testids(html)
        self.assertEqual(sorted(found), ['nav-transparency'])
        self.assertEqual(found['nav-transparency'],
                         ('Transparency', self.urls()['transparency']))

    def test_a_plain_user_sees_the_signed_in_links(self):
        found = self.testids(self.get_html('pat', '/index'))
        self.assertEqual(sorted(found), [
            'nav-agents', 'nav-articles', 'nav-brand', 'nav-creator',
            'nav-events', 'nav-lists', 'nav-live', 'nav-notifications',
            'nav-practice', 'nav-settings', 'nav-subscriptions',
            'nav-transparency', 'nav-trending'])
        urls = self.urls()
        self.assertEqual(found['nav-notifications'],
                         ('Notifications', urls['notifications']))
        self.assertEqual(found['nav-transparency'],
                         ('Transparency', urls['transparency']))
        self.assertEqual(found['nav-events'], ('Events', urls['events']))
        self.assert_feed_and_creator_links(found, urls)

    def assert_feed_and_creator_links(self, found, urls):
        for testid, label, key in (
                ('nav-trending', 'Trending', 'trending'),
                ('nav-articles', 'Articles', 'articles'),
                ('nav-agents', 'Agents', 'agents'),
                ('nav-practice', 'Practice', 'practice'),
                ('nav-live', 'Live', 'live'),
                ('nav-creator', 'Creator', 'creator'),
                ('nav-brand', 'Brand', 'brand'),
                ('nav-lists', 'Lists', 'lists'),
                ('nav-settings', 'Settings', 'settings')):
            self.assertEqual(found[testid], (label, urls[key]))

    def test_analytics_is_for_a_creator_only(self):
        with self.app.app_context():
            self.user('alice').is_creator = True
            db.session.commit()
        urls = self.urls()
        for name, shown in (('pat', False), ('mona', False), ('alice', True),
                            ('ada', False)):
            with self.subTest(viewer=name):
                found = self.testids(self.get_html(name, '/index'))
                self.assertEqual('nav-analytics' in found, shown)
                if shown:
                    self.assertEqual(
                        found['nav-analytics'],
                        ('Analytics', urls['creator_analytics']))

    def test_a_moderator_also_sees_moderation(self):
        found = self.testids(self.get_html('mona', '/index'))
        self.assertEqual(sorted(found), [
            'nav-agents', 'nav-articles', 'nav-brand', 'nav-creator',
            'nav-events', 'nav-list-reports', 'nav-lists', 'nav-live',
            'nav-moderation', 'nav-notifications', 'nav-practice',
            'nav-settings', 'nav-subscriptions', 'nav-transparency',
            'nav-trending'])
        urls = self.urls('mona')
        self.assertEqual(found['nav-moderation'],
                         ('Moderation', urls['moderation']))
        self.assertEqual(found['nav-list-reports'],
                         ('List reports', urls['list_reports']))
        self.assert_feed_and_creator_links(found, urls)

    def test_an_admin_sees_every_link(self):
        # Analytics is a creator's link: an admin who is not a creator has no
        # dashboard to open, so it is not among them.
        found = self.testids(self.get_html('ada', '/index'))
        self.assertEqual(sorted(found), [
            'nav-admin-brands', 'nav-admin-digest', 'nav-admin-tags',
            'nav-agents', 'nav-ai-calibration', 'nav-ai-rubric',
            'nav-articles', 'nav-audit', 'nav-brand', 'nav-creator',
            'nav-events', 'nav-list-reports', 'nav-lists', 'nav-live',
            'nav-message-reports', 'nav-moderation', 'nav-notifications',
            'nav-practice', 'nav-settings', 'nav-sponsor-review',
            'nav-subscriptions', 'nav-transparency', 'nav-trending',
            'nav-users'])
        urls = self.urls()
        self.assert_feed_and_creator_links(found, urls)
        self.assertEqual(found['nav-users'], ('Users', urls['users']))
        self.assertEqual(found['nav-audit'], ('Audit log', urls['audit']))
        self.assertEqual(found['nav-admin-digest'],
                         ('Digest', '/admin/digest'))
        self.assertEqual(found['nav-message-reports'],
                         ('Message reports', urls['message_reports']))
        self.assertEqual(found['nav-ai-rubric'],
                         ('AI rubric', urls['ai_rubric']))
        self.assertEqual(found['nav-ai-calibration'],
                         ('Calibration', urls['ai_calibration']))

    def test_the_badge_counts_unread_notices_and_hides_at_zero(self):
        html = self.get_html('pat', '/index')
        self.assertNotIn('nav-notice-count', html)
        with self.app.app_context():
            pat = self.user('pat')
            Notice.send(pat, 'report_actioned')
            Notice.send(pat, 'report_dismissed')
            Notice.send(pat, 'user_warned')
            read = Notice.send(pat, 'post_restored')
            read.read_at = utcnow()
            db.session.commit()
        html = self.get_html('pat', '/index')
        self.assertEqual(row_text(html, 'nav-notice-count'), '3')
        self.assertEqual(self.testids(html)['nav-notifications'][0],
                         'Notifications 3')
        self.assertNotIn('nav-notice-count', self.get_html('mona', '/index'))

    def test_the_existing_links_and_their_order_are_unchanged(self):
        for name in ('pat', 'mona', 'ada'):
            with self.subTest(viewer=name):
                urls = self.urls(name)
                expected = [
                    ('Home', urls['home']), ('Explore', urls['explore']),
                    ('Messages', urls['messages']),
                    ('Bookmarks', urls['bookmarks']),
                    ('Profile', urls['profile']), ('Logout', urls['logout'])]
                labels = [label for label, _ in expected]
                links = [(text.split()[0], href) for text, href, _
                         in nav_links(self.get_html(name, '/index'))]
                self.assertEqual(
                    [link for link in links if link[0] in labels], expected)
        html = self.app.test_client().get('/auth/login').get_data(
            as_text=True)
        login = [(text, href) for text, href, _ in nav_links(html)
                 if text == 'Login']
        self.assertEqual(login, [('Login', self.urls()['login'])])


class ReporterPrivacyCase(ModerationWebCase):
    def test_no_page_or_flash_names_a_reporter(self):
        post_id = self.make_post('alice', 'reported post by alice')
        self.make_report(post_id, REPORTERS[0], 'spam', 'a reason to act')
        self.make_report(post_id, REPORTERS[1], 'other', 'another reason')
        _, appeal_id = self.make_appeal('bella')
        pages = [QUEUE, '/moderation/post/%d' % post_id,
                 '/moderation/appeal/%d' % appeal_id]
        for name in ('mona', 'ada'):
            for url in pages:
                with self.subTest(viewer=name, page=url):
                    self.assert_no_reporters(self.get_html(name, url))
        flashes = [
            self.decide('mona', post_id, action='remove', reason=''),
            self.decide('mona', post_id, action='warn'),
            self.decide('mona', post_id, action='dismiss'),
            self.rule_on_appeal('mona', appeal_id, outcome='restore'),
            self.rule_on_appeal('mona', appeal_id, outcome='restore'),
        ]
        for response in flashes:
            self.assert_no_reporters(response.get_data(as_text=True))
        self.assertIn(NO_OPEN_REPORTS, flashes[2].get_data(as_text=True))
        self.assertIn(ALREADY_DECIDED, flashes[4].get_data(as_text=True))


if __name__ == '__main__':
    unittest.main(verbosity=2)
