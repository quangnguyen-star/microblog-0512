#!/usr/bin/env python
from datetime import timedelta
import html
import re
import unittest
from unittest import mock
from urllib.parse import urlsplit
from flask import url_for
import sqlalchemy as sa
from app import create_app, db
from app.events import service
from app.ics import build_ics
from app.models import Event, EventRsvp, Notice, User
from app.moderation import utcnow
from config import Config

COUNTRIES = [('DE', 'Germany'), ('VN', 'Vietnam')]
NAMES = ('alice', 'bob', 'carol', 'dave', 'erin', 'frank', 'zed')
HOST_BUTTONS = ('event-edit', 'event-publish', 'event-cancel',
                'event-delete')
RSVP_BUTTONS = ('rsvp-going', 'rsvp-maybe', 'rsvp-not_going')
NOT_TAKING_ANSWERS = 'This event is not taking answers.'
PAST_START = ('The start time has passed. Edit the date before '
              'publishing.')
CSRF_REFUSED = 'The form has expired. Reload the page and try again.'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


def row_text(page, testid):
    match = re.search(
        r'data-testid="%s"[^>]*>\s*([^<]*?)\s*<' % re.escape(testid), page)
    return html.unescape(match.group(1)) if match else None


def heading(page):
    """The whole text of the h1, tags removed, so anything rendered inside
    the heading becomes part of its accessible name and shows here."""
    match = re.search(r'<h1[^>]*>(.*?)</h1>', page, re.S)
    if match is None:
        return None
    return html.unescape(re.sub(r'<[^>]*>', '', match.group(1)).strip())


def testids(page):
    return set(re.findall(r'data-testid="([^"]*)"', page))


def tag_of(page, testid):
    match = re.search(r'<[^>]*data-testid="%s"[^>]*>' % re.escape(testid),
                      page)
    return match.group(0) if match else None


def href_of(tag):
    return re.search(r'href="([^"]*)"', tag).group(1)


def path_of(response):
    return urlsplit(response.headers['Location']).path


class EventPageBase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        with self.app.app_context():
            db.create_all()
            for name in NAMES:
                user = User(username=name, email=name + '@example.com')
                user.set_password('cat')
                db.session.add(user)
            db.session.commit()
        self.clients = {}
        patcher = mock.patch('app.countries.get_countries',
                             return_value=COUNTRIES)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch('app.main.event_page_routes.holiday_message',
                             return_value=None)
        self.holiday = patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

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

    def fields(self, **overrides):
        start = utcnow() + timedelta(days=3)
        data = {
            'title': 'Rooftop meetup',
            'description': 'Bring snacks',
            'place': 'The roof',
            'country': 'DE',
            'date': start.strftime('%Y-%m-%d'),
            'start_time': '10:00',
        }
        data.update(overrides)
        return data

    def make_event(self, creator='alice', publish=True, **overrides):
        with self.app.app_context():
            event = service.create_event(
                self.user(creator), self.fields(**overrides),
                publish=publish)
            return event.id

    def move_to_the_past(self, event_id, days_ago=1):
        with self.app.app_context():
            event = db.session.get(Event, event_id)
            event.starts_at = utcnow() - timedelta(days=days_ago, hours=3)
            event.ends_at = event.starts_at + timedelta(hours=3)
            db.session.commit()

    def answer(self, username, event_id, status):
        with self.app.app_context():
            service.set_rsvp(self.user(username),
                             db.session.get(Event, event_id), status)

    def uid(self, username):
        with self.app.app_context():
            return self.user(username).id

    def statuses(self, event_id):
        with self.app.app_context():
            rows = db.session.execute(
                sa.select(User.username, EventRsvp.status)
                .join(EventRsvp, EventRsvp.user_id == User.id)
                .where(EventRsvp.event_id == event_id))
            return {name: status for name, status in rows}

    def list_path(self):
        with self.app.test_request_context():
            return url_for('main.events')

    def event_status(self, event_id):
        with self.app.app_context():
            event = db.session.get(Event, event_id)
            return event.status if event else None

    def notice_counts(self, kind):
        with self.app.app_context():
            rows = db.session.execute(
                sa.select(User.username, sa.func.count())
                .join(Notice, Notice.user_id == User.id)
                .where(Notice.kind == kind).group_by(User.username))
            return {name: count for name, count in rows}

    def page(self, username, event_id, expect=200):
        response = self.client_of(username).get('/events/%d' % event_id)
        self.assertEqual(response.status_code, expect)
        return response.get_data(as_text=True)

    def flashes(self, client):
        with client.session_transaction() as session:
            return [message for _, message in session.get('_flashes', [])]

    def post(self, username, event_id, action, **data):
        return self.client_of(username).post(
            '/events/%d/%s' % (event_id, action), data=data)

    def assert_redirect_with_flash(self, response, event_id, username,
                                   message, path=None):
        self.assertEqual(response.status_code, 302)
        self.assertEqual(path_of(response), path or '/events/%d' % event_id)
        self.assertEqual(self.flashes(self.client_of(username)), [message])


