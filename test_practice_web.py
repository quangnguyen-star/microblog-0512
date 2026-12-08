#!/usr/bin/env python
from datetime import timedelta
from html.parser import HTMLParser
import json
import os
import re
import unittest
from unittest import mock
from markupsafe import escape
import sqlalchemy as sa
from app import create_app, db
from app.models import (
    AuditLog, Post, PracticeReport, PracticeRoom, PracticeShare, PracticeTurn,
    User)
from app.moderation import utcnow
from app.practice import interview, rooms, scoring, share
from app.practice.budget import REQUEST_SECONDS
from config import Config

POST_TARGET = 'app.gemini.requests.post'
SKILLS_OF_THREE = ['communication', 'problem_solving', 'teamwork']
NO_ANSWER = '(no answer: time ran out)'
SCRIPT_TAG = '<script>alert(1)</script>'
IMG_TAG = '"><img src=x onerror=alert(1)>'
SCORING = json.dumps({
    'skills': [
        {'skill': 'communication', 'score': 4, 'rationale': 'RATIONALE-COMM',
         'evidence': [2, 8]},
        {'skill': 'problem_solving', 'score': 5, 'rationale': 'RATIONALE-PS',
         'evidence': [4]},
        {'skill': 'teamwork', 'score': 3, 'rationale': 'RATIONALE-TEAM',
         'evidence': [6]}],
    'strengths': [{'text': 'STRENGTH-ONE', 'turns': [2]},
                  {'text': 'STRENGTH-TWO', 'turns': [4]},
                  {'text': 'STRENGTH-THREE', 'turns': [6]}],
    'improvements': [{'text': 'IMPROVE-ONE', 'turns': [2]},
                     {'text': 'IMPROVE-TWO', 'turns': [8]},
                     {'text': 'IMPROVE-THREE', 'turns': [10]}]})


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    GEMINI_API_KEY = None
    GEMINI_MODEL = 'test-model'
    GEMINI_API_URL = 'http://localhost:9999/models'
    PUBLIC_BASE_URL = 'http://localhost:5000'


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


def upstream(text):
    """What Gemini answers with `text`."""
    response = mock.Mock(status_code=200)
    response.json.return_value = {
        'candidates': [{'content': {'parts': [{'text': text}]}}],
        'usageMetadata': {'promptTokenCount': 11, 'candidatesTokenCount': 7}}
    return response


def hostile(name):
    """Text that is markup in a text, an attribute or a title unless it is
    escaped, ending in `name` so a page shows which field it came from."""
    return SCRIPT_TAG + IMG_TAG + name


class TypedMarkup(HTMLParser):
    """The tags of a page that only something typed could have put there: an
    `img`, a script that alerts or an attribute that is an event handler."""

    def __init__(self):
        super().__init__()
        self.injected = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        self.in_script = tag == 'script'
        names = [name for name, _value in attrs]
        if tag == 'img' or any(name.startswith('on') for name in names):
            self.injected.append((tag, names))

    def handle_endtag(self, tag):
        self.in_script = False

    def handle_data(self, data):
        if self.in_script and 'alert' in data:
            self.injected.append(('script', data))


class PracticeWebBase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.app_context = self.app.app_context()
        self.app_context.push()
        db.create_all()
        self.alice = self.make_user('alice')
        self.bob = self.make_user('bob')
        self.admin = self.make_user('admin', is_admin=True)
        self.alice_id = self.alice.id
        self.bob_id = self.bob.id
        self.admin_id = self.admin.id
        self.client = self.web_client(self.alice)
        self.counter = 0

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def make_user(self, username, **fields):
        user = User(username=username, email=f'{username}@example.com',
                    **fields)
        db.session.add(user)
        db.session.commit()
        return user

    def web_client(self, user):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(user.id)
        return client

    def api_headers(self, user):
        token = user.get_token()
        db.session.commit()
        return {'Authorization': f'Bearer {token}'}

    def room_fields(self, **overrides):
        fields = {'role': 'Backend engineer', 'level': 'mid',
                  'skills': list(SKILLS_OF_THREE), 'language': 'en',
                  'length': 5}
        fields.update(overrides)
        return fields

    def user_of(self, user_id):
        db.session.expire_all()
        return db.session.get(User, user_id)

    def open_room(self, user_id=None, **overrides):
        """A room from the bank (the key is not set), as its id."""
        user = self.user_of(user_id or self.alice_id)
        return rooms.create_room(user, **self.room_fields(**overrides)).id

    def answer_text(self):
        self.counter += 1
        return 'MYANSWER-%d' % self.counter

    def finished_room(self, user_id=None, **overrides):
        """A completed room as its id: its report is queued and pending."""
        user_id = user_id or self.alice_id
        room_id = self.open_room(user_id, **overrides)
        for _ in range(40):
            room = db.session.get(PracticeRoom, room_id)
            if interview.pending_question(room) is None:
                break
            rooms.submit_answer(
                self.user_of(user_id), room_id, self.answer_text())
        self.assertEqual(self.room_row(room_id).status, 'completed')
        return room_id

    def score_all(self):
        """Run the scoring job with a key and a Gemini that gives every room
        the same good scoring."""
        self.app.config['GEMINI_API_KEY'] = 'test-gemini-key'
        try:
            with mock.patch(POST_TARGET, return_value=upstream(SCORING)):
                return scoring.score_pending()
        finally:
            self.app.config['GEMINI_API_KEY'] = None

    def scored_room(self, user_id=None, **overrides):
        """A completed room with a good report, as its id."""
        room_id = self.finished_room(user_id, **overrides)
        self.score_all()
        self.assertEqual(self.report_row(room_id).status, 'ok')
        return room_id

    def room_row(self, room_id):
        db.session.expire_all()
        return db.session.get(PracticeRoom, room_id)

    def report_row(self, room_id):
        db.session.expire_all()
        return db.session.scalar(sa.select(PracticeReport).where(
            PracticeReport.room_id == room_id))

    def turns(self, room_id):
        db.session.expire_all()
        return db.session.scalars(
            sa.select(PracticeTurn).where(PracticeTurn.room_id == room_id)
            .order_by(PracticeTurn.number)).all()

    def turn_text(self, room_id, number):
        return next(turn.text for turn in self.turns(room_id)
                    if turn.number == number)

    def live_shares(self, room_id):
        db.session.expire_all()
        return db.session.scalars(
            sa.select(PracticeShare).where(
                PracticeShare.room_id == room_id,
                PracticeShare.revoked_at.is_(None))).all()

    def count_rooms(self):
        db.session.expire_all()
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(PracticeRoom))

    def set_room(self, room_id, **values):
        db.session.execute(
            sa.update(PracticeRoom).where(PracticeRoom.id == room_id)
            .values(**values))
        db.session.commit()

    def set_report(self, room_id, **values):
        db.session.execute(
            sa.update(PracticeReport)
            .where(PracticeReport.room_id == room_id).values(**values))
        db.session.commit()

    def pending_question(self, room_id):
        db.session.expire_all()
        return interview.pending_question(
            db.session.get(PracticeRoom, room_id))

    def html(self, response):
        return response.get_data(as_text=True)

    def seen(self, html, text):
        """`text` is on the page, as the template escapes it."""
        self.assertIn(str(escape(text)), html)

    def assert_nothing_became_markup(self, html, where):
        """Nothing that was typed turned into a tag, an event handler or a
        script on the page, in whatever context it was written."""
        page = TypedMarkup()
        page.feed(html)
        self.assertEqual(page.injected, [], where)
        self.assertNotIn(SCRIPT_TAG, html, where)
        self.assertNotIn('<img src=x', html, where)


