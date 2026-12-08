#!/usr/bin/env python
from datetime import date, timedelta
from html import unescape
import re
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit
import sqlalchemy as sa
from app import create_app, db
from app.events import EventError
from app.models import Event, EventRsvp, User
from app.moderation import utcnow
from config import Config

COUNTRIES = [('DE', 'Germany'), ('VN', 'Vietnam')]
DROP = object()
CHANGE_REFUSED = 'This event can no longer be changed.'
CSRF_REFUSED = 'The form has expired. Reload the page and try again.'
HOLIDAY_TEXT = '2030-12-25 is Christmas Day in Germany'


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class PagedConfig(TestConfig):
    POSTS_PER_PAGE = 3


def at_day(days):
    """A whole hour, `days` from now (naive UTC, as the app stores it)."""
    return (utcnow() + timedelta(days=days)).replace(
        minute=0, second=0, microsecond=0)


def form_data(**overrides):
    data = {
        'title': 'Launch party', 'description': 'Bring a friend',
        'date': at_day(30).strftime('%Y-%m-%d'), 'start_time': '10:00',
        'end_time': '', 'place': 'Town Hall', 'country': 'DE',
        'capacity': '', 'cohosts': '', 'action': 'draft'}
    data.update(overrides)
    return {key: value for key, value in data.items() if value is not DROP}


def row_ids(html, prefix='event-row-'):
    return [int(found) for found in
            re.findall(r'data-testid="%s(\d+)"' % prefix, html)]


def has_testid(html, testid):
    return 'data-testid="%s"' % testid in html


def element_text(html, testid):
    match = re.search(
        r'data-testid="%s"[^>]*>\s*(.*?)\s*</(?:div|p|a|span|button)>'
        % re.escape(testid), html, re.S)
    return unescape(match.group(1)) if match else None


def row_html(html, testid):
    match = re.search(r'data-testid="%s">(.*?)</li>' % re.escape(testid),
                      html, re.S)
    return match.group(1) if match else None


def tag_of(html, tag, name):
    match = re.search(r'<%s[^>]*\bname="%s"[^>]*>' % (tag, re.escape(name)),
                      html)
    return match.group(0) if match else None


def input_attr(html, name, attr):
    tag = tag_of(html, 'input', name)
    if tag is None:
        return None
    match = re.search(r'\b%s="([^"]*)"' % attr, tag)
    return unescape(match.group(1)) if match else None


def textarea_value(html, name):
    match = re.search(r'<textarea[^>]*\bname="%s"[^>]*>(.*?)</textarea>'
                      % re.escape(name), html, re.S)
    return unescape(match.group(1)).strip() if match else None


def select_options(html, name):
    block = re.search(r'<select[^>]*\bname="%s"[^>]*>(.*?)</select>'
                      % re.escape(name), html, re.S)
    if block is None:
        return None
    options = []
    for attrs, label in re.findall(r'<option([^>]*)>([^<]*)</option>',
                                   block.group(1)):
        value = re.search(r'value="([^"]*)"', attrs).group(1)
        options.append((value, unescape(label), 'selected' in attrs))
    return options


def selected_value(html, name):
    chosen = [value for value, _, selected in select_options(html, name)
              if selected]
    return chosen[0] if chosen else None


def has_label(html, field_id, text):
    labels = re.findall(r'<label[^>]*\bfor="%s"[^>]*>\s*(.*?)\s*</label>'
                        % re.escape(field_id), html, re.S)
    return any(unescape(label) == text for label in labels)


def pager_href(html, label):
    match = re.search(
        r'<a class="page-link" href="([^"]*)">\s*'
        r'(?:<span[^>]*>[^<]*</span>)?\s*%s' % label, html)
    return unescape(match.group(1)) if match else None


def query_of(href):
    return parse_qs(urlsplit(href).query)


class EventsWebCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(self.config)
        with self.app.app_context():
            db.create_all()
        for name in ('ada', 'ben', 'cy', 'dee'):
            self.add_user(name)
        self.clients = {}
        self.countries = self.patch('app.countries.get_countries', COUNTRIES)
        self.holiday = self.patch('app.holidays.holiday_message', None)

    config = TestConfig

    def patch(self, target, value):
        patcher = mock.patch(target, return_value=value)
        patched = patcher.start()
        self.addCleanup(patcher.stop)
        return patched

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def add_user(self, username):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com')
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()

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

    def add_event(self, creator='ada', title='An event', days=5,
                  status='published', country='DE', place='Town Hall',
                  hours=3, cohosts=(), end_explicit=False, capacity=None):
        starts = at_day(days)
        with self.app.app_context():
            event = Event(
                creator=self.user(creator), title=title, place=place,
                country=country, starts_at=starts,
                ends_at=starts + timedelta(hours=hours), status=status,
                end_explicit=end_explicit, capacity=capacity,
                cohosts=[self.user(name) for name in cohosts])
            db.session.add(event)
            db.session.commit()
            return event.id

    def add_rsvp(self, username, event_id, status='going'):
        with self.app.app_context():
            db.session.add(EventRsvp(event_id=event_id,
                                     user_id=self.user(username).id,
                                     status=status))
            db.session.commit()

    def event(self, event_id):
        event = db.session.get(Event, event_id)
        db.session.refresh(event)
        return event

    def get(self, username, url, status=200):
        response = self.client_of(username).get(url)
        self.assertEqual(response.status_code, status)
        return response

    def html(self, username, url):
        return self.get(username, url).get_data(as_text=True)

    def post(self, username, url, status=200, **data):
        response = self.client_of(username).post(url, data=form_data(**data))
        self.assertEqual(response.status_code, status)
        return response

    def flashes(self, username):
        with self.client_of(username).session_transaction() as session:
            return [tuple(item) for item in session.get('_flashes', [])]

    def event_count(self):
        with self.app.app_context():
            return db.session.scalar(sa.select(sa.func.count(Event.id)))