class PageContentCase(EventPageBase):
    def test_the_page_shows_the_event(self):
        event_id = self.make_event(end_time='12:30')
        with self.app.app_context():
            day = db.session.get(Event, event_id).starts_at.strftime(
                '%Y-%m-%d')
        page = self.page('bob', event_id)
        self.assertEqual(heading(page), 'Rooftop meetup')
        self.assertEqual(row_text(page, 'event-status'), 'Published')
        self.assertEqual(row_text(page, 'event-when'),
                         '%s 10:00 UTC to 12:30 UTC' % day)
        self.assertEqual(row_text(page, 'event-place'), 'The roof')
        self.assertEqual(row_text(page, 'event-country'), 'Germany')
        self.assertEqual(row_text(page, 'event-description'), 'Bring snacks')
        self.assertEqual(row_text(page, 'event-host'), 'alice')
        self.assertEqual(href_of(tag_of(page, 'event-host')), '/user/alice')
        self.assertNotIn('event-banner', testids(page))

    def test_the_heading_is_the_title_and_the_status_is_outside_it(self):
        event_id = self.make_event()
        page = self.page('bob', event_id)
        inner = re.search(r'<h1[^>]*>(.*?)</h1>', page, re.S).group(1)
        self.assertEqual(inner.strip(), 'Rooftop meetup')
        self.assertEqual(heading(page), 'Rooftop meetup')
        self.assertEqual(row_text(page, 'event-status'), 'Published')

    def test_the_time_has_no_end_when_none_was_given(self):
        event_id = self.make_event()
        with self.app.app_context():
            day = db.session.get(Event, event_id).starts_at.strftime(
                '%Y-%m-%d')
        page = self.page('bob', event_id)
        self.assertEqual(row_text(page, 'event-when'),
                         '%s 10:00 UTC' % day)

    def test_an_unknown_country_code_is_shown_as_it_is(self):
        event_id = self.make_event()
        with self.app.app_context():
            db.session.get(Event, event_id).country = 'ZZ'
            db.session.commit()
        self.assertEqual(row_text(self.page('bob', event_id),
                                  'event-country'), 'ZZ')

    def test_an_event_without_a_country_has_no_country_line(self):
        event_id = self.make_event()
        with self.app.app_context():
            db.session.get(Event, event_id).country = None
            db.session.commit()
        page = self.page('bob', event_id)
        self.assertNotIn('event-country', testids(page))
        self.holiday.assert_called_once()
        self.assertIsNone(self.holiday.call_args.args[1])

    def test_the_cohosts_are_listed_with_links(self):
        event_id = self.make_event(cohosts=['erin', 'dave'])
        page = self.page('bob', event_id)
        self.assertIn('event-cohosts', testids(page))
        for name in ('erin', 'dave'):
            tag = 'event-cohost-%d' % self.uid(name)
            self.assertIn(tag, testids(page))
            self.assertRegex(
                page, r'data-testid="%s"[^>]*>\s*<a href="/user/%s">%s</a>'
                % (tag, name, name))
        self.assertLess(page.index('/user/dave'), page.index('/user/erin'))

    def test_an_event_without_cohosts_has_no_cohost_list(self):
        event_id = self.make_event()
        self.assertNotIn('event-cohosts', testids(self.page('bob', event_id)))

    def test_text_from_a_user_is_escaped(self):
        event_id = self.make_event(
            title='<b>Loud</b>', place='<i>Here</i>',
            description='<script>alert(1)</script>')
        page = self.page('bob', event_id)
        self.assertNotIn('<b>Loud</b>', page)
        self.assertNotIn('<i>Here</i>', page)
        self.assertNotIn('<script>alert(1)</script>', page)
        self.assertEqual(heading(page), '<b>Loud</b>')
        self.assertEqual(row_text(page, 'event-place'), '<i>Here</i>')

    def test_the_holiday_line_shows_the_message_for_the_start_date(self):
        event_id = self.make_event()
        self.holiday.return_value = '2031-01-01 is New Year in Germany'
        page = self.page('bob', event_id)
        self.assertEqual(row_text(page, 'event-holiday'),
                         '2031-01-01 is New Year in Germany')
        with self.app.app_context():
            starts_at = db.session.get(Event, event_id).starts_at
        self.holiday.assert_called_once_with(starts_at.date(), 'DE')

    def test_there_is_no_holiday_line_without_a_holiday(self):
        event_id = self.make_event()
        self.assertNotIn('event-holiday',
                         testids(self.page('bob', event_id)))

    def test_the_counts_and_the_going_list_match_the_answers(self):
        event_id = self.make_event()
        self.answer('bob', event_id, 'going')
        self.answer('carol', event_id, 'going')
        self.answer('dave', event_id, 'maybe')
        self.answer('erin', event_id, 'not_going')
        self.answer('frank', event_id, 'not_going')
        page = self.page('zed', event_id)
        self.assertEqual(row_text(page, 'count-going'), '2')
        self.assertEqual(row_text(page, 'count-maybe'), '1')
        self.assertEqual(row_text(page, 'count-not_going'), '2')
        self.assertEqual(row_text(page, 'count-waitlist'), '0')
        going = sorted(i for i in testids(page)
                       if i.startswith('going-user-'))
        self.assertEqual(going, sorted(
            'going-user-%d' % self.uid(name) for name in ('bob', 'carol')))
        for name in ('bob', 'carol'):
            self.assertRegex(
                page, r'data-testid="going-user-%d"[^>]*>\s*<a href="/user/'
                r'%s">%s</a>' % (self.uid(name), name, name))
        self.assertNotIn('going-empty', testids(page))

    def test_an_empty_going_list_says_nobody_yet(self):
        event_id = self.make_event()
        self.answer('bob', event_id, 'maybe')
        page = self.page('zed', event_id)
        self.assertIn('going-list', testids(page))
        self.assertEqual(row_text(page, 'going-empty'), 'Nobody yet.')
        self.assertFalse(any(i.startswith('going-user-')
                             for i in testids(page)))
        self.assertEqual(row_text(page, 'count-going'), '0')

    def test_my_answer_is_shown_for_every_answer(self):
        event_id = self.make_event()
        self.assertEqual(row_text(self.page('bob', event_id), 'my-rsvp'),
                         'You have not answered.')
        for status, text in (('going', 'Going'), ('maybe', 'Maybe'),
                             ('not_going', 'Not going')):
            self.answer('bob', event_id, status)
            self.assertEqual(row_text(self.page('bob', event_id), 'my-rsvp'),
                             text)
        self.assertEqual(row_text(self.page('carol', event_id), 'my-rsvp'),
                         'You have not answered.')

    def test_going_beyond_the_capacity_is_waitlisted_with_a_position(self):
        event_id = self.make_event(capacity=2)
        for name in ('bob', 'carol', 'dave', 'erin'):
            self.answer(name, event_id, 'going')
        self.assertEqual(row_text(self.page('bob', event_id), 'my-rsvp'),
                         'Going')
        self.assertEqual(row_text(self.page('dave', event_id), 'my-rsvp'),
                         'Waitlisted (position 1)')
        page = self.page('erin', event_id)
        self.assertEqual(row_text(page, 'my-rsvp'), 'Waitlisted (position 2)')
        self.assertEqual(row_text(page, 'count-waitlist'), '2')
        self.assertEqual(row_text(page, 'count-going'), '2')
        self.assertNotIn('going-user-%d' % self.uid('erin'), testids(page))
        self.assertNotIn('going-user-%d' % self.uid('dave'), testids(page))

    def test_a_draft_page_is_a_404_for_everyone_but_the_hosts(self):
        event_id = self.make_event(publish=False, cohosts=['erin'])
        self.page('bob', event_id, expect=404)
        self.page('zed', event_id, expect=404)
        self.page('alice', event_id)
        self.page('erin', event_id)

    def test_an_unknown_event_is_a_404(self):
        self.page('bob', 999, expect=404)

    def test_an_event_id_beyond_the_database_range_is_a_404(self):
        self.page('bob', 2 ** 63, expect=404)
        self.page('bob', 2 ** 63 - 1, expect=404)
        self.page('bob', 0, expect=404)

    def test_the_page_needs_a_login(self):
        event_id = self.make_event()
        client = self.app.test_client()
        response = client.get('/events/%d' % event_id)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        for action in ('rsvp', 'publish', 'cancel', 'delete'):
            response = client.post('/events/%d/%s' % (event_id, action))
            self.assertEqual(response.status_code, 302)
            self.assertIn('/auth/login', response.headers['Location'])
        response = client.get('/events/%d/event.ics' % event_id)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        self.assertEqual(self.statuses(event_id), {})
        self.assertEqual(self.event_status(event_id), 'published')