class PagesCase(PracticeWebBase):
    def test_a_signed_out_visitor_is_sent_to_log_in(self):
        client = self.app.test_client()
        for method, url in (
                ('get', '/practice'), ('get', '/practice/new'),
                ('post', '/practice/new'), ('get', '/practice/1'),
                ('post', '/practice/1/answer'), ('post', '/practice/1/finish'),
                ('get', '/practice/1/report'), ('post', '/practice/1/share'),
                ('post', '/practice/1/share/post'),
                ('post', '/practice/1/share/revoke'),
                ('post', '/practice/1/retry'), ('get', '/admin/practice'),
                ('post', '/admin/practice/quota')):
            response = getattr(client, method)(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertIn('/auth/login', response.headers['Location'], url)

    def test_the_practice_page_has_empty_states_and_the_quota(self):
        response = self.client.get('/practice')
        html = self.html(response)
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-testid="rooms-empty"', html)
        self.assertIn('data-testid="scores-empty"', html)
        self.assertIn('data-testid="quota-remaining">3</strong>', html)
        self.assertIn('data-testid="quota-limit">3</span>', html)
        self.assertIn('data-testid="practice-new"', html)
        self.assertNotIn('data-testid="quota-used-up"', html)
        self.assertNotIn('data-testid="practice-admin-link"', html)

    def test_the_page_lists_my_rooms_and_not_anyone_elses(self):
        mine = self.open_room()
        theirs = self.open_room(self.bob_id)
        html = self.html(self.client.get('/practice'))
        self.assertIn(f'data-testid="room-{mine}"', html)
        self.assertNotIn(f'data-testid="room-{theirs}"', html)
        self.assertIn(f'data-testid="room-link-{mine}"', html)
        self.assertIn(f'/practice/{mine}"', html)
        self.assertIn('Resume', html)
        opened = self.room_row(mine).created_at.strftime('%Y-%m-%d')
        self.assertIn(f'aria-label="Resume: Backend engineer, opened '
                      f'{opened}"', html)
        self.assertIn('data-testid="quota-remaining">2</strong>', html)
        self.assertNotIn('data-testid="rooms-empty"', html)

    def test_an_open_room_can_be_resumed_after_leaving_it(self):
        room_id = self.open_room()
        before = self.html(self.client.get(f'/practice/{room_id}'))
        self.client.get('/practice')
        after = self.html(self.client.get(f'/practice/{room_id}'))
        question = self.pending_question(room_id)
        self.seen(before, question.text)
        self.seen(after, question.text)
        self.assertIn('data-testid="room-pause"', after)
        self.assertIn(f'data-testid="question-{question.number}"', after)

    def test_a_scored_room_shows_its_score_and_the_scores_over_time(self):
        room_id = self.scored_room()
        html = self.html(self.client.get('/practice'))
        self.assertIn(f'data-testid="room-overall-{room_id}">4.0/5</td>', html)
        self.assertIn('Scored', html)
        self.assertIn(f'/practice/{room_id}/report"', html)
        opened = self.room_row(room_id).created_at.strftime('%Y-%m-%d')
        self.assertIn(f'aria-label="View report: Backend engineer, opened '
                      f'{opened}"', html)
        self.assertIn('data-testid="practice-scores"', html)
        self.assertIn('data-testid="skill-latest-communication">4/5</td>',
                      html)
        self.assertIn(
            f'data-testid="skill-point-problem_solving-{room_id}"', html)
        self.assertNotIn('data-testid="scores-empty"', html)

    def test_the_scores_of_two_rooms_are_listed_oldest_first(self):
        first = self.scored_room()
        second = self.scored_room()
        html = self.html(self.client.get('/practice'))
        self.assertLess(
            html.index(f'data-testid="skill-point-communication-{first}"'),
            html.index(f'data-testid="skill-point-communication-{second}"'))

    def test_a_room_still_being_scored_says_so(self):
        room_id = self.finished_room()
        html = self.html(self.client.get('/practice'))
        self.assertIn(f'data-testid="room-status-{room_id}">Report being '
                      'prepared</td>', html)

    def test_a_used_up_quota_is_said_on_the_page(self):
        for _ in range(3):
            self.open_room()
        html = self.html(self.client.get('/practice'))
        self.assertIn('data-testid="quota-remaining">0</strong>', html)
        self.assertIn('data-testid="quota-used-up"', html)
        button = re.search(
            r'<button[^>]*data-testid="practice-new"[^>]*>', html).group(0)
        self.assertIn(' disabled', button)
        self.assertIn('aria-describedby="quota-used-up"', button)
        self.assertNotIn('href="/practice/new"', html)

    def test_a_room_left_to_open_is_a_link_to_the_form(self):
        html = self.html(self.client.get('/practice'))
        self.assertIn('href="/practice/new"', html)
        self.assertNotRegex(html, r'<button[^>]*data-testid="practice-new"')

    def test_only_an_admin_is_offered_the_admin_page(self):
        html = self.html(self.web_client(self.admin).get('/practice'))
        self.assertIn('data-testid="practice-admin-link"', html)


class FormCase(PracticeWebBase):
    def form_data(self, **overrides):
        data = {'role': 'Backend engineer', 'level': 'mid',
                'skills': list(SKILLS_OF_THREE), 'language': 'en',
                'length': '5'}
        data.update(overrides)
        return data

    def test_the_form_offers_every_field(self):
        response = self.client.get('/practice/new')
        html = self.html(response)
        self.assertEqual(response.status_code, 200)
        for testid in ('room-form', 'room-role', 'room-level', 'room-language',
                       'room-length-5', 'room-length-10', 'room-form-submit',
                       'room-form-working'):
            self.assertIn(f'data-testid="{testid}"', html, testid)
        for skill in ('communication', 'problem_solving', 'teamwork',
                      'leadership', 'technical_depth', 'time_management',
                      'adaptability', 'customer_focus'):
            self.assertIn(f'data-testid="room-skill-{skill}"', html, skill)
        for level in ('junior', 'mid', 'senior'):
            self.assertIn(f'<option value="{level}"', html)
        self.assertIn('data-working="practice-working"', html)

    def test_the_language_is_english_or_the_one_of_the_users_country(self):
        html = self.html(self.client.get('/practice/new'))
        self.assertIn('<option value="en"', html)
        self.assertNotIn('<option value="es"', html)
        self.alice.country = 'ES'
        db.session.commit()
        html = self.html(self.client.get('/practice/new'))
        self.assertIn('<option value="es"', html)

    def test_a_valid_form_opens_a_room_and_shows_its_first_question(self):
        response = self.client.post('/practice/new', data=self.form_data())
        self.assertEqual(self.count_rooms(), 1)
        room = db.session.scalar(sa.select(PracticeRoom))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers['Location'].endswith(f'/practice/{room.id}'))
        self.assertEqual((room.role, room.level, room.length),
                         ('Backend engineer', 'mid', '5'))
        self.assertEqual(room.user_id, self.alice_id)
        html = self.html(self.client.get(f'/practice/{room.id}'))
        question = self.pending_question(room.id)
        self.seen(html, question.text)
        self.assertIn('Question 1 of 5', html)
        self.assertIn('data-testid="answer-form"', html)
        self.assertIn(f'name="number" value="{question.number}"', html)
        self.assertIn('data-testid="answer-submit"', html)

    def test_the_first_question_is_quick_and_has_a_countdown(self):
        room_id = self.open_room()
        html = self.html(self.client.get(f'/practice/{room_id}'))
        self.assertIn('data-testid="question-quick"', html)
        self.assertIn('data-testid="question-countdown"', html)
        self.assertIn('role="timer"', html)
        seconds = int(re.search(r'data-seconds-left="(\d+)"', html).group(1))
        self.assertTrue(0 < seconds <= 60, seconds)

    def test_a_question_that_is_not_quick_has_no_countdown(self):
        room_id = self.open_room()
        rooms.submit_answer(self.alice, room_id, self.answer_text())
        html = self.html(self.client.get(f'/practice/{room_id}'))
        self.assertIn('Question 2 of 5', html)
        self.assertNotIn('data-testid="question-countdown"', html)
        self.assertNotIn('data-testid="question-quick"', html)

    def test_a_refused_form_says_why_and_keeps_what_was_typed(self):
        response = self.client.post('/practice/new', data=self.form_data(
            role='Data analyst', skills=['communication', 'teamwork']))
        html = self.html(response)
        self.assertEqual(response.status_code, 400)
        self.assertIn('data-testid="room-form-error"', html)
        self.assertIn('Choose 3 to 6 skills.', html)
        self.assertIn('value="Data analyst"', html)
        self.assertIn('id="room-skill-communication" name="skills" '
                      'value="communication" checked', html)
        self.assertNotIn('id="room-skill-leadership" name="skills" '
                         'value="leadership" checked', html)
        self.assertEqual(self.count_rooms(), 0)

    def test_every_bad_field_is_a_400_and_opens_nothing(self):
        for field, value, message in (
                ('role', '   ', 'Enter the role you are practising for.'),
                ('level', 'wizard', 'Choose junior, mid or senior.'),
                ('length', '7', 'Choose 5 or 10 questions.'),
                ('language', 'es',
                 'Choose English or the language of your country.')):
            response = self.client.post(
                '/practice/new', data=self.form_data(**{field: value}))
            self.assertEqual(response.status_code, 400, field)
            self.assertIn(message, self.html(response), field)
        self.assertEqual(self.count_rooms(), 0)

    def test_six_skills_need_ten_questions(self):
        skills = SKILLS_OF_THREE + ['leadership', 'technical_depth',
                                    'adaptability']
        response = self.client.post(
            '/practice/new', data=self.form_data(skills=skills))
        self.assertEqual(response.status_code, 400)
        self.assertIn('at most 5 skills', self.html(response))
        response = self.client.post(
            '/practice/new', data=self.form_data(skills=skills, length='10'))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count_rooms(), 1)

    def test_the_fourth_room_in_a_month_is_refused_with_the_quota_message(
            self):
        for _ in range(3):
            response = self.client.post(
                '/practice/new', data=self.form_data())
            self.assertEqual(response.status_code, 302)
        response = self.client.post('/practice/new', data=self.form_data())
        html = self.html(response)
        self.assertEqual(response.status_code, 429)
        self.assertIn('data-testid="room-form-error"', html)
        self.assertIn('You have used your 3 practice rooms for this month.',
                      html)
        self.assertTrue(response.headers['Retry-After'].isdigit())
        self.assertEqual(self.count_rooms(), 3)

    def test_a_users_own_quota_is_the_limit(self):
        self.alice.practice_quota = 1
        db.session.commit()
        self.assertEqual(self.client.post(
            '/practice/new', data=self.form_data()).status_code, 302)
        response = self.client.post('/practice/new', data=self.form_data())
        self.assertEqual(response.status_code, 429)
        self.assertIn('You have used your 1 practice rooms', self.html(
            response))