class AccessCase(EventsWebCase):
    def test_every_page_asks_a_signed_out_visitor_to_sign_in(self):
        client = self.app.test_client()
        event_id = self.add_event()
        for method, url in (
                ('get', '/events'), ('get', '/events/new'),
                ('post', '/events/new'),
                ('get', '/events/%d/edit' % event_id),
                ('post', '/events/%d/edit' % event_id),
                ('get', '/events/holiday?date=2030-12-25&country=DE')):
            with self.subTest(url=url, method=method):
                response = getattr(client, method)(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn('/auth/login', response.headers['Location'])
        self.assertEqual(self.event_count(), 1)


class ListCase(EventsWebCase):
    def test_empty_state(self):
        html = self.html('ada', '/events')
        self.assertIn('<h1>Events</h1>', html)
        self.assertEqual(element_text(html, 'events-empty'),
                         'No events yet.')
        self.assertFalse(has_testid(html, 'events-list'))
        self.assertFalse(has_testid(html, 'my-drafts'))
        self.assertEqual(element_text(html, 'create-event'), 'Create event')
        self.assertIn('href="/events/new"', html)

    def test_upcoming_soonest_first_then_ended_most_recent_first(self):
        later = self.add_event(title='Later', days=9)
        soon = self.add_event(title='Soon', days=2)
        old = self.add_event(title='Old', days=-9)
        recent = self.add_event(title='Recent', days=-3)
        stored_ended = self.add_event(title='Stored ended', days=-6,
                                      status='ended')
        cancelled = self.add_event(title='Cancelled', days=3,
                                   status='cancelled')
        draft = self.add_event(title='Draft', days=4, status='draft')
        html = self.html('ben', '/events')
        self.assertEqual(row_ids(html),
                         [soon, later, recent, stored_ended, old])
        self.assertNotIn('data-testid="event-row-%d"' % cancelled, html)
        self.assertNotIn('data-testid="event-row-%d"' % draft, html)
        self.assertFalse(has_testid(html, 'events-empty'))

    def test_only_an_ended_event_has_the_badge(self):
        upcoming = self.add_event(title='Upcoming', days=2)
        underway = self.add_event(title='Underway', days=0, hours=30)
        ended = self.add_event(title='Ended', days=-3)
        stored = self.add_event(title='Stored', days=-4, status='ended')
        html = self.html('ben', '/events')
        for event_id in (ended, stored):
            self.assertEqual(
                element_text(html, 'event-ended-%d' % event_id), 'Ended')
        for event_id in (upcoming, underway):
            self.assertFalse(has_testid(html, 'event-ended-%d' % event_id))

    def test_a_row_shows_title_link_start_place_and_country(self):
        event_id = self.add_event(title='Garden <b>party</b>', days=4,
                                  country='VN', place='Old Town Square')
        html = self.html('ben', '/events')
        row = row_html(html, 'event-row-%d' % event_id)
        self.assertIn('href="/events/%d"' % event_id, row)
        self.assertIn('Garden &lt;b&gt;party&lt;/b&gt;', row)
        self.assertNotIn('<b>party</b>', row)
        with self.app.app_context():
            starts = self.event(event_id).starts_at
        self.assertIn(starts.strftime('%Y-%m-%d %H:%M') + ' UTC', row)
        self.assertIn('Old Town Square', row)
        self.assertIn('Vietnam', row)

    def test_a_country_outside_the_list_shows_its_code(self):
        event_id = self.add_event(country='FR')
        row = row_html(self.html('ben', '/events'), 'event-row-%d' % event_id)
        self.assertRegex(row, r'<span>\s*FR\s*</span>')

    def test_country_filter(self):
        german = self.add_event(title='German', country='DE')
        vietnamese = self.add_event(title='Vietnamese', country='VN')
        for query in ('country=VN', 'country=vn', 'country=%20VN%20'):
            with self.subTest(query=query):
                html = self.html('ben', '/events?' + query)
                self.assertEqual(row_ids(html), [vietnamese])
                self.assertEqual(selected_value(html, 'country'), 'VN')
        html = self.html('ben', '/events?country=DE')
        self.assertEqual(row_ids(html), [german])
        self.assertEqual(row_ids(self.html('ben', '/events?country=')),
                         [german, vietnamese])
        html = self.html('ben', '/events?country=ZZ')
        self.assertEqual(row_ids(html), [])
        self.assertTrue(has_testid(html, 'events-empty'))

    def test_going_filter_lists_only_events_the_viewer_is_going_to(self):
        going = self.add_event(title='Going', days=2)
        maybe = self.add_event(title='Maybe', days=3)
        waiting = self.add_event(title='Waiting', days=4)
        elsewhere = self.add_event(title='Elsewhere', days=5, country='VN')
        self.add_event(title='Untouched', days=6)
        self.add_rsvp('ben', going)
        self.add_rsvp('ben', maybe, 'maybe')
        self.add_rsvp('ben', waiting, 'waitlist')
        self.add_rsvp('ben', elsewhere)
        self.add_rsvp('cy', maybe)
        html = self.html('ben', '/events?going=1')
        self.assertEqual(row_ids(html), [going, elsewhere])
        self.assertIn('checked', tag_of(html, 'input', 'going'))
        html = self.html('ben', '/events?going=1&country=DE')
        self.assertEqual(row_ids(html), [going])
        self.assertEqual(len(row_ids(self.html('ben', '/events'))), 5)
        self.assertEqual(row_ids(self.html('dee', '/events?going=1')), [])

    def test_filter_controls(self):
        html = self.html('ben', '/events')
        self.assertTrue(has_label(html, 'filter-country', 'Country'))
        self.assertEqual(
            select_options(html, 'country'),
            [('', 'All countries', False), ('DE', 'Germany', False),
             ('VN', 'Vietnam', False)])
        self.assertTrue(has_testid(html, 'filter-country'))
        self.assertTrue(has_label(html, 'filter-going',
                                  "Events I'm going to"))
        self.assertEqual(input_attr(html, 'going', 'type'), 'checkbox')
        self.assertEqual(input_attr(html, 'going', 'value'), '1')
        self.assertEqual(input_attr(html, 'going', 'data-testid'),
                         'filter-going')
        self.assertNotIn('checked', tag_of(html, 'input', 'going'))
        self.assertEqual(element_text(html, 'events-apply'), 'Apply')
        self.assertIn('method="get"', html)

    def test_the_country_select_is_left_out_without_a_list(self):
        self.countries.return_value = None
        event_id = self.add_event()
        html = self.html('ben', '/events')
        self.assertIsNone(select_options(html, 'country'))
        self.assertFalse(has_testid(html, 'filter-country'))
        self.assertTrue(has_testid(html, 'filter-going'))
        self.assertTrue(has_testid(html, 'events-apply'))
        self.assertRegex(row_html(html, 'event-row-%d' % event_id),
                         r'<span>\s*DE\s*</span>')


class PagingCase(EventsWebCase):
    config = PagedConfig

    def test_paging_keeps_the_filters(self):
        ids = [self.add_event(title='Event %d' % number, days=number)
               for number in range(1, 8)]
        for event_id in ids:
            self.add_rsvp('ben', event_id)
        self.add_event(title='Elsewhere', days=1, country='VN')
        url = '/events?country=DE&going=1'
        first = self.html('ben', url)
        self.assertEqual(row_ids(first), ids[:3])
        self.assertIsNone(pager_href(first, 'Newer events'))
        older = pager_href(first, 'Older events')
        self.assertEqual(query_of(older), {
            'page': ['2'], 'country': ['DE'], 'going': ['1']})
        second = self.html('ben', older)
        self.assertEqual(row_ids(second), ids[3:6])
        self.assertEqual(query_of(pager_href(second, 'Newer events')), {
            'page': ['1'], 'country': ['DE'], 'going': ['1']})
        last = self.html('ben', pager_href(second, 'Older events'))
        self.assertEqual(row_ids(last), ids[6:])
        self.assertIsNone(pager_href(last, 'Older events'))

    def test_a_page_past_the_end_goes_to_the_last_page(self):
        for number in range(1, 5):
            self.add_event(days=number)
        response = self.get('ben', '/events?page=9&country=DE', 302)
        location = response.headers['Location']
        self.assertEqual(urlsplit(location).path, '/events')
        self.assertEqual(query_of(location),
                         {'page': ['2'], 'country': ['DE']})

    def test_no_paging_without_a_second_page(self):
        self.add_event()
        html = self.html('ben', '/events')
        self.assertIsNone(pager_href(html, 'Older events'))


class DraftsCase(EventsWebCase):
    def test_drafts_show_to_their_hosts_only_and_in_their_own_block(self):
        own = self.add_event('ada', 'Own draft', days=3, status='draft')
        shared = self.add_event('cy', 'Shared draft', days=4, status='draft',
                                cohosts=('ben',))
        published = self.add_event('ada', 'Published', days=2)
        html = self.html('ada', '/events')
        self.assertEqual(row_ids(html, 'draft-row-'), [own])
        self.assertEqual(row_ids(html), [published])
        self.assertIn('Own draft', row_html(html, 'draft-row-%d' % own))
        self.assertRegex(html, r'<h2[^>]*>\s*Your drafts\s*</h2>')
        self.assertTrue(has_testid(html, 'my-drafts'))
        self.assertIn('href="/events/%d"' % own, html)
        self.assertEqual(row_ids(self.html('ben', '/events'), 'draft-row-'),
                         [shared])
        self.assertEqual(row_ids(self.html('cy', '/events'), 'draft-row-'),
                         [shared])
        stranger = self.html('dee', '/events')
        self.assertFalse(has_testid(stranger, 'my-drafts'))
        self.assertEqual(row_ids(stranger, 'draft-row-'), [])
        self.assertNotIn('Own draft', stranger)
        self.assertNotIn('Shared draft', stranger)

class NavCase(EventsWebCase):
    def test_signed_in_users_get_the_events_link_after_explore(self):
        html = self.html('ben', '/index')
        link = re.search(
            r'<a class="nav-link" href="([^"]*)" data-testid="nav-events">'
            r'\s*Events\s*</a>', html)
        self.assertEqual(link.group(1), '/events')
        self.assertLess(html.index('>Explore</a>'),
                        html.index('data-testid="nav-events"'))
        self.assertLess(html.index('data-testid="nav-events"'),
                        html.index('data-testid="nav-transparency"'))

    def test_a_signed_out_visitor_has_no_events_link(self):
        html = self.app.test_client().get('/auth/login').get_data(
            as_text=True)
        self.assertNotIn('nav-events', html)


class NewFormCase(EventsWebCase):
    def test_the_form_has_every_field_with_a_real_label(self):
        html = self.html('ada', '/events/new')
        self.assertIn('<h1>New event</h1>', html)
        for field_id, text in (
                ('title', 'Title'), ('description', 'Description'),
                ('date', 'Date'), ('start_time', 'Start time'),
                ('end_time', 'End time (optional)'), ('place', 'Place'),
                ('country', 'Country'),
                ('capacity', 'Capacity (optional)'),
                ('cohosts', 'Co-hosts (optional)')):
            with self.subTest(field=field_id):
                self.assertTrue(has_label(html, field_id, text))
        self.assertEqual(input_attr(html, 'date', 'type'), 'date')
        self.assertEqual(input_attr(html, 'start_time', 'type'), 'time')
        self.assertEqual(input_attr(html, 'end_time', 'type'), 'time')
        self.assertEqual(input_attr(html, 'capacity', 'type'), 'number')
        self.assertEqual(input_attr(html, 'capacity', 'min'), '1')
        self.assertEqual(input_attr(html, 'title', 'id'), 'title')
        self.assertIn('maxlength="2000"', tag_of(html, 'textarea',
                                                  'description'))
        self.assertEqual(
            select_options(html, 'country'),
            [('', 'Choose a country', True), ('DE', 'Germany', False),
             ('VN', 'Vietnam', False)])
        self.assertIn('novalidate', html)
        self.assertFalse(has_testid(html, 'country-unavailable'))
        self.assertFalse(has_testid(html, 'event-form-error'))
        self.assertFalse(has_testid(html, 'event-holiday'))

    def test_a_new_form_offers_save_draft_and_publish(self):
        html = self.html('ada', '/events/new')
        self.assertEqual(element_text(html, 'event-save-draft'),
                         'Save draft')
        self.assertEqual(element_text(html, 'event-publish'),
                         'Publish event')
        self.assertFalse(has_testid(html, 'event-save'))
        self.assertRegex(
            html, r'<button[^>]*name="action"[^>]*value="draft"[^>]*'
            r'data-testid="event-save-draft"')
        self.assertRegex(
            html, r'<button[^>]*name="action"[^>]*value="publish"[^>]*'
            r'data-testid="event-publish"')

    def test_without_a_country_list_there_is_a_notice_and_no_select(self):
        self.countries.return_value = None
        html = self.html('ada', '/events/new')
        self.assertIsNone(select_options(html, 'country'))
        self.assertEqual(element_text(html, 'country-unavailable'),
                         'Country list unavailable right now')

    def test_save_draft_creates_a_draft_and_goes_to_its_page(self):
        data = form_data(end_time='12:30', capacity='5')
        response = self.client_of('ada').post('/events/new', data=data)
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            event = db.session.scalar(sa.select(Event))
            self.assertEqual(response.headers['Location'],
                             '/events/%d' % event.id)
            self.assertEqual(
                (event.status, event.title, event.description,
                 event.place, event.country, event.capacity,
                 event.end_explicit, event.creator.username),
                ('draft', 'Launch party', 'Bring a friend', 'Town Hall',
                 'DE', 5, True, 'ada'))
            self.assertEqual(event.starts_at.strftime('%H:%M'), '10:00')
            self.assertEqual(event.ends_at.strftime('%H:%M'), '12:30')
        self.assertEqual(self.flashes('ada'), [('message', 'Draft saved.')])

    def test_publish_creates_a_published_event(self):
        response = self.post('ada', '/events/new', 302, action='publish')
        with self.app.app_context():
            event = db.session.scalar(sa.select(Event))
            self.assertEqual(event.status, 'published')
            self.assertEqual(response.headers['Location'],
                             '/events/%d' % event.id)
        self.assertEqual(self.flashes('ada'),
                         [('message', 'Event published.')])

    def test_an_unknown_action_saves_a_draft(self):
        self.post('ada', '/events/new', 302, action=DROP)
        with self.app.app_context():
            self.assertEqual(db.session.scalar(sa.select(Event)).status,
                             'draft')

    def test_without_a_country_list_the_event_saves_with_no_country(self):
        self.countries.return_value = None
        self.post('ada', '/events/new', 302, country=DROP)
        with self.app.app_context():
            self.assertIsNone(db.session.scalar(sa.select(Event)).country)
        self.assertEqual(self.flashes('ada'), [('message', 'Draft saved.')])

    def test_the_creator_can_name_cohosts(self):
        self.post('ada', '/events/new', 302, cohosts=' ben , cy,, ben')
        with self.app.app_context():
            event = db.session.scalar(sa.select(Event))
            self.assertEqual(sorted(user.username for user in event.cohosts),
                             ['ben', 'cy'])

    def test_the_form_shows_the_creator_the_cohost_field(self):
        html = self.html('ada', '/events/new')
        self.assertIsNotNone(tag_of(html, 'input', 'cohosts'))
        self.assertIn('at most 3', html)

    def test_every_service_400_shows_the_form_again_with_the_values(self):
        cases = (
            ('Enter a title.', {'title': ''}),
            ('Enter a place.', {'place': ''}),
            ('Enter the date as YYYY-MM-DD.', {'date': '2030-13-45'}),
            ('Enter the start time as HH:MM.', {'start_time': ''}),
            ('The start must be in the future.', {
                'date': at_day(-2).strftime('%Y-%m-%d')}),
            ('The end must be later than the start.', {
                'start_time': '10:00', 'end_time': '09:00'}),
            ('Enter the capacity as a whole number of at least 1.', {
                'capacity': 'abc'}),
            ('Enter the capacity as a whole number of at least 1.', {
                'capacity': '0'}),
            ('Choose a country.', {'country': ''}),
            ('Choose a country from the list.', {'country': 'FR'}),
            ('There is no user called nobody.', {'cohosts': 'ben, nobody'}),
            ('An event can have at most 3 co-hosts.', {
                'cohosts': 'ben, cy, dee, ada2'}),
            ('The creator is already a host.', {'cohosts': 'ada'}),
            ('The description can be at most 2000 characters.', {
                'description': 'x' * 2001}),
        )
        for action in ('draft', 'publish'):
            for message, overrides in cases:
                with self.subTest(message=message, action=action,
                                  overrides=overrides):
                    data = form_data(action=action, **overrides)
                    response = self.client_of('ada').post('/events/new',
                                                          data=data)
                    self.assertEqual(response.status_code, 200)
                    html = response.get_data(as_text=True)
                    self.assertEqual(element_text(html, 'event-form-error'),
                                     message)
                    self.assertRegex(
                        html, r'role="alert"[^>]*data-testid='
                        r'"event-form-error"')
                    for name in ('title', 'date', 'start_time', 'end_time',
                                 'place', 'capacity', 'cohosts'):
                        self.assertEqual(input_attr(html, name, 'value'),
                                         data[name], name)
                    self.assertEqual(textarea_value(html, 'description'),
                                     data['description'])
                    self.assertTrue(has_testid(html, 'event-save-draft'))
                    self.assertEqual(self.event_count(), 0)

    def test_a_failed_publish_leaves_the_saved_draft_as_the_form_subject(self):
        refusal = 'The start time has passed. Edit the date before publishing.'
        with mock.patch('app.main.event_routes.publish_event',
                        side_effect=EventError(400, refusal)):
            response = self.post('ada', '/events/new', action='publish')
        html = response.get_data(as_text=True)
        self.assertEqual(element_text(html, 'event-form-error'), refusal)
        self.assertEqual(self.event_count(), 1)
        with self.app.app_context():
            event = db.session.scalar(sa.select(Event))
            event_id = event.id
            self.assertEqual(event.status, 'draft')
        edit_url = '/events/%d/edit' % event_id
        self.assertIn('<h1>Edit event</h1>', html)
        self.assertRegex(html, r'<form[^>]*\baction="%s"' % edit_url)
        self.assertIn('href="/events/%d"' % event_id, html)
        self.assertTrue(has_testid(html, 'event-save-draft'))
        self.assertTrue(has_testid(html, 'event-publish'))
        self.assertEqual(input_attr(html, 'title', 'value'), 'Launch party')
        response = self.post('ada', edit_url, 302, action='publish',
                             title='Fixed party')
        self.assertEqual(response.headers['Location'],
                         '/events/%d' % event_id)
        self.assertEqual(self.event_count(), 1)
        with self.app.app_context():
            event = self.event(event_id)
            self.assertEqual((event.status, event.title),
                             ('published', 'Fixed party'))

    def test_a_form_that_saved_nothing_still_posts_to_the_new_url(self):
        html = self.post('ada', '/events/new', title='').get_data(
            as_text=True)
        self.assertIn('<h1>New event</h1>', html)
        self.assertRegex(html, r'<form[^>]*\baction="/events/new"')

    def test_a_400_keeps_the_chosen_country(self):
        html = self.post('ada', '/events/new', title='').get_data(
            as_text=True)
        self.assertEqual(selected_value(html, 'country'), 'DE')

    def test_a_form_without_the_csrf_token_is_not_saved(self):
        self.client_of('ada')
        self.app.config['WTF_CSRF_ENABLED'] = True
        html = self.post('ada', '/events/new', 400).get_data(as_text=True)
        self.assertEqual(element_text(html, 'csrf-error'), CSRF_REFUSED)
        self.assertEqual(self.event_count(), 0)


class EditFormCase(EventsWebCase):
    def test_a_published_event_has_one_save_button_and_its_values(self):
        event_id = self.add_event(title='Picnic', days=6, capacity=8,
                                  cohosts=('ben',))
        html = self.html('ada', '/events/%d/edit' % event_id)
        self.assertIn('<h1>Edit event</h1>', html)
        self.assertEqual(element_text(html, 'event-save'), 'Save changes')
        self.assertRegex(html, r'name="action"[^>]*value="save"')
        self.assertFalse(has_testid(html, 'event-save-draft'))
        self.assertFalse(has_testid(html, 'event-publish'))
        with self.app.app_context():
            starts = self.event(event_id).starts_at
        self.assertEqual(input_attr(html, 'title', 'value'), 'Picnic')
        self.assertEqual(input_attr(html, 'date', 'value'),
                         starts.strftime('%Y-%m-%d'))
        self.assertEqual(input_attr(html, 'start_time', 'value'),
                         starts.strftime('%H:%M'))
        self.assertEqual(input_attr(html, 'end_time', 'value'), '')
        self.assertEqual(input_attr(html, 'place', 'value'), 'Town Hall')
        self.assertEqual(input_attr(html, 'capacity', 'value'), '8')
        self.assertEqual(input_attr(html, 'cohosts', 'value'), 'ben')
        self.assertEqual(selected_value(html, 'country'), 'DE')

    def test_an_explicit_end_is_filled_in(self):
        event_id = self.add_event(hours=2, end_explicit=True)
        html = self.html('ada', '/events/%d/edit' % event_id)
        with self.app.app_context():
            ends = self.event(event_id).ends_at
        self.assertEqual(input_attr(html, 'end_time', 'value'),
                         ends.strftime('%H:%M'))

    def test_a_draft_offers_save_draft_and_publish(self):
        event_id = self.add_event(status='draft')
        html = self.html('ada', '/events/%d/edit' % event_id)
        self.assertTrue(has_testid(html, 'event-save-draft'))
        self.assertTrue(has_testid(html, 'event-publish'))
        self.assertFalse(has_testid(html, 'event-save'))

    def test_the_creator_saves_changes(self):
        event_id = self.add_event(title='Old title')
        response = self.post('ada', '/events/%d/edit' % event_id, 302,
                             title='New title', action='save',
                             description=DROP)
        self.assertEqual(response.headers['Location'],
                         '/events/%d' % event_id)
        self.assertEqual(self.flashes('ada'),
                         [('message', 'Event updated.')])
        with self.app.app_context():
            event = self.event(event_id)
            self.assertEqual(event.title, 'New title')
            self.assertEqual(event.status, 'published')

    def test_saving_a_draft_keeps_it_a_draft(self):
        event_id = self.add_event(status='draft')
        self.post('ada', '/events/%d/edit' % event_id, 302, title='Renamed')
        with self.app.app_context():
            event = self.event(event_id)
            self.assertEqual((event.status, event.title),
                             ('draft', 'Renamed'))
        self.assertEqual(self.flashes('ada'),
                         [('message', 'Event updated.')])

    def test_publishing_a_draft_from_its_edit_form(self):
        event_id = self.add_event(status='draft')
        response = self.post('ada', '/events/%d/edit' % event_id, 302,
                             action='publish')
        self.assertEqual(response.headers['Location'],
                         '/events/%d' % event_id)
        with self.app.app_context():
            self.assertEqual(self.event(event_id).status, 'published')
        self.assertEqual(self.flashes('ada'),
                         [('message', 'Event published.')])

    def test_publish_on_a_published_event_only_saves(self):
        event_id = self.add_event(title='Before')
        self.post('ada', '/events/%d/edit' % event_id, 302, title='After',
                  action='publish')
        with self.app.app_context():
            self.assertEqual(self.event(event_id).title, 'After')
        self.assertEqual(self.flashes('ada'),
                         [('message', 'Event updated.')])

    def test_a_400_shows_the_form_again_and_changes_nothing(self):
        event_id = self.add_event(title='Stays')
        html = self.post('ada', '/events/%d/edit' % event_id, title='',
                         place='Typed place', action='save').get_data(
            as_text=True)
        self.assertEqual(element_text(html, 'event-form-error'),
                         'Enter a title.')
        self.assertEqual(input_attr(html, 'place', 'value'), 'Typed place')
        self.assertTrue(has_testid(html, 'event-save'))
        with self.app.app_context():
            event = self.event(event_id)
            self.assertEqual((event.title, event.place),
                             ('Stays', 'Town Hall'))

    def test_an_end_before_the_start_is_refused_with_the_typed_end(self):
        event_id = self.add_event()
        html = self.post('ada', '/events/%d/edit' % event_id,
                         start_time='10:00', end_time='09:00',
                         action='save').get_data(as_text=True)
        self.assertEqual(element_text(html, 'event-form-error'),
                         'The end must be later than the start.')
        self.assertEqual(input_attr(html, 'end_time', 'value'), '09:00')

    def test_a_stale_draft_cannot_be_published_and_says_so(self):
        event_id = self.add_event(status='draft', days=-2)
        with self.app.app_context():
            starts = self.event(event_id).starts_at
        html = self.post(
            'ada', '/events/%d/edit' % event_id,
            date=starts.strftime('%Y-%m-%d'),
            start_time=starts.strftime('%H:%M'),
            action='publish').get_data(as_text=True)
        self.assertEqual(
            element_text(html, 'event-form-error'),
            'The start time has passed. Edit the date before publishing.')
        with self.app.app_context():
            self.assertEqual(self.event(event_id).status, 'draft')

    def test_a_cohost_can_edit_but_does_not_see_the_cohost_field(self):
        event_id = self.add_event(title='Hosted', cohosts=('ben',))
        html = self.html('ben', '/events/%d/edit' % event_id)
        self.assertIsNone(tag_of(html, 'input', 'cohosts'))
        self.assertEqual(input_attr(html, 'title', 'value'), 'Hosted')
        self.post('ben', '/events/%d/edit' % event_id, 302,
                  title='Renamed by ben', action='save', cohosts='dee')
        with self.app.app_context():
            event = self.event(event_id)
            self.assertEqual(event.title, 'Renamed by ben')
            self.assertEqual([user.username for user in event.cohosts],
                             ['ben'])

    def test_the_creator_can_change_the_cohosts(self):
        event_id = self.add_event(cohosts=('ben',))
        self.post('ada', '/events/%d/edit' % event_id, 302, cohosts='cy, dee',
                  action='save')
        with self.app.app_context():
            self.assertEqual(
                sorted(user.username
                       for user in self.event(event_id).cohosts),
                ['cy', 'dee'])
        self.post('ada', '/events/%d/edit' % event_id, 302, cohosts='',
                  action='save')
        with self.app.app_context():
            self.assertEqual(self.event(event_id).cohosts, [])

    def test_more_than_three_cohosts_are_refused(self):
        self.add_user('eve')
        event_id = self.add_event()
        html = self.post('ada', '/events/%d/edit' % event_id,
                         cohosts='ben, cy, dee, eve',
                         action='save').get_data(as_text=True)
        self.assertEqual(element_text(html, 'event-form-error'),
                         'An event can have at most 3 co-hosts.')
        self.assertEqual(input_attr(html, 'cohosts', 'value'),
                         'ben, cy, dee, eve')

    def test_a_stranger_gets_403(self):
        event_id = self.add_event(title='Not yours')
        self.get('dee', '/events/%d/edit' % event_id, 403)
        self.post('dee', '/events/%d/edit' % event_id, 403, title='Mine now')
        with self.app.app_context():
            self.assertEqual(self.event(event_id).title, 'Not yours')

    def test_a_draft_is_not_found_for_anyone_but_its_hosts(self):
        event_id = self.add_event(status='draft', cohosts=('ben',))
        self.get('dee', '/events/%d/edit' % event_id, 404)
        self.post('dee', '/events/%d/edit' % event_id, 404)
        self.get('ben', '/events/%d/edit' % event_id)
        self.get('ada', '/events/%d/edit' % event_id)

    def test_a_missing_event_is_not_found(self):
        self.get('ada', '/events/9999/edit', 404)
        self.post('ada', '/events/9999/edit', 404)

    def test_a_cancelled_or_ended_event_redirects_with_the_409_flash(self):
        cancelled = self.add_event(title='Cancelled', status='cancelled')
        ended = self.add_event(title='Ended', days=-3)
        stored_ended = self.add_event(title='Stored', days=-3,
                                      status='ended')
        for event_id in (cancelled, ended, stored_ended):
            for method in ('get', 'post'):
                with self.subTest(event=event_id, method=method):
                    client = self.client_of('ada')
                    response = getattr(client, method)(
                        '/events/%d/edit' % event_id,
                        **({'data': form_data(title='Changed')}
                           if method == 'post' else {}))
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.headers['Location'],
                                     '/events/%d' % event_id)
                    self.assertEqual(self.flashes('ada'),
                                     [('danger', CHANGE_REFUSED)])
                    with client.session_transaction() as session:
                        session.pop('_flashes')
        with self.app.app_context():
            self.assertEqual(
                {self.event(event_id).title
                 for event_id in (cancelled, ended, stored_ended)},
                {'Cancelled', 'Ended', 'Stored'})

    def test_a_stranger_on_a_cancelled_event_still_gets_403(self):
        event_id = self.add_event(status='cancelled')
        self.get('dee', '/events/%d/edit' % event_id, 403)