class BannerCase(EventPageBase):
    def test_a_published_event_has_no_banner_and_takes_answers(self):
        event_id = self.make_event()
        page = self.page('bob', event_id)
        self.assertEqual(row_text(page, 'event-status'), 'Published')
        self.assertNotIn('event-banner', testids(page))
        for button in RSVP_BUTTONS:
            self.assertIn(button, testids(page))

    def test_a_draft_says_only_the_hosts_can_see_it(self):
        event_id = self.make_event(publish=False)
        page = self.page('alice', event_id)
        self.assertEqual(row_text(page, 'event-status'), 'Draft')
        self.assertEqual(row_text(page, 'event-banner'),
                         'This is a draft. Only the hosts can see it.')
        for button in RSVP_BUTTONS:
            self.assertNotIn(button, testids(page))

    def test_a_cancelled_event_says_so(self):
        event_id = self.make_event()
        self.assertEqual(
            self.post('alice', event_id, 'cancel').status_code, 302)
        page = self.page('bob', event_id)
        self.assertEqual(row_text(page, 'event-status'), 'Cancelled')
        self.assertEqual(row_text(page, 'event-banner'),
                         'This event was cancelled.')
        for button in RSVP_BUTTONS:
            self.assertNotIn(button, testids(page))

    def test_an_ended_event_says_so(self):
        event_id = self.make_event()
        self.move_to_the_past(event_id)
        page = self.page('bob', event_id)
        self.assertEqual(row_text(page, 'event-status'), 'Ended')
        self.assertEqual(row_text(page, 'event-banner'),
                         'This event has ended.')
        for button in RSVP_BUTTONS:
            self.assertNotIn(button, testids(page))