class RoomCase(PracticeWebBase):
    def setUp(self):
        super().setUp()
        self.room_id = self.open_room()
        self.url = f'/practice/{self.room_id}'

    def answer(self, text=None, number='open', client=None, **kwargs):
        if number == 'open':
            number = self.pending_question(self.room_id).number
        return (client or self.client).post(
            f'{self.url}/answer',
            data={'text': text if text is not None else self.answer_text(),
                  'number': number}, **kwargs)

    def test_an_answer_moves_the_room_to_the_next_question(self):
        first = self.pending_question(self.room_id)
        response = self.answer('MYANSWER-first')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith(self.url))
        self.assertEqual(self.turn_text(self.room_id, first.number + 1),
                         'MYANSWER-first')
        html = self.html(self.client.get(self.url))
        self.assertIn('Question 2 of 5', html)
        self.assertIn(f'data-testid="question-{first.number + 2}"', html)
        self.assertNotIn('MYANSWER-first', html)

    def test_the_room_is_never_kept_by_a_browser_or_a_proxy(self):
        self.assertEqual(self.client.get(self.url).headers['Cache-Control'],
                         'private, no-store')
        refused = self.answer('   ')
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.headers['Cache-Control'],
                         'private, no-store')

    def test_a_blank_answer_is_refused_in_place(self):
        response = self.answer('   ')
        html = self.html(response)
        self.assertEqual(response.status_code, 400)
        self.assertIn('data-testid="answer-error"', html)
        self.assertIn('Write an answer.', html)
        self.assertIn('data-testid="answer-form"', html)
        self.assertEqual(len(self.turns(self.room_id)), 1)

    def test_an_answer_over_the_limit_is_refused_and_kept_on_the_page(self):
        text = 'y' * (interview.ANSWER_MAX + 1)
        response = self.answer(text)
        html = self.html(response)
        self.assertEqual(response.status_code, 400)
        self.assertIn('An answer can be at most 2000 characters.', html)
        self.assertIn(text, html)
        self.assertEqual(len(self.turns(self.room_id)), 1)

    def test_an_answer_to_a_question_that_is_no_longer_open_is_refused(self):
        response = self.answer('MYANSWER-late', number=99,
                               follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('no longer the open one', self.html(response))
        self.assertEqual(len(self.turns(self.room_id)), 1)

    def test_a_double_post_of_the_same_answer_is_stored_once(self):
        number = self.pending_question(self.room_id).number
        self.assertEqual(self.answer('MYANSWER-twice', number).status_code,
                         302)
        response = self.answer('MYANSWER-twice', number,
                               follow_redirects=True)
        self.assertIn('no longer the open one', self.html(response))
        answers = [turn for turn in self.turns(self.room_id)
                   if turn.speaker == 'user']
        self.assertEqual(len(answers), 1)

    def test_a_late_answer_to_a_quick_question_is_stored_as_no_answer(self):
        question = self.pending_question(self.room_id)
        self.assertTrue(question.quick)
        db.session.execute(
            sa.update(PracticeTurn)
            .where(PracticeTurn.room_id == self.room_id,
                   PracticeTurn.number == question.number)
            .values(asked_at=utcnow() - timedelta(seconds=300)))
        db.session.commit()
        self.assertEqual(self.answer('MYANSWER-slow').status_code, 302)
        self.assertEqual(self.turn_text(self.room_id, question.number + 1),
                         NO_ANSWER)

    def test_a_room_with_no_open_question_shows_the_working_state(self):
        question = self.pending_question(self.room_id)
        db.session.add(PracticeTurn(
            room_id=self.room_id, number=question.number + 1,
            speaker='user', text='MYANSWER-saved', skill=question.skill,
            question_index=question.question_index, asked_at=utcnow()))
        self.set_room(self.room_id, status='in_progress',
                      last_activity_at=utcnow())
        html = self.html(self.client.get(self.url))
        self.assertIn('data-testid="room-working"', html)
        self.assertIn('data-reload-after="5"', html)
        self.assertIn('data-reload-cap="600"', html)
        self.assertIn('data-stalled-text="Still working. Reload this page '
                      'later to see the next question."', html)
        self.assertNotIn('data-testid="answer-form"', html)
        self.assertIn('data-testid="room-check-again"', html)

    def test_finish_is_offered_once_there_is_an_answer(self):
        self.assertNotIn('data-testid="room-finish"',
                         self.html(self.client.get(self.url)))
        self.answer()
        self.assertIn('data-testid="room-finish"',
                      self.html(self.client.get(self.url)))

    def test_finishing_ends_the_room_and_opens_its_report(self):
        self.answer()
        response = self.client.post(f'{self.url}/finish')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers['Location'].endswith(f'{self.url}/report'))
        self.assertEqual(self.room_row(self.room_id).status, 'completed')
        self.assertEqual(self.report_row(self.room_id).status, 'pending')
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers['Location'].endswith(f'{self.url}/report'))

    def test_finishing_with_no_answer_is_refused_on_the_room_page(self):
        response = self.client.post(f'{self.url}/finish',
                                    follow_redirects=True)
        self.assertIn('Answer a question before you finish the room.',
                      self.html(response))
        self.assertEqual(self.room_row(self.room_id).status, 'created')

    def test_finishing_twice_is_refused(self):
        self.answer()
        self.client.post(f'{self.url}/finish')
        response = self.client.post(f'{self.url}/finish',
                                    follow_redirects=True)
        self.assertIn('This room is finished.', self.html(response))

    def test_the_last_answer_ends_the_room_and_opens_the_report(self):
        for _ in range(4):
            self.assertTrue(self.answer().headers['Location'].endswith(
                self.url))
        response = self.answer()
        self.assertTrue(
            response.headers['Location'].endswith(f'{self.url}/report'))
        self.assertEqual(self.room_row(self.room_id).status, 'completed')
        page = self.client.get(f'{self.url}/report')
        self.assertIn('Your report is being prepared.', self.html(page))

    def test_an_idle_room_is_abandoned_and_says_so(self):
        self.set_room(self.room_id,
                      last_activity_at=utcnow() - timedelta(minutes=31))
        response = self.client.get(self.url)
        html = self.html(response)
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-testid="room-closed"', html)
        self.assertIn('abandoned', html)
        self.assertIn('data-testid="room-start-new"', html)
        self.assertNotIn('data-testid="answer-form"', html)
        self.assertEqual(self.room_row(self.room_id).status, 'abandoned')
        self.assertEqual(
            self.client.get(f'{self.url}/report').status_code, 404)

    def test_an_answer_to_an_abandoned_room_is_refused(self):
        number = self.pending_question(self.room_id).number
        self.set_room(self.room_id, status='abandoned')
        response = self.answer(number=number, follow_redirects=True)
        self.assertIn('abandoned', self.html(response))
        self.assertEqual(len(self.turns(self.room_id)), 1)

    def test_a_room_is_private_to_its_owner(self):
        for user in (self.bob, self.admin):
            client = self.web_client(user)
            self.assertEqual(client.get(self.url).status_code, 404)
            self.assertEqual(self.answer(client=client).status_code, 404)
            self.assertEqual(
                client.post(f'{self.url}/finish').status_code, 404)
            self.assertEqual(
                client.get(f'{self.url}/report').status_code, 404)
        self.assertEqual(len(self.turns(self.room_id)), 1)

    def test_a_room_that_does_not_exist_is_a_404(self):
        for room_id in (0, self.room_id + 100, 2 ** 63, 10 ** 30):
            for method, suffix in (('get', ''), ('post', '/answer'),
                                   ('post', '/finish'), ('get', '/report'),
                                   ('post', '/share'), ('post', '/retry')):
                response = getattr(self.client, method)(
                    f'/practice/{room_id}{suffix}')
                self.assertEqual(response.status_code, 404,
                                 (room_id, suffix))