class EditCountryCase(EventsWebCase):
    def test_a_saved_country_is_kept_when_the_list_is_unavailable(self):
        event_id = self.add_event(country='VN')
        self.countries.return_value = None
        html = self.html('ada', '/events/%d/edit' % event_id)
        self.assertIsNone(select_options(html, 'country'))
        self.assertTrue(has_testid(html, 'country-unavailable'))
        self.post('ada', '/events/%d/edit' % event_id, 302, title='Renamed',
                  country=DROP, action='save')
        with self.app.app_context():
            event = self.event(event_id)
            self.assertEqual((event.title, event.country),
                             ('Renamed', 'VN'))

    def test_the_country_can_be_changed_and_is_checked(self):
        event_id = self.add_event(country='VN')
        self.post('ada', '/events/%d/edit' % event_id, 302, country='DE',
                  action='save')
        with self.app.app_context():
            self.assertEqual(self.event(event_id).country, 'DE')
        html = self.post('ada', '/events/%d/edit' % event_id,
                         country='ZZ', action='save').get_data(as_text=True)
        self.assertEqual(element_text(html, 'event-form-error'),
                         'Choose a country from the list.')
        with self.app.app_context():
            self.assertEqual(self.event(event_id).country, 'DE')

    def test_a_saved_country_outside_the_list_stays_selectable(self):
        event_id = self.add_event(country='FR')
        html = self.html('ada', '/events/%d/edit' % event_id)
        self.assertEqual(selected_value(html, 'country'), 'FR')
        self.post('ada', '/events/%d/edit' % event_id, 302, country='FR',
                  title='Renamed', action='save')
        with self.app.app_context():
            event = self.event(event_id)
            self.assertEqual((event.title, event.country),
                             ('Renamed', 'FR'))

    def test_a_draft_without_a_country_must_get_one_when_there_is_a_list(
            self):
        event_id = self.add_event(status='draft', country=None)
        html = self.post('ada', '/events/%d/edit' % event_id,
                         country='').get_data(as_text=True)
        self.assertEqual(element_text(html, 'event-form-error'),
                         'Choose a country.')