class RsvpCase(EventPageBase):
    def test_the_buttons_are_submit_buttons_of_one_form(self):
        event_id = self.make_event()
        page = self.page('bob', event_id)
        form = re.search(
            r'<form[^>]*action="/events/%d/rsvp"[^>]*>(.*?)</form>'
            % event_id, page, re.S)
        self.assertIsNotNone(form)
        for button, value, label in (
                ('rsvp-going', 'going', 'Going'),
                ('rsvp-maybe', 'maybe', 'Maybe'),
                ('rsvp-not_going', 'not_going', 'Not going')):
            self.assertRegex(
                form.group(1),
                r'<button type="submit" name="status" value="%s"[^>]*'
                r'data-testid="%s">\s*%s\s*</button>'
                % (value, button, label))

    def test_an_answer_is_saved_and_flashed(self):
        event_id = self.make_event()
        response = self.post('bob', event_id, 'rsvp', status='going')
        self.assert_redirect_with_flash(response, event_id, 'bob',
                                        'Your answer was saved.')
        self.assertEqual(self.statuses(event_id), {'bob': 'going'})
        page = self.page('bob', event_id)
        self.assertEqual(row_text(page, 'my-rsvp'), 'Going')
        self.assertEqual(row_text(page, 'count-going'), '1')

    def test_an_answer_can_be_changed(self):
        event_id = self.make_event()
        for status, text in (('going', 'Going'), ('maybe', 'Maybe'),
                             ('not_going', 'Not going')):
            response = self.post('bob', event_id, 'rsvp', status=status)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.statuses(event_id), {'bob': status})
            page = self.page('bob', event_id)
            self.assertEqual(row_text(page, 'my-rsvp'), text)
        self.assertEqual(row_text(page, 'count-going'), '0')
        self.assertEqual(row_text(page, 'count-not_going'), '1')

    def test_going_beyond_the_capacity_through_the_page_waitlists(self):
        event_id = self.make_event(capacity=1)
        self.post('bob', event_id, 'rsvp', status='going')
        self.post('carol', event_id, 'rsvp', status='going')
        self.assertEqual(self.statuses(event_id),
                         {'bob': 'going', 'carol': 'waitlist'})
        page = self.page('carol', event_id)
        self.assertEqual(row_text(page, 'my-rsvp'), 'Waitlisted (position 1)')
        self.assertEqual(row_text(page, 'count-waitlist'), '1')

    def test_a_place_that_frees_up_goes_to_the_first_in_line(self):
        event_id = self.make_event(capacity=1)
        self.post('bob', event_id, 'rsvp', status='going')
        self.post('carol', event_id, 'rsvp', status='going')
        self.post('bob', event_id, 'rsvp', status='not_going')
        self.assertEqual(row_text(self.page('carol', event_id), 'my-rsvp'),
                         'Going')
        self.assertEqual(self.notice_counts('event_waitlist_promoted'),
                         {'carol': 1})

    def test_a_missing_or_unknown_answer_is_flashed_and_not_saved(self):
        event_id = self.make_event()
        for data in ({}, {'status': 'waitlist'}, {'status': 'bogus'}):
            response = self.post('bob', event_id, 'rsvp', **data)
            self.assert_redirect_with_flash(
                response, event_id, 'bob',
                'Answer going, maybe or not going.')
            self.page('bob', event_id)
        self.assertEqual(self.statuses(event_id), {})

    def test_a_forced_answer_is_refused_unless_the_event_is_published(self):
        draft = self.make_event(publish=False)
        cancelled = self.make_event()
        self.post('alice', cancelled, 'cancel')
        ended = self.make_event()
        self.move_to_the_past(ended)
        for event_id, username in ((draft, 'alice'), (cancelled, 'bob'),
                                   (ended, 'bob')):
            self.page(username, event_id)
            response = self.post(username, event_id, 'rsvp', status='going')
            self.assert_redirect_with_flash(response, event_id, username,
                                            NOT_TAKING_ANSWERS)
            self.assertEqual(self.statuses(event_id), {})
            page = self.page(username, event_id)
            self.assertEqual(row_text(page, 'my-rsvp'),
                             'You have not answered.')

    def test_the_flashed_refusal_shows_on_the_page(self):
        event_id = self.make_event()
        self.move_to_the_past(event_id)
        client = self.client_of('bob')
        response = client.post('/events/%d/rsvp' % event_id,
                               data={'status': 'going'},
                               follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(NOT_TAKING_ANSWERS, response.get_data(as_text=True))

    def test_an_answer_to_an_unknown_event_or_someone_elses_draft_is_404(self):
        draft = self.make_event(publish=False)
        response = self.post('bob', 999, 'rsvp', status='going')
        self.assertEqual(response.status_code, 404)
        response = self.post('bob', draft, 'rsvp', status='going')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.statuses(draft), {})