class ReportCase(PracticeWebBase):
    def test_with_no_key_the_report_says_ai_scoring_unavailable(self):
        room_id = self.finished_room()
        counts = scoring.score_pending()
        self.assertEqual(counts['unavailable'], 1)
        response = self.client.get(f'/practice/{room_id}/report')
        html = self.html(response)
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-testid="report-message">AI scoring unavailable<',
                      html)
        for skill in SKILLS_OF_THREE:
            self.assertIn(f'data-testid="answers-{skill}"', html)
        for number in (2, 4, 6, 8, 10):
            self.seen(html, self.turn_text(room_id, number))
        self.assertRegex(html, r'<details class="mb-4" open ')
        self.assertNotIn('data-testid="report-share"', html)
        self.assertNotIn('data-testid="report-overall"', html)
        self.assertNotIn('data-testid="report-retry"', html)

    def test_the_answers_are_grouped_by_the_skill_they_were_given_for(self):
        room_id = self.finished_room()
        html = self.html(self.client.get(f'/practice/{room_id}/report'))
        communication = re.search(
            r'data-testid="answers-communication">.*?</section>', html,
            re.S).group(0)
        problem_solving = re.search(
            r'data-testid="answers-problem_solving">.*?</section>', html,
            re.S).group(0)
        self.assertIn('data-testid="answer-2"', communication)
        self.assertIn('data-testid="answer-8"', communication)
        self.assertNotIn('data-testid="answer-4"', communication)
        self.assertIn('data-testid="answer-4"', problem_solving)

    def test_a_report_waiting_for_the_job_says_it_is_being_prepared(self):
        room_id = self.finished_room()
        html = self.html(self.client.get(f'/practice/{room_id}/report'))
        self.assertIn('Your report is being prepared.', html)
        self.assertIn('data-reload-after="5"', html)
        self.assertIn('data-reload-cap="600"', html)
        self.assertIn('data-stalled-text="Still working. Reload this page '
                      'later to see your report."', html)
        self.assertIn('data-testid="report-check-again"', html)
        self.assertIn('data-testid="answers-communication"', html)

    def test_the_report_of_an_open_room_goes_back_to_the_room(self):
        room_id = self.open_room()
        response = self.client.get(f'/practice/{room_id}/report')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.headers['Location'].endswith(f'/practice/{room_id}'))
        response = self.client.get(f'/practice/{room_id}/report',
                                   follow_redirects=True)
        self.assertIn('Finish the room to get its report.',
                      self.html(response))

    def test_a_scored_report_shows_the_overall_the_skills_and_the_cites(self):
        room_id = self.scored_room()
        response = self.client.get(f'/practice/{room_id}/report')
        html = self.html(response)
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-testid="report-overall">4.0/5<', html)
        self.assertIn('data-testid="skill-score-communication">4/5<', html)
        self.assertIn('data-testid="skill-score-problem_solving">5/5<', html)
        self.assertIn('data-testid="skill-score-teamwork">3/5<', html)
        self.assertIn('data-testid="skill-rationale-communication">'
                      'RATIONALE-COMM<', html)
        for text in ('STRENGTH-ONE', 'IMPROVE-ONE'):
            self.assertIn(text, html)
        self.assertNotIn('AI scoring unavailable', html)

    def test_a_cited_answer_opens_on_click_and_holds_the_answer(self):
        room_id = self.scored_room()
        html = self.html(self.client.get(f'/practice/{room_id}/report'))
        for scope, number in (('skill-communication', 2),
                              ('skill-communication', 8),
                              ('skill-problem_solving', 4),
                              ('strengths', 2), ('improvements', 10)):
            self.assertIn(f'data-testid="cite-{scope}-{number}"', html)
            self.assertIn(
                f'data-testid="cited-answer-{scope}-{number}">'
                + str(escape(self.turn_text(room_id, number))) + '</p>',
                html)
        cite = re.search(
            r'<details class="mb-1" data-testid="cite-skill-communication-2">'
            r'\s*<summary>(.*?)</summary>', html, re.S)
        self.assertEqual(cite.group(1), 'Answer 2')
        self.assertNotIn('<details class="mb-1" open', html)

    def test_the_report_is_never_kept_by_a_browser_or_a_proxy(self):
        for room_id in (self.finished_room(), self.scored_room()):
            response = self.client.get(f'/practice/{room_id}/report')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['Cache-Control'],
                             'private, no-store')

    def test_two_points_citing_the_same_turn_show_it_once_per_list(self):
        room_id = self.scored_room()
        self.set_report(
            room_id,
            strengths_json=json.dumps([
                {'text': 'STRENGTH-ONE', 'turns': [2, 4]},
                {'text': 'STRENGTH-TWO', 'turns': [2]}]),
            improvements_json=json.dumps([
                {'text': 'IMPROVE-ONE', 'turns': [8]},
                {'text': 'IMPROVE-TWO', 'turns': [8, 2]}]))
        html = self.html(self.client.get(f'/practice/{room_id}/report'))
        ids = re.findall(r'data-testid="((?:cite|cited-answer)-[^"]*)"', html)
        self.assertEqual(len(ids), len(set(ids)), ids)
        for testid in ('cite-strengths-2', 'cite-strengths-4',
                       'cited-answer-strengths-2', 'cite-improvements-8',
                       'cite-improvements-2', 'cited-answer-improvements-2',
                       'cite-skill-communication-2'):
            self.assertEqual(html.count(f'data-testid="{testid}"'), 1,
                             testid)
        for text in ('STRENGTH-TWO', 'IMPROVE-TWO'):
            self.assertIn(text, html)
        second = re.search(
            r'STRENGTH-TWO</p>(.*?)</li>', html, re.S).group(1)
        self.assertIn('Answer 2, opened above', second)
        self.assertNotIn('<details', second)
        answer = str(escape(self.turn_text(room_id, 2)))
        self.assertEqual(html.count(f'data-testid="cited-answer-strengths-2">'
                                    f'{answer}</p>'), 1)

    def test_a_skill_without_a_score_says_not_enough_evidence(self):
        room_id = self.scored_room()
        skills = json.loads(self.report_row(room_id).skills_json)
        skills[2].update(score=None, rationale=None, evidence=[])
        self.set_report(room_id, skills_json=json.dumps(skills))
        html = self.html(self.client.get(f'/practice/{room_id}/report'))
        self.assertIn('data-testid="skill-note-teamwork">Not enough evidence<',
                      html)
        self.assertNotIn('data-testid="skill-score-teamwork"', html)

    def test_a_failed_report_can_be_tried_again(self):
        room_id = self.finished_room()
        self.set_report(room_id, status='failed', attempts=3)
        html = self.html(self.client.get(f'/practice/{room_id}/report'))
        self.assertIn('This report could not be scored.', html)
        self.assertIn('data-testid="report-retry"', html)
        response = self.client.post(f'/practice/{room_id}/retry',
                                    follow_redirects=True)
        self.assertIn('queued to be scored again', self.html(response))
        row = self.report_row(room_id)
        self.assertEqual((row.status, row.attempts), ('pending', 0))

    def test_an_unavailable_report_can_be_retried_only_with_a_key(self):
        room_id = self.finished_room()
        scoring.score_pending()
        self.assertEqual(self.report_row(room_id).status, 'unavailable')
        self.assertNotIn('data-testid="report-retry"', self.html(
            self.client.get(f'/practice/{room_id}/report')))
        self.app.config['GEMINI_API_KEY'] = 'test-gemini-key'
        self.assertIn('data-testid="report-retry"', self.html(
            self.client.get(f'/practice/{room_id}/report')))

    def test_a_scored_report_is_not_retried(self):
        room_id = self.scored_room()
        self.assertNotIn('data-testid="report-retry"', self.html(
            self.client.get(f'/practice/{room_id}/report')))
        response = self.client.post(f'/practice/{room_id}/retry',
                                    follow_redirects=True)
        self.assertEqual(self.report_row(room_id).status, 'ok')
        self.assertEqual(response.status_code, 200)


class ShareCase(PracticeWebBase):
    def test_a_scored_report_is_shared_by_link_and_revoked(self):
        room_id = self.scored_room()
        html = self.html(self.client.get(f'/practice/{room_id}/report'))
        self.assertIn('data-testid="share-create"', html)
        self.assertIn('data-testid="share-post"', html)
        self.assertNotIn('data-testid="share-revoke"', html)
        response = self.client.post(f'/practice/{room_id}/share',
                                    follow_redirects=True)
        html = self.html(response)
        link = self.live_shares(room_id)
        self.assertEqual(len(link), 1)
        token = link[0].token
        self.assertIn('Your report is shared.', html)
        self.assertIn(f'data-testid="share-url">http://localhost:5000'
                      f'/practice/shared/{token}</a>', html)
        self.assertIn('data-testid="share-revoke"', html)
        self.assertNotIn('data-testid="share-create"', html)
        response = self.client.post(f'/practice/{room_id}/share/revoke',
                                    follow_redirects=True)
        html = self.html(response)
        self.assertIn('The link is revoked.', html)
        self.assertEqual(self.live_shares(room_id), [])
        self.assertIn('data-testid="share-create"', html)
        self.assertNotIn('data-testid="share-url"', html)

    def test_the_owner_is_warned_that_the_strengths_are_model_prose(self):
        room_id = self.scored_room()
        for _round in range(2):
            html = self.html(self.client.get(f'/practice/{room_id}/report'))
            warning = re.search(
                r'data-testid="share-warning">(.*?)</p>', html, re.S)
            self.assertIn('written by an AI from your answers',
                          warning.group(1))
            self.assertLess(html.index('data-testid="share-warning"'),
                            html.index('data-testid="share-post-form"'))
            share.create_share(self.alice, room_id)

    def test_share_as_post_posts_the_link_once(self):
        room_id = self.scored_room()
        response = self.client.post(f'/practice/{room_id}/share/post',
                                    follow_redirects=True)
        self.assertIn('Your report is shared and posted.', self.html(response))
        token = self.live_shares(room_id)[0].token
        posts = db.session.scalars(sa.select(Post).where(
            Post.user_id == self.alice_id)).all()
        self.assertEqual(len(posts), 1)
        self.assertIn(f'/practice/shared/{token}', posts[0].body)
        self.assertLessEqual(len(posts[0].body), 140)
        self.client.post(f'/practice/{room_id}/share/post')
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(Post)), 1)

    def test_a_report_that_is_not_scored_cannot_be_shared(self):
        room_id = self.finished_room()
        html = self.html(self.client.get(f'/practice/{room_id}/report'))
        self.assertNotIn('data-testid="report-share"', html)
        for suffix in ('share', 'share/post'):
            response = self.client.post(f'/practice/{room_id}/{suffix}',
                                        follow_redirects=True)
            self.assertIn('Only a scored report can be shared.',
                          self.html(response))
        self.assertEqual(self.live_shares(room_id), [])

    def test_revoking_a_link_that_is_not_shared_is_refused_with_a_404(self):
        room_id = self.scored_room()
        response = self.client.post(f'/practice/{room_id}/share/revoke')
        self.assertEqual(response.status_code, 404)

    def test_someone_else_cannot_share_or_revoke(self):
        room_id = self.scored_room()
        share.create_share(self.alice, room_id)
        bob = self.web_client(self.bob)
        for suffix in ('share', 'share/post', 'share/revoke'):
            response = bob.post(f'/practice/{room_id}/{suffix}')
            self.assertEqual(response.status_code, 404, suffix)
        self.assertEqual(len(self.live_shares(room_id)), 1)

    def test_a_user_who_may_not_post_is_told_so_and_nothing_is_shared(self):
        room_id = self.scored_room()
        self.alice.posting_blocked_until = utcnow() + timedelta(days=1)
        db.session.commit()
        response = self.client.post(f'/practice/{room_id}/share/post',
                                    follow_redirects=True)
        self.assertIn('You cannot post until', self.html(response))
        self.assertEqual(self.live_shares(room_id), [])