class HolidayCase(EventsWebCase):
    def lookup(self, query, username='ben'):
        response = self.get(username, '/events/holiday?' + query)
        self.assertEqual(response.mimetype, 'application/json')
        return response.get_json()

    def test_the_route_answers_with_the_holiday_sentence(self):
        self.holiday.return_value = HOLIDAY_TEXT
        self.assertEqual(self.lookup('date=2030-12-25&country=DE'),
                         {'message': HOLIDAY_TEXT})
        self.holiday.assert_called_once_with(date(2030, 12, 25), 'DE')

    def test_the_route_answers_null_when_there_is_none(self):
        self.assertEqual(self.lookup('date=2030-12-26&country=DE'),
                         {'message': None})
        self.holiday.assert_called_once_with(date(2030, 12, 26), 'DE')

    def test_bad_or_missing_parameters_give_null_not_an_error(self):
        self.holiday.return_value = HOLIDAY_TEXT
        for query in ('', 'date=2030-12-25', 'country=DE',
                      'date=&country=DE', 'date=2030-12-25&country=',
                      'date=abc&country=DE', 'date=2030-2-5&country=DE',
                      'date=2030-02-30&country=DE',
                      'date=2030-13-01&country=DE',
                      'date=0000-01-01&country=DE',
                      'date=2030-12-25&country=DEU',
                      'date=2030-12-25&country=1%3F'):
            with self.subTest(query=query):
                self.assertEqual(self.lookup(query), {'message': None})
        self.holiday.assert_not_called()

    def test_the_line_is_rendered_with_the_form_when_there_is_one(self):
        self.holiday.return_value = HOLIDAY_TEXT
        event_id = self.add_event(days=40)
        html = self.html('ada', '/events/%d/edit' % event_id)
        self.assertEqual(element_text(html, 'event-holiday'), HOLIDAY_TEXT)
        with self.app.app_context():
            starts = self.event(event_id).starts_at
        self.holiday.assert_called_once_with(starts.date(), 'DE')
        self.assertIn('id="event-holiday-slot"', html)
        self.assertIn('data-url="/events/holiday"', html)
        self.assertIn('event_holiday.js', html)

    def test_no_line_is_rendered_without_a_holiday(self):
        event_id = self.add_event(days=40)
        html = self.html('ada', '/events/%d/edit' % event_id)
        self.assertFalse(has_testid(html, 'event-holiday'))
        self.assertIn('id="event-holiday-slot"', html)
        self.assertTrue(self.holiday.called)

    def test_a_new_form_without_a_date_asks_for_nothing(self):
        self.holiday.return_value = HOLIDAY_TEXT
        html = self.html('ada', '/events/new')
        self.assertFalse(has_testid(html, 'event-holiday'))
        self.holiday.assert_not_called()

    def test_the_line_is_rendered_again_after_a_400(self):
        self.holiday.return_value = HOLIDAY_TEXT
        html = self.post('ada', '/events/new', title='',
                         date='2030-12-25').get_data(as_text=True)
        self.assertEqual(element_text(html, 'event-form-error'),
                         'Enter a title.')
        self.assertEqual(element_text(html, 'event-holiday'), HOLIDAY_TEXT)
        self.holiday.assert_called_once_with(date(2030, 12, 25), 'DE')

    def test_no_country_means_no_line(self):
        self.holiday.return_value = HOLIDAY_TEXT
        html = self.post('ada', '/events/new', country='').get_data(
            as_text=True)
        self.assertFalse(has_testid(html, 'event-holiday'))
        self.holiday.assert_not_called()

    def test_the_saved_country_is_used_when_the_list_is_unavailable(self):
        self.holiday.return_value = HOLIDAY_TEXT
        event_id = self.add_event(country='VN', days=40)
        self.countries.return_value = None
        html = self.html('ada', '/events/%d/edit' % event_id)
        self.assertEqual(element_text(html, 'event-holiday'), HOLIDAY_TEXT)
        self.assertIn('data-country="VN"', html)

    def test_saving_does_not_depend_on_the_lookup(self):
        self.holiday.return_value = HOLIDAY_TEXT
        self.post('ada', '/events/new', 302)
        self.holiday.return_value = None
        self.post('ada', '/events/new', 302)
        self.assertEqual(self.event_count(), 2)

    def test_the_script_is_served_with_its_debounce(self):
        response = self.client_of('ada').get('/static/event_holiday.js')
        self.assertEqual(response.status_code, 200)
        source = response.get_data(as_text=True)
        response.close()
        self.assertIn('setTimeout(refresh, 300)', source)
        self.assertIn('textContent', source)
        self.assertNotIn('innerHTML', source)


if __name__ == '__main__':
    unittest.main(verbosity=2)