class HostButtonsCase(EventPageBase):
    def buttons(self, username, event_id):
        return {testid for testid in testids(self.page(username, event_id))
                if testid in HOST_BUTTONS}

    def test_the_creator_of_a_draft_can_edit_publish_and_delete(self):
        event_id = self.make_event(publish=False)
        self.assertEqual(self.buttons('alice', event_id),
                         {'event-edit', 'event-publish', 'event-delete'})

    def test_the_creator_of_a_published_event_can_edit_and_cancel(self):
        event_id = self.make_event()
        self.assertEqual(self.buttons('alice', event_id),
                         {'event-edit', 'event-cancel'})

    def test_the_creator_of_a_cancelled_event_can_only_delete(self):
        event_id = self.make_event()
        self.post('alice', event_id, 'cancel')
        self.assertEqual(self.buttons('alice', event_id), {'event-delete'})

    def test_the_creator_of_an_ended_event_has_no_host_buttons(self):
        event_id = self.make_event()
        self.move_to_the_past(event_id)
        self.assertEqual(self.buttons('alice', event_id), set())

    def test_a_cohost_can_edit_and_publish_but_never_cancel_or_delete(self):
        draft = self.make_event(publish=False, cohosts=['erin'])
        published = self.make_event(cohosts=['erin'])
        self.assertEqual(self.buttons('erin', draft),
                         {'event-edit', 'event-publish'})
        self.assertEqual(self.buttons('erin', published), {'event-edit'})
        cancelled = self.make_event(cohosts=['erin'])
        self.post('alice', cancelled, 'cancel')
        self.assertEqual(self.buttons('erin', cancelled), set())

    def test_a_guest_has_no_host_buttons(self):
        event_id = self.make_event()
        self.assertEqual(self.buttons('bob', event_id), set())

    def test_the_edit_link_goes_to_the_edit_page(self):
        event_id = self.make_event(publish=False)
        page = self.page('alice', event_id)
        self.assertEqual(href_of(tag_of(page, 'event-edit')),
                         '/events/%d/edit' % event_id)

    def test_the_host_actions_are_buttons_that_post(self):
        event_id = self.make_event(publish=False)
        page = self.page('alice', event_id)
        for action, testid in (('publish', 'event-publish'),
                               ('delete', 'event-delete')):
            self.assertRegex(
                page, r'<form[^>]*method="post"[^>]*action="/events/%d/%s"'
                r'[^>]*>\s*<button type="submit"[^>]*data-testid="%s"'
                % (event_id, action, testid))
        published = self.make_event()
        page = self.page('alice', published)
        self.assertRegex(
            page, r'<form[^>]*method="post"[^>]*action="/events/%d/cancel"'
            r'[^>]*>\s*<button type="submit"[^>]*data-testid="event-cancel"'
            % published)

    def test_add_to_calendar_is_shown_for_every_event_the_viewer_sees(self):
        published = self.make_event()
        draft = self.make_event(publish=False)
        cancelled = self.make_event()
        self.post('alice', cancelled, 'cancel')
        ended = self.make_event()
        self.move_to_the_past(ended)
        for username, event_id in (('bob', published), ('alice', draft),
                                   ('bob', cancelled), ('bob', ended)):
            page = self.page(username, event_id)
            self.assertEqual(row_text(page, 'add-to-calendar'),
                             'Add to calendar')
            self.assertEqual(href_of(tag_of(page, 'add-to-calendar')),
                             '/events/%d/event.ics' % event_id)