class PublicPageCase(PracticeWebBase):
    def setUp(self):
        super().setUp()
        self.room_id = self.scored_room()
        self.token = share.create_share(self.alice, self.room_id)['token']
        self.visitor = self.app.test_client()

    def test_the_page_is_anonymous_and_shows_role_level_scores_and_strengths(
            self):
        for path in (f'/r/{self.token}', f'/practice/shared/{self.token}'):
            response = self.visitor.get(path)
            html = self.html(response)
            self.assertEqual(response.status_code, 200, path)
            self.assertIn('data-testid="shared-role">Backend engineer<', html)
            self.assertIn('data-testid="shared-level">Mid-level<', html)
            self.assertIn('data-testid="shared-overall">4.0/5<', html)
            self.assertIn('data-testid="shared-score-communication">4/5<',
                          html)
            self.assertIn('data-testid="shared-score-teamwork">3/5<', html)
            self.assertIn('STRENGTH-ONE', html)
            self.assertIn('STRENGTH-THREE', html)

    def test_the_page_never_shows_an_answer_a_question_or_the_owner(self):
        html = self.html(self.visitor.get(f'/r/{self.token}'))
        for turn in self.turns(self.room_id):
            self.assertNotIn(str(escape(turn.text)), html, turn.number)
        self.assertNotIn('MYANSWER', html)
        for text in ('RATIONALE-', 'IMPROVE-', 'alice'):
            self.assertNotIn(text, html, text)
        self.assertNotIn('data-testid="cite-', html)
        self.assertNotIn('data-testid="answer-', html)

    def test_the_page_is_not_cached_or_indexed(self):
        response = self.visitor.get(f'/r/{self.token}')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertIn('noindex', response.headers['X-Robots-Tag'])

    def test_the_link_the_share_service_makes_opens_the_page(self):
        url = share.share_url(self.token)
        self.assertTrue(url.endswith(f'/practice/shared/{self.token}'))
        path = url.replace('http://localhost:5000', '')
        self.assertEqual(self.visitor.get(path).status_code, 200)

    def test_a_revoked_link_is_a_404_on_both_paths_for_good(self):
        self.client.post(f'/practice/{self.room_id}/share/revoke')
        for path in (f'/r/{self.token}', f'/practice/shared/{self.token}'):
            self.assertEqual(self.visitor.get(path).status_code, 404, path)
        again = share.create_share(self.alice, self.room_id)['token']
        self.assertNotEqual(again, self.token)
        self.assertEqual(self.visitor.get(f'/r/{self.token}').status_code,
                         404)
        self.assertEqual(self.visitor.get(f'/r/{again}').status_code, 200)

    def test_a_token_that_is_not_one_is_a_404(self):
        for token in ('nope', 'a' * 100, 'not a token', self.token[:-1]):
            self.assertEqual(self.visitor.get(f'/r/{token}').status_code,
                             404, token)

    def test_a_report_that_is_no_longer_scored_is_not_shown(self):
        self.set_report(self.room_id, status='failed')
        self.assertEqual(
            self.visitor.get(f'/r/{self.token}').status_code, 404)

    def test_a_signed_in_user_sees_the_same_page(self):
        response = self.web_client(self.bob).get(f'/r/{self.token}')
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-testid="shared-overall">4.0/5<',
                      self.html(response))


class AdminCase(PracticeWebBase):
    def setUp(self):
        super().setUp()
        self.admin_client = self.web_client(self.admin)

    def test_only_an_admin_may_open_the_page_or_set_a_quota(self):
        for user in (self.alice, self.bob):
            client = self.web_client(user)
            self.assertEqual(client.get('/admin/practice').status_code, 403)
            response = client.post('/admin/practice/quota', data={
                'username': 'bob', 'limit': '9'})
            self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.user_of(self.bob_id).practice_quota)
        self.assertEqual(self.admin_client.get('/admin/practice').status_code,
                         200)

    def test_the_page_shows_counts(self):
        self.open_room()
        share.create_share(self.bob, self.scored_room(self.bob_id))
        finished = self.finished_room(self.bob_id)
        html = self.html(self.admin_client.get('/admin/practice'))
        self.assertIn('data-testid="count-rooms-created">1<', html)
        self.assertIn('data-testid="count-rooms-completed">2<', html)
        self.assertIn('data-testid="count-reports-pending">1<', html)
        self.assertIn('data-testid="count-reports-ok">1<', html)
        self.assertIn('data-testid="count-shares">1<', html)
        self.assertIn(f'data-testid="practice-user-{self.bob_id}"', html)
        self.assertIn(f'data-testid="practice-user-used-{self.bob_id}">2<',
                      html)
        self.assertIn(f'data-testid="practice-user-limit-{self.bob_id}">3<',
                      html)
        self.assertEqual(self.report_row(finished).status, 'pending')

    def test_the_counts_are_named_and_not_the_raw_keys(self):
        html = self.html(self.admin_client.get('/admin/practice'))
        counts = re.findall(
            r'<th scope="row">([^<]*)</th><td data-testid="count-', html)
        self.assertEqual(counts, [
            'Opened, no answer yet', 'In progress', 'Finished', 'Abandoned',
            'Report being prepared', 'Scored', 'AI scoring unavailable',
            'Could not be scored'])

    def test_the_page_has_an_empty_state(self):
        html = self.html(self.admin_client.get('/admin/practice'))
        self.assertIn('data-testid="practice-users-empty"', html)
        self.assertIn('data-testid="count-shares">0<', html)

    def test_an_admin_never_sees_answer_text(self):
        room_id = self.scored_room()
        share.create_share(self.alice, room_id)
        html = self.html(self.admin_client.get('/admin/practice'))
        for text in ('MYANSWER', 'Backend engineer', 'STRENGTH-', 'RATIONALE-',
                     'IMPROVE-'):
            self.assertNotIn(text, html, text)
        for turn in self.turns(room_id):
            self.assertNotIn(str(escape(turn.text)), html)
        for suffix in ('', '/report'):
            self.assertEqual(self.admin_client.get(
                f'/practice/{room_id}{suffix}').status_code, 404, suffix)

    def test_an_admin_sets_a_quota_and_it_is_audited(self):
        response = self.admin_client.post('/admin/practice/quota', data={
            'username': 'alice', 'limit': '5'}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('alice can now open 5 practice rooms a month.',
                      self.html(response))
        self.assertEqual(self.user_of(self.alice_id).practice_quota, 5)
        logged = db.session.scalars(sa.select(AuditLog).where(
            AuditLog.action == 'practice_quota_set')).all()
        self.assertEqual(len(logged), 1)
        html = self.html(self.client.get('/practice'))
        self.assertIn('data-testid="quota-limit">5</span>', html)

    def test_an_empty_limit_goes_back_to_the_default(self):
        self.alice.practice_quota = 7
        db.session.commit()
        self.admin_client.post('/admin/practice/quota', data={
            'username': 'alice', 'limit': ''})
        self.assertIsNone(self.user_of(self.alice_id).practice_quota)

    def test_a_quota_of_zero_closes_the_door(self):
        self.admin_client.post('/admin/practice/quota', data={
            'username': 'alice', 'limit': '0'})
        response = self.client.post('/practice/new', data={
            'role': 'Backend engineer', 'level': 'mid',
            'skills': SKILLS_OF_THREE, 'language': 'en', 'length': '5'})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.count_rooms(), 0)

    def test_the_form_refuses_what_it_cannot_set(self):
        for data, status, message in (
                ({'username': 'nobody', 'limit': '3'}, 404,
                 'No user has that username.'),
                ({'username': '', 'limit': '3'}, 404,
                 'No user has that username.'),
                ({'username': 'alice', 'limit': 'many'}, 400,
                 'The quota is a whole number from 0 to 1000.'),
                ({'username': 'alice', 'limit': '1001'}, 400,
                 'The quota is a whole number from 0 to 1000.')):
            response = self.admin_client.post('/admin/practice/quota',
                                              data=data)
            html = self.html(response)
            self.assertEqual(response.status_code, status, data)
            self.assertIn('data-testid="quota-error"', html)
            self.assertIn(message, html)
        self.assertIsNone(self.user_of(self.alice_id).practice_quota)


