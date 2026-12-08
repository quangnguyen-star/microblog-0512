#!/usr/bin/env python
from datetime import datetime, timedelta
import json
import re
import unittest
import sqlalchemy as sa
from app import create_app, db
from app.models import AuditLog, Post, User
from app.moderation.rules import AUDIT_ACTIONS
from config import Config

PER_PAGE = Config.POSTS_PER_PAGE


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


def audit_row_ids(html):
    return [int(found) for found in
            re.findall(r'data-testid="audit-row-(\d+)"', html)]


def user_row_ids(html):
    return [int(found) for found in
            re.findall(r'data-testid="user-row-(\d+)"', html)]


class ModerationAdminCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            self.add_user('alice')
            self.add_user('bob')
            self.add_user('mod', is_moderator=True)
            self.add_user('carol', is_admin=True)
            db.session.commit()
            self.ids = {user.username: user.id
                        for user in db.session.scalars(sa.select(User))}
        self.anon_client = self.app.test_client()
        self.alice_client = self.sign_in('alice')
        self.mod_client = self.sign_in('mod')
        self.carol_client = self.sign_in('carol')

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

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def get_html(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def user_of(self, username):
        return db.session.scalar(
            sa.select(User).where(User.username == username))

    def is_moderator(self, username):
        with self.app.app_context():
            return self.user_of(username).is_moderator

    def audit_actions(self):
        with self.app.app_context():
            return [log.action for log in db.session.scalars(
                sa.select(AuditLog).order_by(AuditLog.id))]

    def seed_audit(self, actor, action, created_at, post=None, target=None,
                   **detail):
        with self.app.app_context():
            entry = AuditLog.record(
                self.user_of(actor) if actor else None, action, post=post,
                target=target, **detail)
            entry.created_at = created_at
            db.session.commit()
            return entry.id


class UserListCase(ModerationAdminCase):
    def test_admin_sees_badges_and_the_right_buttons(self):
        html = self.get_html(self.carol_client, '/users')
        self.assertIn('<h1>Users</h1>', html)
        ids = self.ids
        self.assertCountEqual(
            user_row_ids(html), [ids[name] for name in
                                 ('alice', 'bob', 'mod', 'carol')])
        self.assertIn('data-testid="badge-admin-%d"' % ids['carol'], html)
        self.assertIn('data-testid="badge-moderator-%d"' % ids['mod'], html)
        self.assertNotIn('badge-admin-%d"' % ids['alice'], html)
        self.assertNotIn('badge-moderator-%d"' % ids['alice'], html)
        self.assertNotIn('badge-moderator-%d"' % ids['carol'], html)
        for name in ('alice', 'bob'):
            self.assertIn('data-testid="make-moderator-%d"' % ids[name], html)
            self.assertNotIn('remove-moderator-%d"' % ids[name], html)
        self.assertIn('data-testid="remove-moderator-%d"' % ids['mod'], html)
        self.assertNotIn('make-moderator-%d"' % ids['mod'], html)
        self.assertNotIn('make-moderator-%d"' % ids['carol'], html)
        self.assertNotIn('remove-moderator-%d"' % ids['carol'], html)
        self.assertRegex(
            html, r'data-testid="badge-admin-\d+">Admin</span>')
        self.assertRegex(
            html, r'data-testid="badge-moderator-\d+">Moderator</span>')
        self.assertRegex(html, r'>Make moderator</button>')
        self.assertRegex(html, r'>Remove moderator</button>')

    def test_the_list_is_sorted_and_paged(self):
        with self.app.app_context():
            for index in range(PER_PAGE):
                self.add_user('user%02d' % index)
            db.session.commit()
            total = db.session.scalar(sa.select(sa.func.count(User.id)))
            ordered = [user.id for user in db.session.scalars(
                sa.select(User).order_by(User.username))]
        self.assertGreater(total, PER_PAGE)
        first = self.get_html(self.carol_client, '/users')
        second = self.get_html(self.carol_client, '/users?page=2')
        self.assertEqual(user_row_ids(first), ordered[:PER_PAGE])
        self.assertEqual(user_row_ids(second), ordered[PER_PAGE:])
        self.assertIn('href="/users?page=2"', first)
        self.assertIn('href="/users?page=1"', second)

    def test_a_page_past_the_end_goes_to_the_last_page(self):
        response = self.carol_client.get('/users?page=99')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('page=1'))

    def test_non_admins_get_403_and_anonymous_is_sent_to_login(self):
        for client in (self.alice_client, self.mod_client):
            self.assertEqual(client.get('/users').status_code, 403)
        response = self.anon_client.get('/users')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])