class HostActionsCase(EventPageBase):
    def test_publish_flashes_and_publishes(self):
        event_id = self.make_event(publish=False)
        response = self.post('alice', event_id, 'publish')
        self.assert_redirect_with_flash(response, event_id, 'alice',
                                        'Event published.')
        self.assertEqual(self.event_status(event_id), 'published')
        self.assertEqual(
            row_text(self.page('bob', event_id), 'event-status'), 'Published')

    def test_a_cohost_can_publish(self):
        event_id = self.make_event(publish=False, cohosts=['erin'])
        response = self.post('erin', event_id, 'publish')
        self.assert_redirect_with_flash(response, event_id, 'erin',
                                        'Event published.')
        self.assertEqual(self.event_status(event_id), 'published')

    def test_publishing_a_draft_whose_start_has_passed_is_flashed(self):
        event_id = self.make_event(publish=False)
        self.move_to_the_past(event_id)
        response = self.post('alice', event_id, 'publish')
        self.assert_redirect_with_flash(response, event_id, 'alice',
                                        PAST_START)
        self.assertEqual(self.event_status(event_id), 'draft')

    def test_publishing_twice_is_flashed_as_a_conflict(self):
        event_id = self.make_event(publish=False)
        self.post('alice', event_id, 'publish')
        self.page('alice', event_id)
        response = self.post('alice', event_id, 'publish')
        self.assert_redirect_with_flash(response, event_id, 'alice',
                                        'Only a draft can be published.')

    def test_a_guest_cannot_publish(self):
        event_id = self.make_event()
        self.assertEqual(self.post('bob', event_id, 'publish').status_code,
                         403)
        draft = self.make_event(publish=False)
        self.assertEqual(self.post('bob', draft, 'publish').status_code, 404)
        self.assertEqual(self.event_status(draft), 'draft')

    def test_cancel_flashes_cancels_and_notifies_each_responder_once(self):
        event_id = self.make_event()
        self.answer('bob', event_id, 'going')
        self.answer('carol', event_id, 'maybe')
        self.answer('dave', event_id, 'not_going')
        response = self.post('alice', event_id, 'cancel')
        self.assert_redirect_with_flash(response, event_id, 'alice',
                                        'Event cancelled.')
        self.assertEqual(self.event_status(event_id), 'cancelled')
        self.assertEqual(self.notice_counts('event_cancelled'),
                         {'bob': 1, 'carol': 1, 'dave': 1})
        self.post('alice', event_id, 'cancel')
        self.assertEqual(self.notice_counts('event_cancelled'),
                         {'bob': 1, 'carol': 1, 'dave': 1})

    def test_cancelling_twice_is_flashed_as_a_conflict(self):
        event_id = self.make_event()
        self.post('alice', event_id, 'cancel')
        self.page('alice', event_id)
        response = self.post('alice', event_id, 'cancel')
        self.assert_redirect_with_flash(
            response, event_id, 'alice',
            'Only a published event that has not ended can be cancelled.')

    def test_cancelling_a_draft_or_an_ended_event_is_flashed(self):
        draft = self.make_event(publish=False)
        ended = self.make_event()
        self.move_to_the_past(ended)
        message = 'Only a published event that has not ended can be ' \
            'cancelled.'
        for event_id in (draft, ended):
            response = self.post('alice', event_id, 'cancel')
            self.assert_redirect_with_flash(response, event_id, 'alice',
                                            message)
            self.page('alice', event_id)
        self.assertEqual(self.event_status(draft), 'draft')
        self.assertEqual(self.event_status(ended), 'published')

    def test_a_cohost_cannot_cancel_or_delete(self):
        published = self.make_event(cohosts=['erin'])
        draft = self.make_event(publish=False, cohosts=['erin'])
        self.answer('bob', published, 'going')
        self.assertEqual(self.post('erin', published, 'cancel').status_code,
                         403)
        self.assertEqual(self.post('erin', published, 'delete').status_code,
                         403)
        self.assertEqual(self.post('erin', draft, 'delete').status_code, 403)
        self.assertEqual(self.event_status(published), 'published')
        self.assertEqual(self.event_status(draft), 'draft')
        self.assertEqual(self.notice_counts('event_cancelled'), {})

    def test_a_cohost_cannot_cancel_a_cancelled_event(self):
        event_id = self.make_event(cohosts=['erin'])
        self.answer('bob', event_id, 'going')
        self.post('alice', event_id, 'cancel')
        notified = self.notice_counts('event_cancelled')
        self.assertEqual(self.post('erin', event_id, 'cancel').status_code,
                         403)
        self.assertEqual(self.event_status(event_id), 'cancelled')
        self.assertEqual(self.notice_counts('event_cancelled'), notified)
        self.assertEqual(self.flashes(self.client_of('erin')), [])

    def test_a_cohost_cannot_delete_a_cancelled_event(self):
        event_id = self.make_event(cohosts=['erin'])
        self.answer('bob', event_id, 'going')
        self.post('alice', event_id, 'cancel')
        self.assertEqual(self.post('erin', event_id, 'delete').status_code,
                         403)
        self.assertEqual(self.event_status(event_id), 'cancelled')
        self.assertEqual(self.statuses(event_id), {'bob': 'going'})
        self.assertEqual(self.flashes(self.client_of('erin')), [])
        self.page('erin', event_id)

    def test_a_guest_cannot_cancel_or_delete(self):
        event_id = self.make_event()
        self.assertEqual(self.post('bob', event_id, 'cancel').status_code,
                         403)
        self.assertEqual(self.post('bob', event_id, 'delete').status_code,
                         403)
        self.assertEqual(self.event_status(event_id), 'published')

    def test_delete_flashes_deletes_and_goes_to_the_list(self):
        event_id = self.make_event(publish=False)
        response = self.post('alice', event_id, 'delete')
        self.assert_redirect_with_flash(
            response, event_id, 'alice', 'Event deleted.',
            path=self.list_path())
        self.assertIsNone(self.event_status(event_id))
        self.page('alice', event_id, expect=404)

    def test_a_cancelled_event_can_be_deleted_with_its_answers(self):
        event_id = self.make_event()
        self.answer('bob', event_id, 'going')
        self.post('alice', event_id, 'cancel')
        response = self.post('alice', event_id, 'delete')
        self.assert_redirect_with_flash(
            response, event_id, 'alice', 'Event deleted.',
            path=self.list_path())
        self.assertIsNone(self.event_status(event_id))
        self.assertEqual(self.statuses(event_id), {})

    def test_a_published_event_cannot_be_deleted(self):
        event_id = self.make_event()
        response = self.post('alice', event_id, 'delete')
        self.assert_redirect_with_flash(
            response, event_id, 'alice',
            'Only a draft or a cancelled event can be deleted.')
        self.assertEqual(self.event_status(event_id), 'published')

    def test_actions_on_an_unknown_event_are_404(self):
        for action in ('publish', 'cancel', 'delete'):
            self.assertEqual(self.post('alice', 999, action).status_code, 404)

    def test_actions_on_an_event_id_beyond_the_database_range_are_404(self):
        for action in ('rsvp', 'publish', 'cancel', 'delete'):
            response = self.post('alice', 2 ** 63, action, status='going')
            self.assertEqual(response.status_code, 404, action)

    def test_actions_on_someone_elses_draft_are_404(self):
        draft = self.make_event(publish=False)
        for action in ('rsvp', 'publish', 'cancel', 'delete'):
            self.assertEqual(self.post('bob', draft, action).status_code, 404)
        self.assertEqual(self.event_status(draft), 'draft')

    def test_the_action_routes_only_take_post(self):
        event_id = self.make_event()
        for action in ('rsvp', 'publish', 'cancel', 'delete'):
            response = self.client_of('alice').get(
                '/events/%d/%s' % (event_id, action))
            self.assertEqual(response.status_code, 405)