class EscapingCase(PracticeWebBase):
    """What a user typed (a role, an answer, a username) and what the model
    wrote about it (a rationale, a strength) is text on every page, never
    markup: not in the body, not in the title and not in an attribute."""

    def setUp(self):
        super().setUp()
        self.answer_text = lambda: hostile('ANSWER')
        self.room_id = self.scored_room(role=hostile('ROLE'))
        skills = json.loads(self.report_row(self.room_id).skills_json)
        skills[0]['rationale'] = hostile('RATIONALE')
        self.set_report(
            self.room_id, skills_json=json.dumps(skills),
            strengths_json=json.dumps(
                [{'text': hostile('STRENGTH'), 'turns': [2]}]),
            improvements_json=json.dumps(
                [{'text': hostile('IMPROVE'), 'turns': [4]}]))
        self.token = share.create_share(self.alice, self.room_id)['token']
        self.open_id = self.open_room(role=hostile('OPENROLE'))
        self.visitor = self.app.test_client()

    def test_a_page_with_nothing_typed_on_it_is_clean_to_start_with(self):
        page = TypedMarkup()
        page.feed(self.html(self.web_client(self.bob).get('/practice')))
        self.assertEqual(page.injected, [])

    def test_the_practice_page_escapes_the_roles_in_text_and_in_labels(self):
        html = self.html(self.client.get('/practice'))
        self.assert_nothing_became_markup(html, 'practice page')
        self.seen(html, hostile('ROLE'))
        self.seen(html, hostile('OPENROLE'))
        self.assertIn('aria-label="Resume: '
                      + str(escape(hostile('OPENROLE'))) + ', opened ', html)
        self.assertIn('aria-label="View report: '
                      + str(escape(hostile('ROLE'))) + ', opened ', html)

    def test_the_room_page_escapes_the_role_in_the_title_and_the_heading(self):
        html = self.html(self.client.get(f'/practice/{self.open_id}'))
        self.assert_nothing_became_markup(html, 'room page')
        title = re.search(r'<title>(.*?)</title>', html, re.S).group(1)
        self.assertEqual(title,
                         str(escape(hostile('OPENROLE'))) + ' - Microblog')
        self.assertIn('data-testid="room-title">'
                      + str(escape(hostile('OPENROLE'))) + '</h1>', html)

    def test_the_report_page_escapes_what_the_user_and_the_model_wrote(self):
        html = self.html(self.client.get(f'/practice/{self.room_id}/report'))
        self.assert_nothing_became_markup(html, 'report page')
        for name in ('ROLE', 'RATIONALE', 'STRENGTH', 'IMPROVE', 'ANSWER'):
            self.seen(html, hostile(name))
        self.assertIn('data-testid="skill-rationale-communication">'
                      + str(escape(hostile('RATIONALE'))) + '</p>', html)
        self.assertIn('data-testid="cited-answer-strengths-2">'
                      + str(escape(hostile('ANSWER'))) + '</p>', html)

    def test_the_public_page_escapes_the_role_and_the_strengths(self):
        html = self.html(self.visitor.get(f'/r/{self.token}'))
        self.assert_nothing_became_markup(html, 'public page')
        self.assertIn('data-testid="shared-role">'
                      + str(escape(hostile('ROLE'))) + '</p>', html)
        self.seen(html, hostile('STRENGTH'))
        self.assertNotIn(str(escape(hostile('ANSWER'))), html)

    def test_the_admin_page_escapes_a_username_in_text_and_in_the_form(self):
        admin = self.web_client(self.admin)
        stranger = self.make_user(hostile('USER'))
        self.open_room(stranger.id)
        html = self.html(admin.get('/admin/practice'))
        self.assert_nothing_became_markup(html, 'admin page')
        self.assertIn('<th scope="row">' + str(escape(hostile('USER')))
                      + '</th>', html)
        response = admin.post('/admin/practice/quota', data={
            'username': hostile('GHOST'), 'limit': '3'})
        html = self.html(response)
        self.assertEqual(response.status_code, 404)
        self.assert_nothing_became_markup(html, 'admin form')
        self.assertIn('value="' + str(escape(hostile('GHOST'))) + '"', html)
        response = admin.post('/admin/practice/quota', data={
            'username': hostile('USER'), 'limit': '5'},
            follow_redirects=True)
        html = self.html(response)
        self.assert_nothing_became_markup(html, 'admin notice')
        self.assertIn(str(escape(hostile('USER'))) + ' can now open 5', html)
        for name in ('ROLE', 'ANSWER', 'STRENGTH', 'RATIONALE'):
            self.assertNotIn(str(escape(hostile(name))), html, name)


