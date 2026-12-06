#!/usr/bin/env python
from datetime import datetime, timedelta
import unittest
import sqlalchemy as sa
from app import create_app, db
from app.models import Appeal, Decision, Post, Report, User
from app.moderation import utcnow
from app.moderation.rules import (
    APPEAL_NOTE_MAX, APPEAL_WINDOW_DAYS, REPORT_NOTE_MAX, TARGET_HOURS)
from config import Config

NOT_OBJECTS = [{'json': ['spam']}, {'json': 'spam'}, {'json': 5},
               {'data': 'reason=spam'}, {}]
UNKNOWN_IDS = (999999, 0, 2 ** 63)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class ModerationApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        self.ids = {}
        self.tokens = {}
        self.seen = []
        self.reporter_count = 0
        with self.app.app_context():
            db.create_all()
            people = [('author', {}), ('other', {}),
                      ('moderator', {'is_moderator': True}),
                      ('second', {'is_moderator': True}),
                      ('admin', {'is_admin': True})]
            for name, flags in people:
                db.session.add(User(username=name,
                                    email=f'{name}@example.com', **flags))
            db.session.commit()
            for user in db.session.scalars(sa.select(User)):
                self.ids[user.username] = user.id
                self.tokens[user.username] = user.get_token()
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def send(self, method, url, user=None, **kwargs):
        headers = {}
        if user is not None:
            headers['Authorization'] = f'Bearer {self.tokens[user]}'
        response = getattr(self.client, method)(url, headers=headers,
                                                **kwargs)
        self.seen.append(response.get_data(as_text=True))
        return response

    def report(self, post_id, user, **body):
        return self.send('post', f'/api/posts/{post_id}/report', user,
                         json=body)

    def decide(self, post_id, user, **body):
        return self.send('post', f'/api/moderation/posts/{post_id}/decision',
                         user, json=body)

    def appeal(self, post_id, user, **body):
        return self.send('post', f'/api/posts/{post_id}/appeal', user,
                         json=body)

    def decide_appeal(self, appeal_id, user, **body):
        return self.send(
            'post', f'/api/moderation/appeals/{appeal_id}/decision', user,
            json=body)

    def add_reporter(self):
        """Add a user inside the active app context; returns the username."""
        self.reporter_count += 1
        name = f'snitch{self.reporter_count}'
        user = User(username=name, email=f'{name}@example.com')
        db.session.add(user)
        self.tokens[name] = user.get_token()
        db.session.commit()
        self.ids[name] = user.id
        return name

    def make_reporter(self):
        with self.app.app_context():
            return self.add_reporter()

    def make_post(self, author='author', **fields):
        with self.app.app_context():
            post = Post(body=f'post by {author}', user_id=self.ids[author],
                        **fields)
            db.session.add(post)
            db.session.commit()
            return post.id

    def plant_reports(self, post_id, count=1, hours_old=0, reason='spam',
                      **fields):
        with self.app.app_context():
            for _ in range(count):
                name = self.add_reporter()
                db.session.add(Report(
                    post_id=post_id, reporter_id=self.ids[name],
                    reason=reason,
                    created_at=utcnow() - timedelta(hours=hours_old),
                    **fields))
            db.session.commit()

    def plant_removed(self, author='author', remover='moderator',
                      reason='spam', note='clear spam', age=timedelta(0)):
        with self.app.app_context():
            post = Post(body='removed post', user_id=self.ids[author])
            db.session.add(post)
            db.session.commit()
            decision = Decision(
                post_id=post.id, moderator_id=self.ids[remover],
                action='remove', reason=reason, note=note,
                created_at=utcnow() - age)
            db.session.add(decision)
            db.session.commit()
            post.removal_decision_id = decision.id
            post.moderation_status = 'removed'
            post.hidden = True
            db.session.commit()
            return post.id

    def open_appeal(self, author='author', remover='moderator'):
        post_id = self.plant_removed(author=author, remover=remover)
        response = self.appeal(post_id, author, note='the removal was wrong')
        self.assertEqual(response.status_code, 201)
        return post_id, response.get_json()['id']

    def count(self, model, *conditions):
        with self.app.app_context():
            query = sa.select(sa.func.count()).select_from(model)
            if conditions:
                query = query.where(*conditions)
            return db.session.scalar(query)

    def post_state(self, post_id):
        with self.app.app_context():
            post = db.session.get(Post, post_id)
            return post.moderation_status, post.hidden

    def report_statuses(self, post_id):
        with self.app.app_context():
            return db.session.scalars(
                sa.select(Report.status).where(
                    Report.post_id == post_id).order_by(Report.id)).all()

    def appeal_status(self, appeal_id):
        with self.app.app_context():
            return db.session.get(Appeal, appeal_id).status

    def assert_error(self, response, status, error):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.get_json()['error'], error)

    def assert_aware(self, value):
        self.assertIsNotNone(datetime.fromisoformat(value).tzinfo)

    def test_no_token_is_401_on_every_endpoint(self):
        post_id = self.make_post()
        self.plant_reports(post_id)
        removed = self.plant_removed()
        endpoints = [
            ('post', f'/api/posts/{post_id}/report'),
            ('get', '/api/moderation/queue'),
            ('post', f'/api/moderation/posts/{post_id}/decision'),
            ('post', f'/api/posts/{removed}/appeal'),
            ('get', '/api/moderation/appeals'),
            ('post', '/api/moderation/appeals/1/decision'),
        ]
        for method, url in endpoints:
            response = self.send(method, url)
            self.assert_error(response, 401, 'Unauthorized')
            response = getattr(self.client, method)(
                url, headers={'Authorization': 'Bearer not-a-real-token'})
            self.assert_error(response, 401, 'Unauthorized')
        self.assertEqual(self.report_statuses(post_id), ['open'])
        self.assertEqual(self.count(Decision), 1)
        self.assertEqual(self.count(Appeal), 0)

    def test_report_files_an_open_report_and_answers_201(self):
        post_id = self.make_post()
        reporter = self.make_reporter()
        response = self.report(post_id, reporter, reason='harassment',
                               note='  keeps replying to me  ')
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertEqual(
            set(body),
            {'id', 'post_id', 'reason', 'note', 'status', 'created_at'})
        self.assertEqual(body['post_id'], post_id)
        self.assertEqual(body['reason'], 'harassment')
        self.assertEqual(body['note'], 'keeps replying to me')
        self.assertEqual(body['status'], 'open')
        self.assert_aware(body['created_at'])
        with self.app.app_context():
            report = db.session.get(Report, body['id'])
            self.assertEqual(report.reporter_id, self.ids[reporter])
            self.assertEqual(report.post_id, post_id)

    def test_report_note_is_optional_and_a_blank_one_is_none(self):
        for body in ({'reason': 'spam'}, {'reason': 'spam', 'note': '   '},
                     {'reason': 'spam', 'note': None}):
            post_id = self.make_post()
            response = self.report(post_id, self.make_reporter(), **body)
            self.assertEqual(response.status_code, 201)
            self.assertIsNone(response.get_json()['note'])

    def test_report_note_of_the_limit_is_accepted_and_one_over_is_400(self):
        post_id = self.make_post()
        reporter = self.make_reporter()
        response = self.report(post_id, reporter, reason='spam',
                               note='x' * (REPORT_NOTE_MAX + 1))
        self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.count(Report), 0)
        response = self.report(post_id, reporter, reason='spam',
                               note='x' * REPORT_NOTE_MAX)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(response.get_json()['note']), REPORT_NOTE_MAX)

    def test_report_with_a_bad_reason_or_note_is_400(self):
        post_id = self.make_post()
        reporter = self.make_reporter()
        bodies = [{}, {'reason': 'nonsense'}, {'reason': 5},
                  {'reason': None}, {'reason': ['spam']},
                  {'reason': 'spam', 'note': 5},
                  {'reason': 'spam', 'note': ['x']}]
        for body in bodies:
            self.assert_error(self.report(post_id, reporter, **body), 400,
                              'Bad Request')
        self.assertEqual(self.count(Report), 0)

    def test_report_with_a_body_that_is_not_an_object_is_400(self):
        post_id = self.make_post()
        reporter = self.make_reporter()
        for kwargs in NOT_OBJECTS:
            response = self.send('post', f'/api/posts/{post_id}/report',
                                 reporter, **kwargs)
            self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.count(Report), 0)

    def test_report_on_your_own_post_is_403(self):
        post_id = self.make_post('author')
        response = self.report(post_id, 'author', reason='spam')
        self.assert_error(response, 403, 'Forbidden')
        self.assertEqual(self.count(Report), 0)

    def test_report_on_a_missing_post_is_404(self):
        reporter = self.make_reporter()
        for post_id in UNKNOWN_IDS:
            response = self.report(post_id, reporter, reason='spam')
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.count(Report), 0)

    def test_report_on_a_post_that_is_not_reportable_is_404(self):
        reporter = self.make_reporter()
        posts = [self.make_post(hidden=True),
                 self.make_post(moderation_status='hidden_pending',
                                hidden=True),
                 self.plant_removed()]
        for post_id in posts:
            response = self.report(post_id, reporter, reason='spam')
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.count(Report), 0)

    def test_a_second_report_by_the_same_user_is_409(self):
        post_id = self.make_post()
        reporter = self.make_reporter()
        self.assertEqual(
            self.report(post_id, reporter, reason='spam').status_code, 201)
        response = self.report(post_id, reporter, reason='harassment')
        self.assert_error(response, 409, 'Conflict')
        self.assertEqual(self.count(Report), 1)

    def test_queue_is_403_for_a_user_who_cannot_moderate(self):
        self.plant_reports(self.make_post())
        for user in ('author', 'other', self.make_reporter()):
            response = self.send('get', '/api/moderation/queue', user)
            self.assert_error(response, 403, 'Forbidden')
            self.assertNotIn('items', response.get_json())

    def test_queue_is_empty_when_no_report_is_open(self):
        response = self.send('get', '/api/moderation/queue', 'moderator')
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body['items'], [])
        self.assertEqual(body['_meta'], {
            'page': 1, 'per_page': 10, 'total_pages': 0, 'total_items': 0})
        self.assertIsNone(body['_links']['next'])
        self.assertIsNone(body['_links']['prev'])

    def test_queue_item_has_the_listed_fields_and_no_reporter(self):
        post_id = self.make_post()
        self.plant_reports(post_id, reason='spam', hours_old=2)
        self.plant_reports(post_id, reason='spam', hours_old=1)
        self.plant_reports(post_id, reason='harassment', hours_old=3)
        response = self.send('get', '/api/moderation/queue', 'moderator')
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body['_meta'], {
            'page': 1, 'per_page': 10, 'total_pages': 1, 'total_items': 1})
        self.assertEqual(body['_links']['self'].split('?')[0],
                         '/api/moderation/queue')
        item, = body['items']
        self.assertEqual(set(item), {
            'post_id', 'body', 'author', 'moderation_status',
            'report_count', 'reasons', 'oldest_report_at', 'age_hours',
            'overdue', 'escalated', 'ai'})
        self.assertEqual(item['ai']['status'], 'not_scored')
        self.assertEqual(item['post_id'], post_id)
        self.assertEqual(item['body'], 'post by author')
        self.assertEqual(item['author'], {'id': self.ids['author'],
                                          'username': 'author'})
        self.assertEqual(item['moderation_status'], 'visible')
        self.assertEqual(item['report_count'], 3)
        self.assertEqual(item['reasons'], {'spam': 2, 'harassment': 1})
        self.assert_aware(item['oldest_report_at'])
        self.assertAlmostEqual(item['age_hours'], 3, delta=0.2)
        self.assertFalse(item['overdue'])
        self.assertFalse(item['escalated'])

    def test_queue_marks_a_report_older_than_the_target_overdue(self):
        post_id = self.make_post()
        self.plant_reports(post_id, hours_old=TARGET_HOURS + 2)
        response = self.send('get', '/api/moderation/queue', 'moderator')
        item, = response.get_json()['items']
        self.assertTrue(item['overdue'])
        self.assertFalse(item['escalated'])
        self.assertAlmostEqual(item['age_hours'], TARGET_HOURS + 2,
                               delta=0.2)

    def test_queue_shows_an_escalated_post_to_an_admin_only(self):
        post_id = self.make_post()
        self.plant_reports(post_id, escalated_at=utcnow())
        response = self.send('get', '/api/moderation/queue', 'moderator')
        self.assertEqual(response.get_json()['items'], [])
        response = self.send('get', '/api/moderation/queue', 'admin')
        item, = response.get_json()['items']
        self.assertEqual(item['post_id'], post_id)
        self.assertTrue(item['escalated'])

    def test_queue_leaves_out_the_viewers_own_posts(self):
        self.plant_reports(self.make_post('moderator'))
        theirs = self.make_post('author')
        self.plant_reports(theirs)
        response = self.send('get', '/api/moderation/queue', 'moderator')
        self.assertEqual(
            [item['post_id'] for item in response.get_json()['items']],
            [theirs])

    def test_queue_is_paged_by_hand_oldest_first(self):
        posts = [self.make_post() for _ in range(5)]
        for n, post_id in enumerate(posts):
            self.plant_reports(post_id, hours_old=5 - n)

        def page(query):
            response = self.send('get', f'/api/moderation/queue?{query}',
                                 'moderator')
            self.assertEqual(response.status_code, 200)
            return response.get_json()

        body = page('per_page=2')
        self.assertEqual([i['post_id'] for i in body['items']], posts[:2])
        self.assertEqual(body['_meta'], {
            'page': 1, 'per_page': 2, 'total_pages': 3, 'total_items': 5})
        self.assertIn('page=1', body['_links']['self'])
        self.assertIn('per_page=2', body['_links']['self'])
        self.assertIn('page=2', body['_links']['next'])
        self.assertIsNone(body['_links']['prev'])

        body = page('page=2&per_page=2')
        self.assertEqual([i['post_id'] for i in body['items']], posts[2:4])
        self.assertIn('page=3', body['_links']['next'])
        self.assertIn('page=1', body['_links']['prev'])

        body = page('page=3&per_page=2')
        self.assertEqual([i['post_id'] for i in body['items']], posts[4:])
        self.assertIsNone(body['_links']['next'])
        self.assertIn('page=2', body['_links']['prev'])

        self.assertEqual(page('page=4&per_page=2')['items'], [])
        self.assertEqual(len(page('')['items']), 5)

    def test_queue_page_size_defaults_to_10_and_is_clamped(self):
        for query, per_page in (('', 10), ('per_page=500', 100),
                                ('per_page=0', 1), ('per_page=-5', 1),
                                ('per_page=abc', 10)):
            response = self.send('get', f'/api/moderation/queue?{query}',
                                 'moderator')
            self.assertEqual(response.get_json()['_meta']['per_page'],
                             per_page, query)
        response = self.send('get', '/api/moderation/queue?page=0',
                             'moderator')
        self.assertEqual(response.get_json()['_meta']['page'], 1)

    def test_decision_is_403_for_a_user_who_cannot_moderate(self):
        post_id = self.make_post()
        self.plant_reports(post_id)
        for user in ('author', 'other', self.make_reporter()):
            for target in (post_id, 999999):
                response = self.decide(target, user, action='dismiss')
                self.assert_error(response, 403, 'Forbidden')
        self.assertEqual(self.report_statuses(post_id), ['open'])

    def test_remove_closes_every_open_report(self):
        post_id = self.make_post()
        self.plant_reports(post_id, count=3)
        response = self.decide(post_id, 'moderator', action='remove',
                               reason='spam', note='clear spam')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'post_id': post_id, 'action': 'remove',
            'post_status': 'removed', 'reports_closed': 3})
        self.assertEqual(self.report_statuses(post_id), ['actioned'] * 3)
        self.assertEqual(self.post_state(post_id), ('removed', True))
        queue = self.send('get', '/api/moderation/queue', 'moderator')
        self.assertEqual(queue.get_json()['items'], [])

    def test_dismiss_brings_back_a_post_the_threshold_hid(self):
        post_id = self.make_post(moderation_status='hidden_pending',
                                 hidden=True)
        self.plant_reports(post_id)
        response = self.decide(post_id, 'moderator', action='dismiss')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'post_id': post_id, 'action': 'dismiss',
            'post_status': 'visible', 'reports_closed': 1})
        self.assertEqual(self.report_statuses(post_id), ['dismissed'])
        self.assertEqual(self.post_state(post_id), ('visible', False))

    def test_warn_keeps_the_post_visible_and_closes_the_reports(self):
        post_id = self.make_post()
        self.plant_reports(post_id, count=2)
        response = self.decide(post_id, 'moderator', action='warn')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'post_id': post_id, 'action': 'warn',
            'post_status': 'visible', 'reports_closed': 2})
        self.assertEqual(self.report_statuses(post_id), ['actioned'] * 2)

    def test_an_admin_may_decide_too(self):
        post_id = self.make_post()
        self.plant_reports(post_id)
        response = self.decide(post_id, 'admin', action='dismiss')
        self.assertEqual(response.status_code, 200)

    def test_decision_with_bad_input_is_400_and_closes_nothing(self):
        post_id = self.make_post()
        self.plant_reports(post_id, count=2)
        bodies = [{}, {'action': 'nuke'}, {'action': 5},
                  {'action': 'remove'},
                  {'action': 'remove', 'reason': 'bogus'},
                  {'action': 'dismiss', 'note': 'x' * (REPORT_NOTE_MAX + 1)},
                  {'action': 'dismiss', 'note': 5}]
        for body in bodies:
            self.assert_error(self.decide(post_id, 'moderator', **body), 400,
                              'Bad Request')
        for kwargs in NOT_OBJECTS:
            response = self.send(
                'post', f'/api/moderation/posts/{post_id}/decision',
                'moderator', **kwargs)
            self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.report_statuses(post_id), ['open'] * 2)
        self.assertEqual(self.count(Decision), 0)

    def test_decision_on_your_own_post_is_403(self):
        post_id = self.make_post('moderator')
        self.plant_reports(post_id)
        response = self.decide(post_id, 'moderator', action='dismiss')
        self.assert_error(response, 403, 'Forbidden')
        self.assertEqual(self.report_statuses(post_id), ['open'])

    def test_decision_on_an_escalated_post_needs_an_admin(self):
        post_id = self.make_post()
        self.plant_reports(post_id, escalated_at=utcnow())
        response = self.decide(post_id, 'moderator', action='dismiss')
        self.assert_error(response, 403, 'Forbidden')
        self.assertEqual(self.report_statuses(post_id), ['open'])
        response = self.decide(post_id, 'admin', action='dismiss')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.report_statuses(post_id), ['dismissed'])

    def test_decision_on_a_missing_post_is_404(self):
        for post_id in UNKNOWN_IDS:
            response = self.decide(post_id, 'moderator', action='dismiss')
            self.assert_error(response, 404, 'Not Found')

    def test_decision_with_no_open_reports_is_409(self):
        post_id = self.make_post()
        response = self.decide(post_id, 'moderator', action='dismiss')
        self.assert_error(response, 409, 'Conflict')
        self.assertEqual(self.count(Decision), 0)

    def test_a_second_decision_on_the_same_reports_is_409(self):
        post_id = self.make_post()
        self.plant_reports(post_id)
        first = self.decide(post_id, 'moderator', action='dismiss')
        self.assertEqual(first.status_code, 200)
        second = self.decide(post_id, 'second', action='remove',
                             reason='spam')
        self.assert_error(second, 409, 'Conflict')
        self.assertEqual(self.count(Decision), 1)
        self.assertEqual(self.post_state(post_id), ('visible', False))

    def test_appeal_files_an_open_appeal_and_answers_201(self):
        post_id = self.plant_removed()
        response = self.appeal(post_id, 'author',
                               note='  it was a joke between friends  ')
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertEqual(set(body),
                         {'id', 'post_id', 'status', 'created_at'})
        self.assertEqual(body['post_id'], post_id)
        self.assertEqual(body['status'], 'open')
        self.assert_aware(body['created_at'])
        with self.app.app_context():
            appeal = db.session.get(Appeal, body['id'])
            self.assertEqual(appeal.note, 'it was a joke between friends')
            self.assertEqual(appeal.author_id, self.ids['author'])

    def test_appeal_with_an_empty_or_long_note_is_400(self):
        post_id = self.plant_removed()
        bodies = [{}, {'note': ''}, {'note': '   '}, {'note': None},
                  {'note': 'x' * (APPEAL_NOTE_MAX + 1)}, {'note': 5},
                  {'note': ['why']}]
        for body in bodies:
            self.assert_error(self.appeal(post_id, 'author', **body), 400,
                              'Bad Request')
        for kwargs in NOT_OBJECTS:
            response = self.send('post', f'/api/posts/{post_id}/appeal',
                                 'author', **kwargs)
            self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.count(Appeal), 0)
        response = self.appeal(post_id, 'author',
                               note='x' * APPEAL_NOTE_MAX)
        self.assertEqual(response.status_code, 201)

    def test_appeal_by_anyone_but_the_author_is_403(self):
        post_id = self.plant_removed()
        for user in ('other', 'moderator', 'admin'):
            response = self.appeal(post_id, user, note='not mine')
            self.assert_error(response, 403, 'Forbidden')
        self.assertEqual(self.count(Appeal), 0)

    def test_appeal_on_a_missing_post_is_404(self):
        for post_id in UNKNOWN_IDS:
            response = self.appeal(post_id, 'author', note='where is it')
            self.assert_error(response, 404, 'Not Found')

    def test_appeal_on_a_post_that_is_not_removed_is_409(self):
        posts = [self.make_post(),
                 self.make_post(moderation_status='hidden_pending',
                                hidden=True)]
        for post_id in posts:
            response = self.appeal(post_id, 'author', note='please')
            self.assert_error(response, 409, 'Conflict')
        self.assertEqual(self.count(Appeal), 0)

    def test_a_second_appeal_is_409(self):
        post_id = self.plant_removed()
        self.assertEqual(
            self.appeal(post_id, 'author', note='first').status_code, 201)
        response = self.appeal(post_id, 'author', note='again')
        self.assert_error(response, 409, 'Conflict')
        self.assertEqual(self.count(Appeal), 1)

    def test_appeal_after_the_window_is_409_and_inside_it_is_201(self):
        late = self.plant_removed(
            age=timedelta(days=APPEAL_WINDOW_DAYS, hours=1))
        response = self.appeal(late, 'author', note='too late')
        self.assert_error(response, 409, 'Conflict')
        self.assertEqual(self.count(Appeal), 0)
        in_time = self.plant_removed(
            age=timedelta(days=APPEAL_WINDOW_DAYS) - timedelta(hours=1))
        response = self.appeal(in_time, 'author', note='just in time')
        self.assertEqual(response.status_code, 201)

    def test_appeal_list_is_403_for_a_user_who_cannot_moderate(self):
        self.open_appeal()
        for user in ('author', 'other'):
            response = self.send('get', '/api/moderation/appeals', user)
            self.assert_error(response, 403, 'Forbidden')
            self.assertNotIn('items', response.get_json())

    def test_appeal_list_item_has_the_listed_fields(self):
        post_id = self.plant_removed(reason='harassment',
                                     note='targeted abuse')
        appeal_id = self.appeal(post_id, 'author',
                                note='I was quoting someone').get_json()['id']
        response = self.send('get', '/api/moderation/appeals', 'second')
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body['_meta'], {
            'page': 1, 'per_page': 10, 'total_pages': 1, 'total_items': 1})
        item, = body['items']
        self.assertEqual(set(item), {
            'id', 'post_id', 'body', 'note', 'created_at', 'removal_reason',
            'removal_note'})
        self.assert_aware(item['created_at'])
        item['created_at'] = None
        self.assertEqual(item, {
            'id': appeal_id, 'post_id': post_id, 'body': 'removed post',
            'note': 'I was quoting someone', 'created_at': None,
            'removal_reason': 'harassment', 'removal_note': 'targeted abuse'})

    def test_appeal_list_leaves_out_what_the_viewer_may_not_review(self):
        _, appeal_id = self.open_appeal(author='author', remover='moderator')
        _, own_appeal = self.open_appeal(author='second', remover='admin')

        def listed(user):
            response = self.send('get', '/api/moderation/appeals', user)
            self.assertEqual(response.status_code, 200)
            return [item['id'] for item in response.get_json()['items']]

        self.assertEqual(listed('moderator'), [own_appeal])
        self.assertEqual(listed('second'), [appeal_id])
        self.assertEqual(listed('admin'), [appeal_id])
        self.assertEqual(
            self.decide_appeal(appeal_id, 'second',
                               outcome='uphold').status_code, 200)
        self.assertEqual(listed('admin'), [])
        self.assertEqual(listed('moderator'), [own_appeal])

    def test_appeal_list_is_paged_oldest_first(self):
        appeal_ids = [self.open_appeal()[1] for _ in range(3)]
        response = self.send('get', '/api/moderation/appeals?per_page=2',
                             'second')
        body = response.get_json()
        self.assertEqual([i['id'] for i in body['items']], appeal_ids[:2])
        self.assertEqual(body['_meta'], {
            'page': 1, 'per_page': 2, 'total_pages': 2, 'total_items': 3})
        self.assertIn('page=2', body['_links']['next'])
        self.assertIsNone(body['_links']['prev'])
        response = self.send(
            'get', '/api/moderation/appeals?page=2&per_page=2', 'second')
        body = response.get_json()
        self.assertEqual([i['id'] for i in body['items']], appeal_ids[2:])
        self.assertIsNone(body['_links']['next'])

    def test_appeal_decision_restore_brings_the_post_back(self):
        post_id, appeal_id = self.open_appeal()
        response = self.decide_appeal(appeal_id, 'second', outcome='restore')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'id': appeal_id, 'status': 'restored',
            'post_status': 'restored'})
        self.assertEqual(self.post_state(post_id), ('restored', False))

    def test_appeal_decision_uphold_keeps_the_post_removed(self):
        post_id, appeal_id = self.open_appeal()
        response = self.decide_appeal(appeal_id, 'admin', outcome='uphold')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            'id': appeal_id, 'status': 'upheld', 'post_status': 'removed'})
        self.assertEqual(self.post_state(post_id), ('removed', True))

    def test_appeal_decision_with_a_bad_outcome_is_400(self):
        _, appeal_id = self.open_appeal()
        for body in ({}, {'outcome': None}, {'outcome': 'maybe'},
                     {'outcome': 5}, {'outcome': ['restore']}):
            self.assert_error(
                self.decide_appeal(appeal_id, 'second', **body), 400,
                'Bad Request')
        for kwargs in NOT_OBJECTS:
            response = self.send(
                'post', f'/api/moderation/appeals/{appeal_id}/decision',
                'second', **kwargs)
            self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.appeal_status(appeal_id), 'open')

    def test_appeal_decision_by_the_remover_is_403(self):
        post_id, appeal_id = self.open_appeal(remover='moderator')
        response = self.decide_appeal(appeal_id, 'moderator',
                                      outcome='restore')
        self.assert_error(response, 403, 'Forbidden')
        self.assertEqual(self.appeal_status(appeal_id), 'open')
        self.assertEqual(self.post_state(post_id), ('removed', True))

    def test_appeal_decision_by_the_appellant_is_403(self):
        post_id, appeal_id = self.open_appeal(author='second',
                                              remover='admin')
        response = self.decide_appeal(appeal_id, 'second', outcome='restore')
        self.assert_error(response, 403, 'Forbidden')
        self.assertEqual(self.appeal_status(appeal_id), 'open')
        self.assertEqual(self.post_state(post_id), ('removed', True))

    def test_appeal_decision_is_403_for_a_user_who_cannot_moderate(self):
        _, appeal_id = self.open_appeal()
        for user in ('author', 'other'):
            for target in (appeal_id, 999999):
                response = self.decide_appeal(target, user,
                                              outcome='restore')
                self.assert_error(response, 403, 'Forbidden')
        self.assertEqual(self.appeal_status(appeal_id), 'open')

    def test_appeal_decision_on_a_missing_appeal_is_404(self):
        for appeal_id in UNKNOWN_IDS:
            response = self.decide_appeal(appeal_id, 'second',
                                          outcome='restore')
            self.assert_error(response, 404, 'Not Found')

    def test_a_second_appeal_decision_is_409(self):
        post_id, appeal_id = self.open_appeal()
        first = self.decide_appeal(appeal_id, 'second', outcome='restore')
        self.assertEqual(first.status_code, 200)
        second = self.decide_appeal(appeal_id, 'admin', outcome='uphold')
        self.assert_error(second, 409, 'Conflict')
        self.assertEqual(self.appeal_status(appeal_id), 'restored')
        self.assertEqual(self.post_state(post_id), ('restored', False))

    def test_unhide_of_a_post_held_by_moderation_is_409(self):
        pending = self.make_post(moderation_status='hidden_pending',
                                 hidden=True)
        removed = self.plant_removed()
        for post_id, state in ((pending, 'hidden_pending'),
                               (removed, 'removed')):
            response = self.send('post', f'/api/posts/{post_id}/unhide',
                                 'admin')
            self.assert_error(response, 409, 'Conflict')
            self.assertIn('message', response.get_json())
            self.assertEqual(self.post_state(post_id), (state, True))

    def test_unhide_of_any_other_hidden_post_still_works(self):
        hidden = self.make_post(hidden=True)
        restored = self.make_post(moderation_status='restored', hidden=True)
        visible = self.make_post()
        for post_id in (hidden, restored, visible):
            response = self.send('post', f'/api/posts/{post_id}/unhide',
                                 'admin')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json(),
                             {'id': post_id, 'hidden': False})
            self.assertFalse(self.post_state(post_id)[1])

    def test_hide_is_unchanged_for_a_post_held_by_moderation(self):
        removed = self.plant_removed()
        response = self.send('post', f'/api/posts/{removed}/hide', 'admin')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {'id': removed, 'hidden': True})
        self.assertEqual(self.post_state(removed), ('removed', True))

    def test_unhide_still_needs_an_admin_and_an_existing_post(self):
        removed = self.plant_removed()
        for user in ('moderator', 'author'):
            response = self.send('post', f'/api/posts/{removed}/unhide', user)
            self.assert_error(response, 403, 'Forbidden')
        response = self.send('post', '/api/posts/999999/unhide', 'admin')
        self.assert_error(response, 404, 'Not Found')

    def test_a_post_runs_from_report_to_removal_to_restoration(self):
        post_id = self.make_post()
        reporters = [self.make_reporter() for _ in range(3)]
        for name in reporters:
            response = self.report(post_id, name, reason='spam',
                                   note='selling something')
            self.assertEqual(response.status_code, 201)
        self.assertEqual(self.post_state(post_id), ('hidden_pending', True))

        queue = self.send('get', '/api/moderation/queue', 'moderator')
        item, = queue.get_json()['items']
        self.assertEqual(item['post_id'], post_id)
        self.assertEqual(item['report_count'], 3)
        self.assertEqual(item['moderation_status'], 'hidden_pending')

        removal = self.decide(post_id, 'moderator', action='remove',
                              reason='spam', note='an advert')
        self.assertEqual(removal.get_json()['post_status'], 'removed')
        appeal = self.appeal(post_id, 'author', note='it was not an advert')
        self.assertEqual(appeal.status_code, 201)
        listed = self.send('get', '/api/moderation/appeals', 'second')
        item, = listed.get_json()['items']
        self.assertEqual(item['removal_reason'], 'spam')
        self.assertEqual(item['removal_note'], 'an advert')
        restored = self.decide_appeal(item['id'], 'second',
                                      outcome='restore')
        self.assertEqual(restored.get_json()['post_status'], 'restored')
        self.assertEqual(self.post_state(post_id), ('restored', False))

    def test_no_response_names_the_reporter(self):
        post_id = self.make_post()
        reporters = [self.make_reporter() for _ in range(3)]
        for name in reporters:
            self.report(post_id, name, reason='spam')
        self.report(post_id, reporters[0], reason='spam')
        self.send('get', '/api/moderation/queue', 'moderator')
        self.send('get', '/api/moderation/queue', 'admin')
        self.decide(post_id, 'moderator', action='remove', reason='spam')
        self.decide(post_id, 'moderator', action='dismiss')
        appeal = self.appeal(post_id, 'author', note='please look again')
        self.send('get', '/api/moderation/appeals', 'second')
        self.decide_appeal(appeal.get_json()['id'], 'second',
                           outcome='uphold')
        self.assertGreaterEqual(len(self.seen), 9)
        for text in self.seen:
            self.assertNotIn('snitch', text)


if __name__ == '__main__':
    unittest.main(verbosity=2)