class IcsCase(EventPageBase):
    def get(self, username, event_id):
        return self.client_of(username).get('/events/%d/event.ics' % event_id)

    def test_the_file_is_a_calendar_attachment(self):
        event_id = self.make_event(end_time='12:30')
        response = self.get('bob', event_id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'text/calendar')
        self.assertEqual(response.headers['Content-Disposition'],
                         'attachment; filename="event-%d.ics"' % event_id)
        body = response.get_data()
        self.assertTrue(body.startswith(b'BEGIN:VCALENDAR\r\n'))
        self.assertIn(b'UID:event-%d@microblog\r\n' % event_id, body)
        self.assertIn(b'SUMMARY:Rooftop meetup\r\n', body)
        self.assertIn(b'LOCATION:The roof\\, Germany\r\n', body)
        self.assertNotIn(b'STATUS:CANCELLED', body)

    def test_the_file_is_the_one_the_builder_makes(self):
        event_id = self.make_event()
        with self.app.app_context():
            expected = build_ics(db.session.get(Event, event_id))
        body = self.get('bob', event_id).get_data()
        self.assertEqual(
            [line for line in body.split(b'\r\n')
             if not line.startswith(b'DTSTAMP')],
            [line for line in expected.split(b'\r\n')
             if not line.startswith(b'DTSTAMP')])

    def test_a_cancelled_event_is_marked_in_the_file(self):
        event_id = self.make_event()
        self.post('alice', event_id, 'cancel')
        body = self.get('bob', event_id).get_data()
        self.assertIn(b'STATUS:CANCELLED\r\n', body)

    def test_a_draft_file_is_for_its_hosts_only(self):
        event_id = self.make_event(publish=False, cohosts=['erin'])
        self.assertEqual(self.get('bob', event_id).status_code, 404)
        self.assertEqual(self.get('alice', event_id).status_code, 200)
        self.assertEqual(self.get('erin', event_id).status_code, 200)

    def test_an_unknown_event_has_no_file(self):
        self.assertEqual(self.get('bob', 999).status_code, 404)

    def test_an_event_id_beyond_the_database_range_has_no_file(self):
        self.assertEqual(self.get('bob', 2 ** 63).status_code, 404)