class CsrfCase(PracticeWebBase):
    config = CsrfConfig
    REFUSED = 'The form has expired. Reload the page and try again.'

    def token_of(self, html):
        return re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                         html).group(1)

    def test_a_post_without_the_token_changes_nothing_and_says_so(self):
        response = self.client.post('/practice/new', data={
            'role': 'Backend engineer', 'level': 'mid',
            'skills': SKILLS_OF_THREE, 'language': 'en', 'length': '5'})
        self.assertEqual(response.status_code, 400)
        self.assertIn(self.REFUSED, self.html(response))
        self.assertEqual(self.count_rooms(), 0)
        room_id = self.open_room()
        number = self.pending_question(room_id).number
        answer = {'text': 'MYANSWER', 'number': number}
        for suffix, data in (('answer', answer), ('finish', {}),
                             ('share', {}), ('share/post', {}),
                             ('retry', {})):
            response = self.client.post(f'/practice/{room_id}/{suffix}',
                                        data=data)
            self.assertEqual(response.status_code, 400, suffix)
            self.assertIn(self.REFUSED, self.html(response), suffix)
        self.assertEqual(len(self.turns(room_id)), 1)
        self.assertEqual(self.room_row(room_id).status, 'created')

    def test_an_admin_quota_post_without_the_token_is_refused(self):
        admin = self.web_client(self.admin)
        response = admin.post('/admin/practice/quota', data={
            'username': 'alice', 'limit': '9'})
        self.assertEqual(response.status_code, 400)
        self.assertIn(self.REFUSED, self.html(response))
        self.assertIsNone(self.user_of(self.alice_id).practice_quota)
        self.assertEqual(db.session.scalar(
            sa.select(sa.func.count()).select_from(AuditLog).where(
                AuditLog.action == 'practice_quota_set')), 0)
        page = self.html(admin.get('/admin/practice'))
        response = admin.post('/admin/practice/quota', data={
            'username': 'alice', 'limit': '9',
            'csrf_token': self.token_of(page)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.user_of(self.alice_id).practice_quota, 9)

    def test_every_form_carries_a_token_that_works(self):
        html = self.html(self.client.get('/practice/new'))
        self.assertIn('name="csrf_token"', html)
        response = self.client.post('/practice/new', data={
            'role': 'Backend engineer', 'level': 'mid',
            'skills': SKILLS_OF_THREE, 'language': 'en', 'length': '5',
            'csrf_token': self.token_of(html)})
        self.assertEqual(response.status_code, 302)
        room = db.session.scalar(sa.select(PracticeRoom))
        html = self.html(self.client.get(f'/practice/{room.id}'))
        forms = re.findall(r'<form[^>]*method="post".*?</form>', html, re.S)
        self.assertEqual(len(forms), 1)
        self.assertIn('name="csrf_token"', forms[0])
        number = self.pending_question(room.id).number
        response = self.client.post(f'/practice/{room.id}/answer', data={
            'text': 'MYANSWER', 'number': number,
            'csrf_token': self.token_of(forms[0])})
        self.assertEqual(response.status_code, 302)
        html = self.html(self.client.get(f'/practice/{room.id}'))
        forms = re.findall(r'<form[^>]*method="post".*?</form>', html, re.S)
        self.assertEqual(len(forms), 2)
        for form in forms:
            self.assertIn('name="csrf_token"', form)

    def test_the_report_and_admin_forms_carry_tokens(self):
        room_id = self.scored_room()
        html = self.html(self.client.get(f'/practice/{room_id}/report'))
        forms = re.findall(r'<form[^>]*method="post".*?</form>', html, re.S)
        self.assertEqual(len(forms), 2)
        for form in forms:
            self.assertIn('name="csrf_token"', form)
        html = self.html(self.web_client(self.admin).get('/admin/practice'))
        form = re.search(r'<form[^>]*method="post".*?</form>', html, re.S)
        self.assertIn('name="csrf_token"', form.group(0))


class ApiCase(PracticeWebBase):
    def setUp(self):
        super().setUp()
        self.headers = self.api_headers(self.alice)
        self.bob_headers = self.api_headers(self.bob)
        self.admin_headers = self.api_headers(self.admin)
        self.api = self.app.test_client()

    def call(self, method, url, headers=None, **kwargs):
        return getattr(self.api, method)(
            url, headers=self.headers if headers is None else headers,
            **kwargs)

    def create(self, headers=None, **overrides):
        return self.call('post', '/api/rooms', headers=headers,
                         json=self.room_fields(**overrides))

    def answer(self, room_id, text=None, **extra):
        return self.call(
            'post', f'/api/rooms/{room_id}/answer',
            json={'text': text or self.answer_text(), **extra})

    def error_of(self, response, status, error):
        self.assertEqual(response.status_code, status, response.get_json())
        self.assertEqual(response.get_json()['error'], error)
        return response.get_json()['message']

    def test_every_endpoint_needs_a_token(self):
        for method, url in (
                ('get', '/api/rooms'), ('post', '/api/rooms'),
                ('get', '/api/rooms/1'), ('post', '/api/rooms/1/answer'),
                ('post', '/api/rooms/1/finish'),
                ('get', '/api/rooms/1/report'),
                ('post', '/api/rooms/1/share'),
                ('delete', '/api/rooms/1/share'), ('get', '/api/me/practice'),
                ('put', '/api/admin/users/1/practice-quota')):
            response = getattr(self.api, method)(url)
            self.assertEqual(response.status_code, 401, url)

    def test_a_room_is_opened_with_its_first_question(self):
        response = self.create()
        data = response.get_json()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(data['status'], 'created')
        self.assertEqual((data['role'], data['level'], data['length']),
                         ('Backend engineer', 'mid', 5))
        self.assertEqual(data['skills'], SKILLS_OF_THREE)
        self.assertEqual(data['source'], 'bank')
        self.assertFalse(data['working'])
        self.assertIsNone(data['message'])
        question = data['question']
        self.assertEqual((question['number'], question['question_index']),
                         (1, 1))
        self.assertTrue(question['text'])
        self.assertTrue(question['quick'])
        self.assertTrue(0 < question['seconds_left'] <= 60)
        self.assertEqual([turn['speaker'] for turn in data['turns']],
                         ['interviewer'])
        self.assertTrue(data['created_at'].endswith('Z'))

    def test_a_refused_room_is_a_400_with_the_message(self):
        message = self.error_of(self.create(skills=['teamwork']), 400,
                                'Bad Request')
        self.assertEqual(message, 'Choose 3 to 6 skills.')
        self.error_of(self.create(level='wizard'), 400, 'Bad Request')
        self.error_of(self.create(length=7), 400, 'Bad Request')
        self.error_of(self.create(language='es'), 400, 'Bad Request')
        self.error_of(self.create(role=''), 400, 'Bad Request')
        self.error_of(self.call('post', '/api/rooms', data='nope'), 400,
                      'Bad Request')
        self.assertEqual(self.count_rooms(), 0)

    def test_the_language_defaults_to_english(self):
        fields = self.room_fields()
        del fields['language']
        response = self.call('post', '/api/rooms', json=fields)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['language'], 'en')

    def test_the_fourth_room_in_a_month_is_refused_with_the_quota_message(
            self):
        for _ in range(3):
            self.assertEqual(self.create().status_code, 201)
        response = self.create()
        message = self.error_of(response, 429, 'Too Many Requests')
        self.assertIn('You have used your 3 practice rooms for this month.',
                      message)
        self.assertTrue(response.headers['Retry-After'].isdigit())
        self.assertEqual(self.count_rooms(), 3)

    def test_the_rooms_of_a_user_are_listed_and_not_anyone_elses(self):
        mine = self.create().get_json()['id']
        theirs = self.create(headers=self.bob_headers).get_json()['id']
        items = self.call('get', '/api/rooms').get_json()['items']
        self.assertEqual([item['id'] for item in items], [mine])
        self.assertNotIn(theirs, [item['id'] for item in items])
        self.assertEqual(items[0]['role'], 'Backend engineer')
        self.assertEqual(items[0]['status'], 'created')
        self.assertIsNone(items[0]['report_status'])

    def test_a_room_is_read_by_its_owner_alone(self):
        room_id = self.create().get_json()['id']
        data = self.call('get', f'/api/rooms/{room_id}').get_json()
        self.assertEqual(data['id'], room_id)
        self.assertEqual(data['question']['number'], 1)
        for headers in (self.bob_headers, self.admin_headers):
            response = self.call('get', f'/api/rooms/{room_id}',
                                 headers=headers)
            self.error_of(response, 404, 'Not Found')
        for bad in (0, room_id + 100, 2 ** 63, 10 ** 30):
            self.error_of(self.call('get', f'/api/rooms/{bad}'), 404,
                          'Not Found')

    def test_a_room_with_no_open_question_is_working(self):
        room_id = self.open_room()
        question = self.pending_question(room_id)
        db.session.add(PracticeTurn(
            room_id=room_id, number=question.number + 1, speaker='user',
            text='MYANSWER-saved', skill=question.skill,
            question_index=1, asked_at=utcnow()))
        self.set_room(room_id, status='in_progress',
                      last_activity_at=utcnow())
        data = self.call('get', f'/api/rooms/{room_id}').get_json()
        self.assertTrue(data['working'])
        self.assertIsNone(data['question'])
        self.assertEqual(data['status'], 'in_progress')

    def test_answering_walks_the_room_to_its_end(self):
        room_id = self.create().get_json()['id']
        number = 1
        for position in range(1, 6):
            response = self.answer(room_id, question_number=number)
            data = response.get_json()
            self.assertEqual(response.status_code, 200, data)
            if position < 5:
                self.assertEqual(data['status'], 'in_progress')
                self.assertEqual(data['question']['question_index'],
                                 position + 1)
                number = data['question']['number']
        self.assertEqual(data['status'], 'completed')
        self.assertIsNone(data['question'])
        self.assertFalse(data['working'])
        self.assertEqual(data['message'], 'This room is finished.')
        self.assertEqual(len([turn for turn in data['turns']
                              if turn['speaker'] == 'user']), 5)
        self.assertTrue(data['completed_at'].endswith('Z'))
        self.error_of(self.answer(room_id), 409, 'Conflict')

    def test_a_bad_answer_is_refused(self):
        room_id = self.create().get_json()['id']
        self.assertEqual(self.error_of(
            self.answer(room_id, text='   '), 400, 'Bad Request'),
            'Write an answer.')
        self.error_of(self.call('post', f'/api/rooms/{room_id}/answer',
                                json={}), 400, 'Bad Request')
        self.error_of(self.call('post', f'/api/rooms/{room_id}/answer',
                                data='nope'), 400, 'Bad Request')
        self.error_of(self.answer(room_id, text='y' * 2001), 400,
                      'Bad Request')
        self.error_of(self.answer(room_id, question_number=7), 409,
                      'Conflict')
        self.assertEqual(len(self.turns(room_id)), 1)

    def test_an_answer_is_a_404_for_anyone_but_the_owner(self):
        room_id = self.create().get_json()['id']
        for headers in (self.bob_headers, self.admin_headers):
            response = self.call(
                'post', f'/api/rooms/{room_id}/answer', headers=headers,
                json={'text': 'MYANSWER'})
            self.error_of(response, 404, 'Not Found')
        self.assertEqual(len(self.turns(room_id)), 1)

    def test_finishing_needs_an_answer_and_works_once(self):
        room_id = self.create().get_json()['id']
        url = f'/api/rooms/{room_id}/finish'
        self.error_of(self.call('post', url), 409, 'Conflict')
        self.answer(room_id)
        response = self.call('post', url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['status'], 'completed')
        self.error_of(self.call('post', url), 409, 'Conflict')
        self.error_of(self.call('post', url, headers=self.bob_headers), 404,
                      'Not Found')

    def test_the_report_of_an_open_room_is_a_409(self):
        room_id = self.create().get_json()['id']
        message = self.error_of(
            self.call('get', f'/api/rooms/{room_id}/report'), 409,
            'Conflict')
        self.assertEqual(message, 'Finish the room to get its report.')

    def test_a_pending_report_says_so_and_has_the_answers(self):
        room_id = self.finished_room()
        data = self.call('get', f'/api/rooms/{room_id}/report').get_json()
        self.assertEqual(data['status'], 'pending')
        self.assertEqual(data['message'], 'Your report is being prepared.')
        self.assertIsNone(data['overall'])
        self.assertIsNone(data['share'])
        self.assertEqual([group['skill'] for group in data['answers']],
                         SKILLS_OF_THREE)
        self.assertEqual(data['answers'][0]['label'], 'Communication')
        self.assertEqual(
            [answer['number'] for answer in data['answers'][0]['answers']],
            [2, 8])

    def test_with_no_key_the_report_is_ai_scoring_unavailable(self):
        room_id = self.finished_room()
        scoring.score_pending()
        data = self.call('get', f'/api/rooms/{room_id}/report').get_json()
        self.assertEqual(data['status'], 'unavailable')
        self.assertEqual(data['message'], 'AI scoring unavailable')
        self.assertTrue(data['retryable'])
        self.assertEqual(data['skills'], [])
        self.assertEqual(len(data['answers']), 3)
        self.assertEqual(data['answers'][0]['answers'][0]['text'],
                         self.turn_text(room_id, 2))

    def test_a_scored_report_has_the_scores_and_cited_turns(self):
        room_id = self.scored_room()
        response = self.call('get', f'/api/rooms/{room_id}/report')
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['overall'], 4.0)
        self.assertEqual([skill['score'] for skill in data['skills']],
                         [4, 5, 3])
        self.assertEqual(data['skills'][0]['label'], 'Communication')
        self.assertEqual(data['skills'][0]['evidence'], [2, 8])
        self.assertEqual(data['strengths'][0],
                         {'text': 'STRENGTH-ONE', 'turns': [2]})
        self.assertIsNone(data['share'])
        for headers in (self.bob_headers, self.admin_headers):
            self.error_of(self.call(
                'get', f'/api/rooms/{room_id}/report', headers=headers),
                404, 'Not Found')

    def test_a_report_is_shared_unshared_and_the_link_stops_working(self):
        room_id = self.scored_room()
        url = f'/api/rooms/{room_id}/share'
        response = self.call('post', url)
        data = response.get_json()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(data['room_id'], room_id)
        self.assertTrue(data['url'].endswith(
            f'/practice/shared/{data["token"]}'))
        self.assertIsNone(data['post_id'])
        visitor = self.app.test_client()
        self.assertEqual(
            visitor.get(f'/r/{data["token"]}').status_code, 200)
        again = self.call('post', url)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()['token'], data['token'])
        report = self.call('get', f'/api/rooms/{room_id}/report').get_json()
        self.assertEqual(report['share']['token'], data['token'])
        self.assertEqual(self.call('delete', url).status_code, 204)
        self.assertEqual(
            visitor.get(f'/r/{data["token"]}').status_code, 404)
        self.error_of(self.call('delete', url), 404, 'Not Found')
        report = self.call('get', f'/api/rooms/{room_id}/report').get_json()
        self.assertIsNone(report['share'])

    def test_share_as_post_posts_the_link(self):
        room_id = self.scored_room()
        response = self.call('post', f'/api/rooms/{room_id}/share',
                             json={'as_post': True})
        data = response.get_json()
        self.assertEqual(response.status_code, 201)
        post = db.session.get(Post, data['post_id'])
        self.assertEqual(post.user_id, self.alice_id)
        self.assertIn(data['url'], post.body)
        again = self.call('post', f'/api/rooms/{room_id}/share',
                          json={'as_post': True}).get_json()
        self.assertEqual(again['post_id'], data['post_id'])

    def test_as_post_has_to_be_a_boolean(self):
        room_id = self.scored_room()
        self.error_of(self.call('post', f'/api/rooms/{room_id}/share',
                                json={'as_post': 'yes'}), 400, 'Bad Request')
        self.error_of(self.call('post', f'/api/rooms/{room_id}/share',
                                data='nope'), 400, 'Bad Request')
        self.assertEqual(self.live_shares(room_id), [])

    def test_only_a_scored_report_of_your_own_can_be_shared(self):
        room_id = self.finished_room()
        message = self.error_of(
            self.call('post', f'/api/rooms/{room_id}/share'), 409,
            'Conflict')
        self.assertEqual(message, 'Only a scored report can be shared.')
        scored = self.scored_room()
        for headers in (self.bob_headers, self.admin_headers):
            for method in ('post', 'delete'):
                self.error_of(self.call(
                    method, f'/api/rooms/{scored}/share', headers=headers),
                    404, 'Not Found')
        self.assertEqual(self.live_shares(scored), [])

    def test_my_practice_is_the_quota_the_rooms_and_the_scores(self):
        empty = self.call('get', '/api/me/practice').get_json()
        self.assertEqual(empty['quota']['limit'], 3)
        self.assertEqual(empty['quota']['remaining'], 3)
        self.assertEqual((empty['rooms'], empty['scores']), ([], []))
        room_id = self.scored_room()
        data = self.call('get', '/api/me/practice').get_json()
        self.assertEqual((data['quota']['used'], data['quota']['remaining']),
                         (1, 2))
        self.assertEqual(data['rooms'][0]['id'], room_id)
        self.assertEqual(data['rooms'][0]['overall'], 4.0)
        self.assertEqual(data['rooms'][0]['report_status'], 'ok')
        scores = {entry['skill']: entry for entry in data['scores']}
        self.assertEqual(scores['communication']['label'], 'Communication')
        self.assertEqual(scores['communication']['points'][0]['score'], 4)
        self.assertEqual(scores['communication']['points'][0]['room_id'],
                         room_id)

    def test_an_admin_sets_a_quota(self):
        url = f'/api/admin/users/{self.alice_id}/practice-quota'
        response = self.call('put', url, headers=self.admin_headers,
                             json={'limit': 5})
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual((data['user_id'], data['limit'], data['remaining']),
                         (self.alice_id, 5, 5))
        self.assertEqual(self.user_of(self.alice_id).practice_quota, 5)
        response = self.call('put', url, headers=self.admin_headers,
                             json={'limit': '7'})
        self.assertEqual(response.get_json()['limit'], 7)
        response = self.call('put', url, headers=self.admin_headers,
                             json={'limit': None})
        self.assertEqual(response.get_json()['limit'], 3)
        self.assertIsNone(self.user_of(self.alice_id).practice_quota)
        logged = db.session.scalars(sa.select(AuditLog).where(
            AuditLog.action == 'practice_quota_set')).all()
        self.assertEqual(len(logged), 3)

    def test_a_quota_of_zero_closes_the_door(self):
        self.call('put', f'/api/admin/users/{self.alice_id}/practice-quota',
                  headers=self.admin_headers, json={'limit': 0})
        self.error_of(self.create(), 429, 'Too Many Requests')
        self.assertEqual(self.count_rooms(), 0)

    def test_only_an_admin_sets_a_quota_and_a_bad_one_is_refused(self):
        url = f'/api/admin/users/{self.bob_id}/practice-quota'
        self.error_of(self.call('put', url, json={'limit': 9}), 403,
                      'Forbidden')
        self.error_of(self.call(
            'put', '/api/admin/users/99999999999999999999/practice-quota',
            json={'limit': 9}), 403, 'Forbidden')
        for body in ({'limit': 'many'}, {'limit': -1}, {'limit': 1001},
                     {'limit': 2.5}, {'limit': True}, {}):
            self.error_of(self.call('put', url, headers=self.admin_headers,
                                    json=body), 400, 'Bad Request')
        self.error_of(self.call('put', url, headers=self.admin_headers,
                                data='nope'), 400, 'Bad Request')
        self.assertIsNone(self.user_of(self.bob_id).practice_quota)

    def test_a_user_that_does_not_exist_is_a_404(self):
        for user_id in (self.admin_id + 100, 0, 2 ** 63, 10 ** 30):
            self.error_of(self.call(
                'put', f'/api/admin/users/{user_id}/practice-quota',
                headers=self.admin_headers, json={'limit': 4}), 404,
                'Not Found')