class ModeratorRoleCase(ModerationAdminCase):
    def grant(self, client, username):
        return client.post('/user/%s/make_moderator' % username)

    def revoke(self, client, username):
        return client.post('/user/%s/remove_moderator' % username)

    def test_grant_sets_the_role_and_writes_one_audit_row(self):
        response = self.grant(self.carol_client, 'bob')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/users'))
        self.assertTrue(self.is_moderator('bob'))
        with self.app.app_context():
            logs = db.session.scalars(sa.select(AuditLog)).all()
            self.assertEqual(len(logs), 1)
            log = logs[0]
            self.assertEqual(log.action, 'moderator_granted')
            self.assertEqual(log.actor.username, 'carol')
            self.assertEqual(log.target_type, 'user')
            self.assertEqual(log.target_id, self.ids['bob'])
            self.assertEqual(json.loads(log.detail_json),
                             {'username': 'bob'})

    def test_grant_flashes_and_the_list_shows_the_new_badge(self):
        response = self.grant(self.carol_client, 'bob')
        html = self.get_html(self.carol_client, response.headers['Location'])
        self.assertIn('bob is now a moderator.', html)
        self.assertIn('data-testid="badge-moderator-%d"' % self.ids['bob'],
                      html)
        self.assertIn('data-testid="remove-moderator-%d"' % self.ids['bob'],
                      html)

    def test_revoke_clears_the_role_and_writes_one_audit_row(self):
        response = self.revoke(self.carol_client, 'mod')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/users'))
        self.assertFalse(self.is_moderator('mod'))
        self.assertEqual(self.audit_actions(), ['moderator_revoked'])
        with self.app.app_context():
            log = db.session.scalar(sa.select(AuditLog))
            self.assertEqual(log.actor.username, 'carol')
            self.assertEqual(log.target_id, self.ids['mod'])
            self.assertEqual(json.loads(log.detail_json),
                             {'username': 'mod'})
        html = self.get_html(self.carol_client, '/users')
        self.assertIn('mod is no longer a moderator.', html)
        self.assertNotIn('badge-moderator-%d"' % self.ids['mod'], html)

    def test_grant_and_revoke_are_idempotent(self):
        self.grant(self.carol_client, 'bob')
        self.grant(self.carol_client, 'bob')
        self.grant(self.carol_client, 'mod')
        self.assertTrue(self.is_moderator('bob'))
        self.assertTrue(self.is_moderator('mod'))
        self.assertEqual(self.audit_actions(), ['moderator_granted'])
        self.revoke(self.carol_client, 'bob')
        self.revoke(self.carol_client, 'bob')
        self.revoke(self.carol_client, 'alice')
        self.assertFalse(self.is_moderator('bob'))
        self.assertFalse(self.is_moderator('alice'))
        self.assertEqual(self.audit_actions(),
                         ['moderator_granted', 'moderator_revoked'])

    def test_an_unknown_user_is_a_404(self):
        self.assertEqual(self.grant(self.carol_client, 'nobody').status_code,
                         404)
        self.assertEqual(self.revoke(self.carol_client, 'nobody').status_code,
                         404)
        self.assertEqual(self.audit_actions(), [])

    def test_non_admins_get_403_and_change_nothing(self):
        for client in (self.alice_client, self.mod_client):
            self.assertEqual(self.grant(client, 'bob').status_code, 403)
            self.assertEqual(self.revoke(client, 'mod').status_code, 403)
        self.assertFalse(self.is_moderator('bob'))
        self.assertTrue(self.is_moderator('mod'))
        self.assertEqual(self.audit_actions(), [])

    def test_anonymous_is_sent_to_login_and_changes_nothing(self):
        for response in (self.grant(self.anon_client, 'bob'),
                         self.revoke(self.anon_client, 'mod')):
            self.assertEqual(response.status_code, 302)
            self.assertIn('/auth/login', response.headers['Location'])
        self.assertFalse(self.is_moderator('bob'))
        self.assertTrue(self.is_moderator('mod'))
        self.assertEqual(self.audit_actions(), [])

    def test_the_role_routes_only_answer_post(self):
        for url in ('/user/bob/make_moderator', '/user/mod/remove_moderator'):
            self.assertEqual(self.carol_client.get(url).status_code, 405)

    def test_a_failed_form_changes_nothing(self):
        self.app.config['WTF_CSRF_ENABLED'] = True
        response = self.grant(self.carol_client, 'bob')
        self.assertEqual(response.status_code, 400)
        html = response.get_data(as_text=True)
        self.assertIn('data-testid="csrf-error"', html)
        self.assertIn('The form has expired. Reload the page and try again.',
                      html)
        self.assertFalse(self.is_moderator('bob'))
        self.assertEqual(self.audit_actions(), [])