class CsrfCase(EventPageBase):
    config = CsrfConfig

    def client_of(self, username):
        if username not in self.clients:
            client = self.app.test_client()
            with client.session_transaction() as session:
                session['_user_id'] = str(self.uid(username))
            self.clients[username] = client
        return self.clients[username]

    def token_of(self, page):
        return re.search(r'name="csrf_token"[^>]*value="([^"]*)"',
                         page).group(1)

    def test_every_event_form_on_the_page_carries_the_token(self):
        draft = self.make_event(publish=False)
        published = self.make_event()
        for event_id, forms in ((draft, 2), (published, 2)):
            page = self.page('alice', event_id)
            blocks = re.findall(
                r'<form[^>]*action="/events/%d/[^"]*"[^>]*>.*?</form>'
                % event_id, page, re.S)
            self.assertEqual(len(blocks), forms)
            for block in blocks:
                self.assertIn('name="csrf_token"', block)

    def test_an_answer_without_the_token_is_refused_and_not_saved(self):
        event_id = self.make_event()
        response = self.post('bob', event_id, 'rsvp', status='going')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(row_text(response.get_data(as_text=True),
                                  'csrf-error'), CSRF_REFUSED)
        self.assertEqual(self.statuses(event_id), {})

    def test_an_answer_with_the_token_is_saved(self):
        event_id = self.make_event()
        token = self.token_of(self.page('bob', event_id))
        response = self.post('bob', event_id, 'rsvp', status='going',
                             csrf_token=token)
        self.assert_redirect_with_flash(response, event_id, 'bob',
                                        'Your answer was saved.')
        self.assertEqual(self.statuses(event_id), {'bob': 'going'})

    def test_a_host_action_without_the_token_changes_nothing(self):
        event_id = self.make_event(publish=False)
        for action in ('publish', 'delete'):
            response = self.post('alice', event_id, action)
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.event_status(event_id), 'draft')


if __name__ == '__main__':
    unittest.main(verbosity=2)