class ProxyTimeoutCase(unittest.TestCase):
    ROOT = os.path.dirname(os.path.abspath(__file__))
    GEMINI_PATHS = ('/practice/new', '/practice/12/answer', '/api/rooms',
                    '/api/rooms/12/answer')
    QUICK_PATHS = ('/practice', '/practice/12', '/practice/12/finish',
                   '/practice/12/share', '/api/rooms/12', '/api/me/practice')

    def read(self, *parts):
        with open(os.path.join(self.ROOT, *parts), encoding='utf-8') as handle:
            return handle.read()

    def practice_location(self):
        """The pattern and the read timeout of the nginx location that holds
        the practice paths."""
        locations = re.findall(
            r'location ~ (\S+) \{[^}]*proxy_read_timeout (\d+)s;',
            self.read('deployment', 'nginx', 'microblog'))
        found = [(re.compile(pattern), int(seconds))
                 for pattern, seconds in locations if 'practice' in pattern]
        self.assertEqual(len(found), 1)
        return found[0]

    def test_nginx_waits_longer_than_the_server_for_the_calls_to_gemini(self):
        pattern, seconds = self.practice_location()
        self.assertGreater(seconds, REQUEST_SECONDS)
        for path in self.GEMINI_PATHS:
            self.assertIsNotNone(pattern.match(path), path)

    def test_the_longer_wait_is_for_those_calls_alone(self):
        pattern, seconds = self.practice_location()
        self.assertGreater(seconds, 0)
        for path in self.QUICK_PATHS:
            self.assertIsNone(pattern.match(path), path)

    def test_gunicorn_waits_longer_than_the_server_wherever_it_boots(self):
        for parts in (('boot.sh',), ('Procfile',),
                      ('deployment', 'supervisor', 'microblog.conf')):
            found = re.search(r'--timeout (\d+)\b', self.read(*parts))
            self.assertIsNotNone(found, parts)
            self.assertGreater(int(found.group(1)), REQUEST_SECONDS, parts)


if __name__ == '__main__':
    unittest.main(verbosity=2)