class AuditLogCase(ModerationAdminCase):
    def setUp(self):
        super().setUp()
        self.day = datetime(2026, 3, 2, 9, 30)

    def test_the_page_has_the_heading_and_the_filter_form(self):
        html = self.get_html(self.carol_client, '/audit')
        self.assertIn('<h1>Audit log</h1>', html)
        for field, label in (('moderator', 'Moderator'), ('action', 'Action'),
                             ('from', 'From'), ('to', 'To')):
            self.assertRegex(
                html, r'<label[^>]*for="audit-%s">%s</label>' % (field, label))
        self.assertIn('<input class="form-control" type="date" '
                      'id="audit-from" name="from"', html)
        self.assertIn('<input class="form-control" type="date" '
                      'id="audit-to" name="to"', html)
        self.assertIn('<option value="">All actions</option>', html)
        for action in AUDIT_ACTIONS:
            self.assertIn('<option value="%s">' % action, html)
        self.assertRegex(html, r'<button[^>]*>Filter</button>')
        self.assertIn('The audit log is empty.', html)

    def test_non_admins_get_403_and_anonymous_is_sent_to_login(self):
        for client in (self.alice_client, self.mod_client):
            self.assertEqual(client.get('/audit').status_code, 403)
        response = self.anon_client.get('/audit')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_rows_are_newest_first_with_every_column(self):
        with self.app.app_context():
            post = Post(body='reported post', author=self.user_of('alice'))
            db.session.add(post)
            db.session.commit()
            post_id = post.id
        with self.app.app_context():
            target = self.user_of('bob')
            post = db.session.get(Post, post_id)
            entry = AuditLog.record(self.user_of('mod'), 'decision_warn',
                                    post=post, target=target, reason='spam')
            entry.created_at = self.day + timedelta(hours=2)
            db.session.commit()
            warn_id = entry.id
        old_id = self.seed_audit('alice', 'report_filed', self.day,
                                 note='first')
        system_id = self.seed_audit(None, 'post_auto_hidden',
                                    self.day + timedelta(hours=1))
        html = self.get_html(self.carol_client, '/audit')
        self.assertEqual(audit_row_ids(html), [warn_id, system_id, old_id])
        warn_row = re.search(
            r'<tr data-testid="audit-row-%d">(.*?)</tr>' % warn_id, html,
            re.S).group(1)
        for text in ('2026-03-02 11:30:00', 'mod', 'decision_warn',
                     str(post_id), 'user %d' % self.ids['bob'],
                     'reason: spam'):
            self.assertIn(text, warn_row)
        system_row = re.search(
            r'<tr data-testid="audit-row-%d">(.*?)</tr>' % system_id, html,
            re.S).group(1)
        self.assertIn('System', system_row)

    def test_the_reporter_appears_only_as_the_actor_of_report_filed(self):
        self.seed_audit('alice', 'report_filed', self.day, reason='spam')
        html = self.get_html(self.carol_client, '/audit')
        self.assertRegex(
            html, r'<td>alice</td>\s*<td>report_filed</td>')

    def test_rows_are_paged_with_the_newest_on_the_first_page(self):
        ids = [self.seed_audit('mod', 'report_filed',
                               self.day + timedelta(minutes=index))
               for index in range(PER_PAGE + 5)]
        newest_first = list(reversed(ids))
        first = self.get_html(self.carol_client, '/audit')
        second = self.get_html(self.carol_client, '/audit?page=2')
        self.assertEqual(audit_row_ids(first), newest_first[:PER_PAGE])
        self.assertEqual(audit_row_ids(second), newest_first[PER_PAGE:])
        self.assertIn('href="/audit?page=2"', first)
        self.assertIn('href="/audit?page=1"', second)

    def test_paging_keeps_the_filters_and_a_late_page_lands_on_the_last(self):
        for index in range(PER_PAGE + 5):
            self.seed_audit('mod', 'report_filed',
                            self.day + timedelta(minutes=index))
        self.seed_audit('bob', 'report_filed', self.day)
        html = self.get_html(self.carol_client, '/audit?moderator=mod')
        links = re.findall(r'href="(/audit\?[^"]*page=2[^"]*)"', html)
        self.assertEqual(len(links), 1)
        self.assertIn('moderator=mod', links[0])
        response = self.carol_client.get('/audit?moderator=mod&page=9')
        self.assertEqual(response.status_code, 302)
        location = response.headers['Location']
        self.assertIn('moderator=mod', location)
        self.assertIn('page=2', location)

    def test_each_filter_works_alone(self):
        by_mod = self.seed_audit('mod', 'decision_remove', self.day)
        by_bob = self.seed_audit('bob', 'report_filed',
                                 self.day + timedelta(days=1))
        by_system = self.seed_audit(None, 'post_auto_hidden',
                                    self.day + timedelta(days=2))
        cases = (
            ('moderator=mod', [by_mod]),
            ('moderator=bob', [by_bob]),
            ('moderator=mo', []),
            ('moderator=MOD', []),
            ('moderator=nobody', []),
            ('action=report_filed', [by_bob]),
            ('action=post_auto_hidden', [by_system]),
            ('action=moderator_granted', []),
            ('from=2026-03-03', [by_system, by_bob]),
            ('to=2026-03-03', [by_bob, by_mod]),
        )
        for query, expected in cases:
            with self.subTest(query=query):
                html = self.get_html(self.carol_client, '/audit?' + query)
                self.assertEqual(audit_row_ids(html), expected)

    def test_filters_combine(self):
        wanted = self.seed_audit('mod', 'decision_remove', self.day)
        self.seed_audit('mod', 'decision_dismiss', self.day)
        self.seed_audit('bob', 'decision_remove', self.day)
        self.seed_audit('mod', 'decision_remove', self.day + timedelta(days=5))
        html = self.get_html(
            self.carol_client,
            '/audit?moderator=mod&action=decision_remove'
            '&from=2026-03-01&to=2026-03-02')
        self.assertEqual(audit_row_ids(html), [wanted])
        self.assertIn('<option value="decision_remove" selected>', html)
        self.assertIn('value="2026-03-01"', html)
        self.assertIn('value="2026-03-02"', html)

    def test_the_date_range_is_inclusive_at_both_ends(self):
        before = self.seed_audit('mod', 'report_filed',
                                 datetime(2026, 3, 1, 23, 59, 59))
        first = self.seed_audit('mod', 'report_filed',
                                datetime(2026, 3, 2, 0, 0, 0))
        last = self.seed_audit('mod', 'report_filed',
                               datetime(2026, 3, 3, 23, 59, 59, 999999))
        after = self.seed_audit('mod', 'report_filed',
                                datetime(2026, 3, 4, 0, 0, 0))
        html = self.get_html(self.carol_client,
                             '/audit?from=2026-03-02&to=2026-03-03')
        self.assertEqual(audit_row_ids(html), [last, first])
        html = self.get_html(self.carol_client,
                             '/audit?from=2026-03-02&to=2026-03-02')
        self.assertEqual(audit_row_ids(html), [first])
        html = self.get_html(self.carol_client, '/audit?to=2026-03-01')
        self.assertEqual(audit_row_ids(html), [before])
        html = self.get_html(self.carol_client, '/audit?from=2026-03-04')
        self.assertEqual(audit_row_ids(html), [after])
        html = self.get_html(self.carol_client,
                             '/audit?from=2026-03-04&to=2026-03-02')
        self.assertEqual(audit_row_ids(html), [])
        self.assertIn('No audit entries match.', html)

    def test_unusable_filter_values_are_ignored(self):
        ids = [self.seed_audit('mod', 'report_filed',
                               self.day + timedelta(days=index))
               for index in range(3)]
        everything = list(reversed(ids))
        for query in ('action=nonsense', 'action=', 'moderator=', 'from=soon',
                      'to=2026-13-45', 'from=2026-3-2', 'to=20260302',
                      'from=0000-01-01&to=9999-12-31', 'to=9999-12-31'):
            with self.subTest(query=query):
                html = self.get_html(self.carol_client, '/audit?' + query)
                self.assertEqual(audit_row_ids(html), everything)

    def test_nothing_under_audit_can_change_the_log(self):
        entry_id = self.seed_audit('mod', 'report_filed', self.day)
        for url in ('/audit', '/audit/%d' % entry_id):
            for client in (self.carol_client, self.alice_client,
                           self.anon_client):
                response = client.post(url, data={'action': 'report_filed'})
                self.assertIn(response.status_code, (302, 403, 404, 405))
                self.assertFalse(200 <= response.status_code < 300)
                for method in ('put', 'patch', 'delete'):
                    response = getattr(client, method)(url)
                    self.assertFalse(200 <= response.status_code < 300)
        self.assertEqual(self.carol_client.post('/audit').status_code, 405)
        self.assertEqual(self.audit_actions(), ['report_filed'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
