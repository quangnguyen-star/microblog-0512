#!/usr/bin/env python
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit
import unittest
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.events import service
from app.models import Event, EventRsvp, User
from app.moderation import utcnow
from config import Config

COUNTRIES = [('DE', 'Germany'), ('VN', 'Vietnam')]
DROP = object()
ITEM_KEYS = {'id', 'title', 'description', 'place', 'country', 'starts_at',
             'ends_at', 'capacity', 'status', 'creator', 'cohosts', 'counts',
             'my_rsvp', '_links'}
DETAIL_KEYS = ITEM_KEYS | {'going', 'holiday'}
COUNT_KEYS = {'going', 'maybe', 'not_going', 'waitlist'}
NOT_OBJECTS = [{'json': ['going']}, {'json': 'going'}, {'json': 5},
               {'data': 'null', 'content_type': 'application/json'},
               {'data': 'status=going'}, {}]
UNKNOWN_IDS = (999999, 0, 2 ** 63)


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class EventsApiCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        self.ids = {}
        self.tokens = {}
        with self.app.app_context():
            db.create_all()
            for name in ('alice', 'bob', 'carol', 'dave'):
                db.session.add(User(username=name,
                                    email=f'{name}@example.com'))
            db.session.commit()
            for user in db.session.scalars(sa.select(User)):
                self.ids[user.username] = user.id
                self.tokens[user.username] = user.get_token()
            db.session.commit()
        countries = mock.patch('app.countries.get_countries',
                               return_value=COUNTRIES)
        self.get_countries = countries.start()
        self.addCleanup(countries.stop)
        holiday = mock.patch('app.holidays.holiday_message',
                             return_value=None)
        self.holiday = holiday.start()
        self.addCleanup(holiday.stop)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def send(self, method, url, user=None, **kwargs):
        headers = {}
        if user is not None:
            headers['Authorization'] = f'Bearer {self.tokens[user]}'
        return getattr(self.client, method)(url, headers=headers, **kwargs)

    def body(self, days=3, **overrides):
        start = utcnow() + timedelta(days=days)
        data = {
            'title': 'Rooftop meetup',
            'description': 'Bring snacks',
            'place': 'The roof',
            'country': 'DE',
            'date': start.strftime('%Y-%m-%d'),
            'start_time': '10:00',
        }
        for key, value in overrides.items():
            if value is DROP:
                data.pop(key, None)
            else:
                data[key] = value
        return data

    def create(self, user='alice', publish=None, days=3, **overrides):
        data = self.body(days, **overrides)
        if publish is not None:
            data['publish'] = publish
        response = self.send('post', '/api/events', user, json=data)
        self.assertEqual(response.status_code, 201,
                         response.get_data(as_text=True))
        return response.get_json()

    def plant(self, creator='alice', status='published', start=None, hours=3,
              **fields):
        start = start or utcnow() + timedelta(days=3)
        values = {'title': 'Planted', 'place': 'The roof', 'country': 'DE',
                  'starts_at': start,
                  'ends_at': start + timedelta(hours=hours),
                  'status': status}
        values.update(fields)
        with self.app.app_context():
            event = Event(creator_id=self.ids[creator], **values)
            db.session.add(event)
            db.session.commit()
            return event.id

    def plant_ended(self, days_ago=1, **fields):
        return self.plant(start=utcnow() - timedelta(days=days_ago, hours=3),
                          **fields)

    def rsvp(self, event_id, user, status):
        return self.send('post', f'/api/events/{event_id}/rsvp', user,
                         json={'status': status})

    def listing(self, user='bob', query=''):
        response = self.send('get', '/api/events' + query, user)
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        return response.get_json()

    def listed_ids(self, user='bob', query=''):
        return [item['id'] for item in self.listing(user, query)['items']]

    def detail(self, event_id, user='bob'):
        response = self.send('get', f'/api/events/{event_id}', user)
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        return response.get_json()

    def event_count(self):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(Event))

    def rsvp_rows(self, event_id):
        with self.app.app_context():
            rows = db.session.execute(
                sa.select(User.username, EventRsvp.status)
                .join(EventRsvp, EventRsvp.user_id == User.id)
                .where(EventRsvp.event_id == event_id))
            return {name: status for name, status in rows}

    def assert_error(self, response, status, error):
        self.assertEqual(response.status_code, status,
                         response.get_data(as_text=True))
        data = response.get_json()
        self.assertEqual(set(data), {'error', 'message'})
        self.assertEqual(data['error'], error)
        self.assertIsInstance(data['message'], str)
        self.assertTrue(data['message'])

    def user_ref(self, name):
        return {'id': self.ids[name], 'username': name}


class AuthenticationTests(EventsApiCase):
    def test_every_endpoint_answers_401_without_a_token(self):
        event_id = self.plant()
        calls = [('get', '/api/events'),
                 ('get', f'/api/events/{event_id}'),
                 ('post', '/api/events'),
                 ('post', f'/api/events/{event_id}/rsvp')]
        for method, url in calls:
            with self.subTest(method=method, url=url):
                response = self.send(method, url, json={'status': 'going'})
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.get_json(),
                                 {'error': 'Unauthorized'})

    def test_a_token_that_is_not_known_is_refused(self):
        response = self.client.get(
            '/api/events', headers={'Authorization': 'Bearer nonsense'})
        self.assertEqual(response.status_code, 401)

    def test_nothing_is_written_without_a_token(self):
        event_id = self.plant()
        self.send('post', '/api/events', json=self.body())
        self.send('post', f'/api/events/{event_id}/rsvp',
                  json={'status': 'going'})
        self.assertEqual(self.event_count(), 1)
        self.assertEqual(self.rsvp_rows(event_id), {})


class EventListTests(EventsApiCase):
    def test_an_item_has_exactly_the_listed_fields(self):
        created = self.create(
            'alice', capacity=5, end_time='12:30', cohosts=['carol', 'bob'])
        self.rsvp(created['id'], 'carol', 'going')
        self.rsvp(created['id'], 'dave', 'maybe')
        data = self.listing('carol')
        self.assertEqual(set(data), {'items', '_meta', '_links'})
        self.assertEqual(len(data['items']), 1)
        item = data['items'][0]
        self.assertEqual(set(item), ITEM_KEYS)
        self.assertEqual(item['id'], created['id'])
        self.assertEqual(item['title'], 'Rooftop meetup')
        self.assertEqual(item['description'], 'Bring snacks')
        self.assertEqual(item['place'], 'The roof')
        self.assertEqual(item['country'], 'DE')
        self.assertEqual(item['starts_at'], created['starts_at'])
        self.assertTrue(item['starts_at'].endswith('T10:00:00+00:00'))
        self.assertTrue(item['ends_at'].endswith('T12:30:00+00:00'))
        self.assertEqual(item['capacity'], 5)
        self.assertEqual(item['status'], 'published')
        self.assertEqual(item['creator'], self.user_ref('alice'))
        self.assertEqual(item['cohosts'], [self.user_ref('bob'),
                                           self.user_ref('carol')])
        self.assertEqual(item['counts'], {'going': 1, 'maybe': 1,
                                          'not_going': 0, 'waitlist': 0})
        self.assertEqual(item['my_rsvp'], 'going')
        self.assertEqual(item['_links'],
                         {'self': f"/api/events/{created['id']}"})
        self.assertEqual(set(item['counts']), COUNT_KEYS)

    def test_the_end_and_the_capacity_are_null_when_not_given(self):
        self.create('alice')
        item = self.listing()['items'][0]
        self.assertIsNone(item['ends_at'])
        self.assertIsNone(item['capacity'])
        self.assertIsNone(item['my_rsvp'])
        self.assertEqual(item['cohosts'], [])

    def test_times_are_timezone_aware(self):
        self.create('alice', end_time='12:30')
        item = self.listing()['items'][0]
        for key in ('starts_at', 'ends_at'):
            self.assertTrue(item[key].endswith('+00:00'), item[key])

    def test_the_list_has_no_going_or_holiday_and_asks_no_holiday(self):
        self.create('alice')
        self.holiday.reset_mock()
        item = self.listing()['items'][0]
        self.assertNotIn('going', item)
        self.assertNotIn('holiday', item)
        self.holiday.assert_not_called()

    def test_my_rsvp_is_the_callers_own_answer_with_the_waitlist(self):
        event_id = self.create('alice', capacity=1)['id']
        self.rsvp(event_id, 'bob', 'going')
        self.rsvp(event_id, 'carol', 'going')
        self.rsvp(event_id, 'dave', 'not_going')
        answers = {name: self.listing(name)['items'][0]['my_rsvp']
                   for name in ('alice', 'bob', 'carol', 'dave')}
        self.assertEqual(answers, {'alice': None, 'bob': 'going',
                                   'carol': 'waitlist',
                                   'dave': 'not_going'})
        counts = self.listing('alice')['items'][0]['counts']
        self.assertEqual(counts, {'going': 1, 'maybe': 0, 'not_going': 1,
                                  'waitlist': 1})

    def test_a_draft_is_not_in_the_list_for_anyone(self):
        draft = self.create('alice', publish=False, cohosts=['carol'])
        published = self.create('alice')
        self.assertEqual(draft['status'], 'draft')
        for name in ('alice', 'bob', 'carol'):
            with self.subTest(user=name):
                self.assertEqual(self.listed_ids(name), [published['id']])

    def test_a_cancelled_event_is_not_in_the_list(self):
        self.plant(status='cancelled')
        kept = self.plant()
        self.assertEqual(self.listed_ids(), [kept])

    def test_an_event_that_has_ended_is_listed_as_ended(self):
        by_clock = self.plant_ended()
        stored = self.plant_ended(days_ago=2, status='ended')
        statuses = {item['id']: item['status']
                    for item in self.listing()['items']}
        self.assertEqual(statuses, {by_clock: 'ended', stored: 'ended'})

    def test_upcoming_events_come_first_soonest_then_ended_latest_first(self):
        far = self.plant(start=utcnow() + timedelta(days=9))
        near = self.plant(start=utcnow() + timedelta(days=2))
        old = self.plant_ended(days_ago=5)
        recent = self.plant_ended(days_ago=1)
        stored = self.plant_ended(days_ago=3, status='ended')
        self.assertEqual(self.listed_ids(),
                         [near, far, recent, stored, old])

    def test_the_list_is_the_one_the_web_page_reads(self):
        self.plant(country='DE', start=utcnow() + timedelta(days=4))
        self.plant(country='VN', start=utcnow() + timedelta(days=2))
        self.plant(country='DE', status='draft')
        self.plant(country='VN', status='cancelled')
        self.plant_ended(country='DE')
        self.plant_ended(country='VN', days_ago=4)
        going = self.plant(country='VN', start=utcnow() + timedelta(days=6))
        self.rsvp(going, 'bob', 'going')
        queries = ['', '?country=DE', '?country=vn', '?going=1',
                   '?country=VN&going=1', '?country=XX']
        for query in queries:
            with self.subTest(query=query):
                params = parse_qs(query.lstrip('?'))
                with self.app.app_context():
                    viewer = db.session.get(User, self.ids['bob'])
                    expected = [event.id for event in db.session.scalars(
                        service.visible_events_query(
                            viewer,
                            country=params.get('country', [None])[0],
                            going=params.get('going') == ['1']))]
                self.assertEqual(self.listed_ids('bob', query), expected)

    def test_the_country_filter_ignores_case_and_matches_the_code(self):
        german = self.plant(country='DE')
        vietnamese = self.plant(country='VN')
        self.assertEqual(self.listed_ids(query='?country=DE'), [german])
        self.assertEqual(self.listed_ids(query='?country=de'), [german])
        self.assertEqual(self.listed_ids(query='?country=VN'), [vietnamese])
        self.assertEqual(self.listed_ids(query='?country=XX'), [])
        self.assertEqual(sorted(self.listed_ids(query='?country=')),
                         sorted([german, vietnamese]))

    def test_a_blank_country_is_no_filter_and_a_padded_one_is_trimmed(self):
        german = self.plant(country='DE')
        vietnamese = self.plant(country='VN')
        for query in ('?country=%20%20', '?country=%09'):
            with self.subTest(query=query):
                data = self.listing(query=query)
                self.assertEqual(
                    sorted(item['id'] for item in data['items']),
                    sorted([german, vietnamese]))
                self.assertEqual(
                    parse_qs(urlsplit(data['_links']['self']).query),
                    {'page': ['1'], 'per_page': ['10']})
        padded = self.listing(query='?country=%20de%20')
        self.assertEqual([item['id'] for item in padded['items']], [german])
        self.assertEqual(
            parse_qs(urlsplit(padded['_links']['self']).query)['country'],
            ['de'])

    def test_each_item_has_its_own_counts_and_answer(self):
        full = self.plant(start=utcnow() + timedelta(days=2), capacity=1)
        mixed = self.plant(start=utcnow() + timedelta(days=3))
        quiet = self.plant(start=utcnow() + timedelta(days=4))
        self.rsvp(full, 'bob', 'going')
        self.rsvp(full, 'carol', 'going')
        self.rsvp(mixed, 'bob', 'maybe')
        self.rsvp(mixed, 'dave', 'not_going')
        items = {item['id']: item for item in self.listing('carol')['items']}
        self.assertEqual(set(items), {full, mixed, quiet})
        self.assertEqual(items[full]['counts'], {
            'going': 1, 'maybe': 0, 'not_going': 0, 'waitlist': 1})
        self.assertEqual(items[full]['my_rsvp'], 'waitlist')
        self.assertEqual(items[mixed]['counts'], {
            'going': 0, 'maybe': 1, 'not_going': 1, 'waitlist': 0})
        self.assertIsNone(items[mixed]['my_rsvp'])
        self.assertEqual(items[quiet]['counts'], dict.fromkeys(COUNT_KEYS, 0))
        self.assertIsNone(items[quiet]['my_rsvp'])
        for event_id, item in items.items():
            with self.subTest(event_id=event_id):
                detail = self.detail(event_id, 'carol')
                self.assertEqual(item['counts'], detail['counts'])
                self.assertEqual(item['my_rsvp'], detail['my_rsvp'])

    def count_statements(self, user, url):
        with self.app.app_context():
            engine = db.engine
        statements = []

        def record(conn, cursor, statement, parameters, context, many):
            statements.append(statement)

        sa.event.listen(engine, 'before_cursor_execute', record)
        try:
            response = self.send('get', url, user)
        finally:
            sa.event.remove(engine, 'before_cursor_execute', record)
        self.assertEqual(response.status_code, 200)
        return len(statements)

    def test_a_page_costs_the_same_queries_whatever_its_size(self):
        for days in range(2, 12):
            event_id = self.plant(start=utcnow() + timedelta(days=days),
                                  capacity=2)
            for name, status in (('bob', 'going'), ('carol', 'going'),
                                 ('dave', 'maybe')):
                self.rsvp(event_id, name, status)
        self.listing('dave')
        one = self.count_statements('dave', '/api/events?per_page=1')
        ten = self.count_statements('dave', '/api/events?per_page=10')
        self.assertEqual(len(self.listing('dave')['items']), 10)
        self.assertEqual(ten, one)

    def test_the_going_filter_keeps_only_events_the_caller_is_going_to(self):
        first = self.plant(start=utcnow() + timedelta(days=2))
        second = self.plant(start=utcnow() + timedelta(days=3))
        third = self.plant(start=utcnow() + timedelta(days=4))
        self.rsvp(second, 'bob', 'going')
        self.rsvp(third, 'bob', 'maybe')
        self.rsvp(first, 'carol', 'going')
        self.assertEqual(self.listed_ids('bob', '?going=1'), [second])
        self.assertEqual(self.listed_ids('carol', '?going=1'), [first])
        self.assertEqual(self.listed_ids('dave', '?going=1'), [])
        self.assertEqual(self.listed_ids('bob', '?going=0'),
                         [first, second, third])

    def test_a_waitlisted_caller_is_not_going(self):
        event_id = self.plant(capacity=1)
        self.rsvp(event_id, 'bob', 'going')
        self.rsvp(event_id, 'carol', 'going')
        self.assertEqual(self.listed_ids('carol', '?going=1'), [])

    def test_the_filters_combine(self):
        german = self.plant(country='DE', start=utcnow() + timedelta(days=2))
        vietnamese = self.plant(country='VN',
                                start=utcnow() + timedelta(days=3))
        self.rsvp(german, 'bob', 'going')
        self.rsvp(vietnamese, 'bob', 'going')
        self.assertEqual(self.listed_ids('bob', '?going=1&country=VN'),
                         [vietnamese])
        self.assertEqual(self.listed_ids('bob', '?going=1&country=XX'), [])


class EventPagingTests(EventsApiCase):
    def plant_three(self):
        return [self.plant(start=utcnow() + timedelta(days=days),
                           country=country)
                for days, country in ((2, 'DE'), (3, 'DE'), (4, 'VN'))]

    def link_query(self, link):
        parts = urlsplit(link)
        return parts.path, {key: values[0]
                            for key, values in parse_qs(parts.query).items()}

    def test_the_default_page_size_is_10(self):
        for days in range(2, 14):
            self.plant(start=utcnow() + timedelta(days=days))
        data = self.listing()
        self.assertEqual(data['_meta'], {'page': 1, 'per_page': 10,
                                         'total_pages': 2,
                                         'total_items': 12})
        self.assertEqual(len(data['items']), 10)
        self.assertEqual(len(self.listing(query='?page=2')['items']), 2)

    def test_pages_split_the_list_in_order(self):
        first, second, third = self.plant_three()
        one = self.listing(query='?per_page=2')
        two = self.listing(query='?per_page=2&page=2')
        self.assertEqual([item['id'] for item in one['items']],
                         [first, second])
        self.assertEqual([item['id'] for item in two['items']], [third])
        self.assertEqual(one['_meta'], {'page': 1, 'per_page': 2,
                                        'total_pages': 2, 'total_items': 3})
        self.assertEqual(two['_meta'], {'page': 2, 'per_page': 2,
                                        'total_pages': 2, 'total_items': 3})

    def test_links_point_at_the_neighbouring_pages(self):
        self.plant_three()
        one = self.listing(query='?per_page=2')['_links']
        two = self.listing(query='?per_page=2&page=2')['_links']
        self.assertEqual(set(one), {'self', 'next', 'prev'})
        self.assertEqual(self.link_query(one['self']),
                         ('/api/events', {'page': '1', 'per_page': '2'}))
        self.assertEqual(self.link_query(one['next']),
                         ('/api/events', {'page': '2', 'per_page': '2'}))
        self.assertIsNone(one['prev'])
        self.assertEqual(self.link_query(two['prev']),
                         ('/api/events', {'page': '1', 'per_page': '2'}))
        self.assertIsNone(two['next'])

    def test_links_keep_the_filters(self):
        for days in (2, 3, 4):
            event_id = self.plant(country='DE',
                                  start=utcnow() + timedelta(days=days))
            self.rsvp(event_id, 'bob', 'going')
        self.plant(country='DE')
        links = self.listing(
            'bob', '?country=de&going=1&per_page=2')['_links']
        expected = {'per_page': '2', 'country': 'de', 'going': '1'}
        self.assertEqual(self.link_query(links['self']),
                         ('/api/events', {**expected, 'page': '1'}))
        self.assertEqual(self.link_query(links['next']),
                         ('/api/events', {**expected, 'page': '2'}))

    def test_a_page_past_the_end_is_empty(self):
        self.plant_three()
        data = self.listing(query='?per_page=2&page=9')
        self.assertEqual(data['items'], [])
        self.assertEqual(data['_meta']['page'], 9)
        self.assertEqual(data['_meta']['total_items'], 3)
        self.assertIsNone(data['_links']['next'])

    def test_per_page_is_held_between_1_and_100(self):
        self.plant_three()
        cases = {'500': 100, '100': 100, '0': 1, '-4': 1, 'many': 10}
        for value, expected in cases.items():
            with self.subTest(per_page=value):
                data = self.listing(query=f'?per_page={value}')
                self.assertEqual(data['_meta']['per_page'], expected)
                self.assertLessEqual(len(data['items']), expected)

    def test_a_page_below_1_is_page_1(self):
        self.plant_three()
        for value in ('0', '-3', 'x'):
            with self.subTest(page=value):
                data = self.listing(query=f'?page={value}')
                self.assertEqual(data['_meta']['page'], 1)
                self.assertEqual(len(data['items']), 3)

    def test_an_empty_list_has_no_items_and_no_neighbours(self):
        data = self.listing()
        self.assertEqual(data['items'], [])
        self.assertEqual(data['_meta'], {'page': 1, 'per_page': 10,
                                         'total_pages': 0, 'total_items': 0})
        self.assertIsNone(data['_links']['next'])
        self.assertIsNone(data['_links']['prev'])


class EventDetailTests(EventsApiCase):
    def test_the_detail_adds_the_going_list_and_the_holiday(self):
        event_id = self.create('alice', capacity=5, cohosts=['carol'])['id']
        self.rsvp(event_id, 'dave', 'going')
        self.rsvp(event_id, 'bob', 'going')
        self.rsvp(event_id, 'carol', 'maybe')
        data = self.detail(event_id, 'bob')
        self.assertEqual(set(data), DETAIL_KEYS)
        self.assertEqual(data['going'], [self.user_ref('dave'),
                                         self.user_ref('bob')])
        self.assertIsNone(data['holiday'])
        self.assertEqual(data['my_rsvp'], 'going')
        self.assertEqual(data['counts'], {'going': 2, 'maybe': 1,
                                          'not_going': 0, 'waitlist': 0})
        self.assertEqual(data['cohosts'], [self.user_ref('carol')])
        self.assertEqual(data['_links'], {'self': f'/api/events/{event_id}'})

    def test_the_detail_matches_the_list_item(self):
        event_id = self.create('alice', end_time='12:00')['id']
        self.rsvp(event_id, 'bob', 'going')
        item = self.listing('bob')['items'][0]
        data = self.detail(event_id, 'bob')
        self.assertEqual({key: data[key] for key in ITEM_KEYS}, item)

    def test_waitlisted_and_other_answers_are_not_in_the_going_list(self):
        event_id = self.plant(capacity=1)
        self.rsvp(event_id, 'bob', 'going')
        self.rsvp(event_id, 'carol', 'going')
        self.rsvp(event_id, 'dave', 'maybe')
        self.assertEqual(self.detail(event_id)['going'],
                         [self.user_ref('bob')])

    def test_an_unknown_event_is_404(self):
        for event_id in UNKNOWN_IDS:
            with self.subTest(event_id=event_id):
                response = self.send('get', f'/api/events/{event_id}', 'bob')
                self.assert_error(response, 404, 'Not Found')

    def test_a_draft_is_404_for_a_user_who_does_not_host_it(self):
        event_id = self.create('alice', publish=False,
                               cohosts=['carol'])['id']
        for name in ('bob', 'dave'):
            with self.subTest(user=name):
                response = self.send('get', f'/api/events/{event_id}', name)
                self.assert_error(response, 404, 'Not Found')

    def test_a_draft_is_open_to_its_creator_and_a_cohost(self):
        event_id = self.create('alice', publish=False,
                               cohosts=['carol'])['id']
        for name in ('alice', 'carol'):
            with self.subTest(user=name):
                data = self.detail(event_id, name)
                self.assertEqual(data['status'], 'draft')

    def test_a_cancelled_event_still_has_a_detail(self):
        event_id = self.plant(status='cancelled')
        self.assertEqual(self.detail(event_id)['status'], 'cancelled')

    def test_an_event_past_its_end_shows_as_ended(self):
        event_id = self.plant_ended()
        self.assertEqual(self.detail(event_id)['status'], 'ended')

    def test_the_holiday_is_the_sentence_holiday_message_gives(self):
        event_id = self.create('alice', country='DE')['id']
        self.holiday.reset_mock()
        sentence = '2030-01-01 is New Year in Germany'
        self.holiday.return_value = sentence
        data = self.detail(event_id)
        self.assertEqual(data['holiday'], sentence)
        day, country = self.holiday.call_args[0]
        self.assertEqual(day.date().isoformat(), data['starts_at'][:10])
        self.assertEqual(country, 'DE')

    def test_the_holiday_is_null_when_there_is_none(self):
        event_id = self.create('alice')['id']
        self.holiday.return_value = None
        self.assertIsNone(self.detail(event_id)['holiday'])

    def test_a_failed_holiday_lookup_changes_nothing_else(self):
        event_id = self.create('alice', capacity=3)['id']
        self.rsvp(event_id, 'bob', 'going')
        self.holiday.return_value = '2030-01-01 is New Year in Germany'
        with_holiday = self.detail(event_id)
        self.holiday.side_effect = RuntimeError('upstream is down')
        without = self.detail(event_id)
        self.assertIsNone(without['holiday'])
        self.assertEqual(
            {key: value for key, value in without.items()
             if key != 'holiday'},
            {key: value for key, value in with_holiday.items()
             if key != 'holiday'})

    def test_the_holiday_is_looked_up_for_an_event_without_a_country(self):
        self.get_countries.return_value = None
        event_id = self.create('alice', country=DROP)['id']
        data = self.detail(event_id)
        self.assertIsNone(data['country'])
        self.assertIsNone(data['holiday'])
        self.assertIsNone(self.holiday.call_args[0][1])


class CreateEventTests(EventsApiCase):
    def test_an_event_is_published_by_default(self):
        data = self.create('alice')
        self.assertEqual(data['status'], 'published')
        self.assertEqual(self.listed_ids(), [data['id']])

    def test_publish_true_publishes_and_false_makes_a_draft(self):
        published = self.create('alice', publish=True)
        draft = self.create('alice', publish=False)
        self.assertEqual(published['status'], 'published')
        self.assertEqual(draft['status'], 'draft')
        self.assertEqual(self.listed_ids(), [published['id']])

    def test_the_answer_is_201_with_the_detail_shape(self):
        response = self.send('post', '/api/events', 'alice',
                             json=self.body(end_time='12:30', capacity=4,
                                            cohosts=['bob', 'carol']))
        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        self.assertEqual(set(data), DETAIL_KEYS)
        self.assertEqual(data['title'], 'Rooftop meetup')
        self.assertEqual(data['description'], 'Bring snacks')
        self.assertEqual(data['place'], 'The roof')
        self.assertEqual(data['country'], 'DE')
        self.assertTrue(data['starts_at'].endswith('T10:00:00+00:00'))
        self.assertTrue(data['ends_at'].endswith('T12:30:00+00:00'))
        self.assertEqual(data['capacity'], 4)
        self.assertEqual(data['creator'], self.user_ref('alice'))
        self.assertEqual(data['cohosts'], [self.user_ref('bob'),
                                           self.user_ref('carol')])
        self.assertEqual(data['counts'], {'going': 0, 'maybe': 0,
                                          'not_going': 0, 'waitlist': 0})
        self.assertEqual(data['going'], [])
        self.assertIsNone(data['my_rsvp'])
        self.assertIsNone(data['holiday'])
        self.assertEqual(data['_links'],
                         {'self': f"/api/events/{data['id']}"})

    def test_the_end_defaults_to_null_and_the_capacity_to_unlimited(self):
        data = self.create('alice')
        self.assertIsNone(data['ends_at'])
        self.assertIsNone(data['capacity'])
        self.assertEqual(data['cohosts'], [])

    def test_the_description_is_optional(self):
        data = self.create('alice', description=DROP)
        self.assertIsNone(data['description'])

    def test_the_holiday_is_looked_up_for_the_new_event(self):
        self.holiday.return_value = '2030-01-01 is New Year in Germany'
        data = self.create('alice')
        self.assertEqual(data['holiday'], '2030-01-01 is New Year in Germany')

    def test_the_event_is_stored_for_the_caller(self):
        data = self.create('carol', publish=False)
        with self.app.app_context():
            event = db.session.get(Event, data['id'])
            self.assertEqual(event.creator_id, self.ids['carol'])
            self.assertEqual(event.status, 'draft')
            self.assertEqual(event.title, 'Rooftop meetup')

    def test_a_draft_can_be_read_by_its_creator_after_creating_it(self):
        data = self.create('alice', publish=False)
        self.assertEqual(self.detail(data['id'], 'alice')['status'], 'draft')
        response = self.send('get', f"/api/events/{data['id']}", 'bob')
        self.assert_error(response, 404, 'Not Found')

    def test_fields_that_are_not_part_of_the_body_are_ignored(self):
        data = self.create('alice', status='cancelled', creator_id=99,
                           id=77)
        self.assertEqual(data['status'], 'published')
        self.assertEqual(data['creator'], self.user_ref('alice'))
        self.assertNotEqual(data['id'], 77)

    def test_a_start_in_the_past_is_400_for_a_draft_too(self):
        past = utcnow() - timedelta(hours=1)
        for publish in (True, False):
            with self.subTest(publish=publish):
                data = self.body(date=past.strftime('%Y-%m-%d'),
                                 start_time=past.strftime('%H:%M'),
                                 publish=publish)
                response = self.send('post', '/api/events', 'alice',
                                     json=data)
                self.assert_error(response, 400, 'Bad Request')
                self.assertEqual(response.get_json()['message'],
                                 'The start must be in the future.')
        self.assertEqual(self.event_count(), 0)

    def test_a_body_that_is_not_a_json_object_is_400(self):
        for kwargs in NOT_OBJECTS:
            with self.subTest(kwargs=kwargs):
                response = self.send('post', '/api/events', 'alice',
                                     **kwargs)
                self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.event_count(), 0)

    def test_an_invalid_field_is_400_and_creates_nothing(self):
        cases = {
            'no title': {'title': DROP},
            'blank title': {'title': '   '},
            'title not text': {'title': 5},
            'long title': {'title': 'x' * 121},
            'description not text': {'description': 5},
            'long description': {'description': 'x' * 2001},
            'no place': {'place': DROP},
            'blank place': {'place': ' '},
            'long place': {'place': 'x' * 201},
            'no date': {'date': DROP},
            'date as words': {'date': 'tomorrow'},
            'date out of range': {'date': '2030-13-01'},
            'date not text': {'date': 20300101},
            'no start time': {'start_time': DROP},
            'start time out of range': {'start_time': '25:00'},
            'start time without zero': {'start_time': '9:00'},
            'end before start': {'end_time': '09:00'},
            'end as words': {'end_time': 'noon'},
            'start in the past': {'days': -1},
            'capacity zero': {'capacity': 0},
            'capacity negative': {'capacity': -1},
            'capacity as words': {'capacity': 'many'},
            'capacity boolean': {'capacity': True},
            'capacity fraction': {'capacity': 2.5},
            'capacity too large': {'capacity': 2 ** 31},
            'cohosts as text': {'cohosts': 'carol'},
            'cohost not text': {'cohosts': [5]},
            'cohost unknown': {'cohosts': ['ghost']},
            'creator as cohost': {'cohosts': ['alice']},
            'too many cohosts': {'cohosts': ['bob', 'carol', 'dave',
                                             'erin']},
            'publish as words': {'publish': 'yes'},
            'publish as number': {'publish': 1},
            'publish null': {'publish': None},
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                data = self.body(overrides.pop('days', 3), **overrides)
                response = self.send('post', '/api/events', 'alice',
                                     json=data)
                self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.event_count(), 0)

    def test_the_country_must_come_from_the_list_when_there_is_one(self):
        cases = {'no country': DROP, 'not in the list': 'ZZ',
                 'not a code': 'Germany', 'not text': 5}
        for name, value in cases.items():
            with self.subTest(name):
                response = self.send('post', '/api/events', 'alice',
                                     json=self.body(country=value))
                self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.event_count(), 0)
        self.assertEqual(self.create('alice', country='de')['country'], 'DE')
        self.assertEqual(self.create('alice', country='VN')['country'], 'VN')

    def test_the_country_is_optional_when_there_is_no_list(self):
        self.get_countries.return_value = None
        self.assertIsNone(self.create('alice', country=DROP)['country'])
        self.assertIsNone(self.create('alice', country='')['country'])
        self.assertEqual(self.create('alice', country='zz')['country'], 'ZZ')
        self.assertEqual(self.create('alice', country='DE')['country'], 'DE')

    def test_the_country_must_still_be_a_code_when_there_is_no_list(self):
        self.get_countries.return_value = None
        for value in ('D', 'DEU', 'D1', 5):
            with self.subTest(country=value):
                response = self.send('post', '/api/events', 'alice',
                                     json=self.body(country=value))
                self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.event_count(), 0)


class RsvpTests(EventsApiCase):
    def test_going_answers_going_with_no_position_and_the_counts(self):
        event_id = self.create('alice')['id']
        response = self.rsvp(event_id, 'bob', 'going')
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(set(data), {'status', 'waitlist_position',
                                     'counts'})
        self.assertEqual(data['status'], 'going')
        self.assertIsNone(data['waitlist_position'])
        self.assertEqual(data['counts'], {'going': 1, 'maybe': 0,
                                          'not_going': 0, 'waitlist': 0})
        self.assertEqual(self.rsvp_rows(event_id), {'bob': 'going'})

    def test_maybe_and_not_going_are_stored_and_counted(self):
        event_id = self.create('alice')['id']
        maybe = self.rsvp(event_id, 'bob', 'maybe').get_json()
        refused = self.rsvp(event_id, 'carol', 'not_going').get_json()
        self.assertEqual(maybe['status'], 'maybe')
        self.assertIsNone(maybe['waitlist_position'])
        self.assertEqual(refused['status'], 'not_going')
        self.assertEqual(refused['counts'], {'going': 0, 'maybe': 1,
                                             'not_going': 1, 'waitlist': 0})
        self.assertEqual(self.rsvp_rows(event_id),
                         {'bob': 'maybe', 'carol': 'not_going'})

    def test_a_changed_answer_replaces_the_old_one(self):
        event_id = self.create('alice')['id']
        self.rsvp(event_id, 'bob', 'going')
        data = self.rsvp(event_id, 'bob', 'not_going').get_json()
        self.assertEqual(data['counts'], {'going': 0, 'maybe': 0,
                                          'not_going': 1, 'waitlist': 0})
        self.assertEqual(self.rsvp_rows(event_id), {'bob': 'not_going'})

    def test_the_same_answer_twice_is_still_200(self):
        event_id = self.create('alice')['id']
        self.rsvp(event_id, 'bob', 'going')
        response = self.rsvp(event_id, 'bob', 'going')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['counts']['going'], 1)

    def test_a_full_event_puts_going_on_the_waitlist_with_the_position(self):
        event_id = self.create('alice', capacity=1)['id']
        first = self.rsvp(event_id, 'bob', 'going').get_json()
        second = self.rsvp(event_id, 'carol', 'going').get_json()
        third = self.rsvp(event_id, 'dave', 'going').get_json()
        self.assertEqual(first['status'], 'going')
        self.assertIsNone(first['waitlist_position'])
        self.assertEqual(second['status'], 'waitlist')
        self.assertEqual(second['waitlist_position'], 1)
        self.assertEqual(third['status'], 'waitlist')
        self.assertEqual(third['waitlist_position'], 2)
        self.assertEqual(third['counts'], {'going': 1, 'maybe': 0,
                                           'not_going': 0, 'waitlist': 2})

    def test_asking_again_repeats_the_waitlist_position(self):
        event_id = self.create('alice', capacity=1)['id']
        self.rsvp(event_id, 'bob', 'going')
        self.rsvp(event_id, 'carol', 'going')
        self.rsvp(event_id, 'dave', 'going')
        again = self.rsvp(event_id, 'dave', 'going').get_json()
        self.assertEqual(again['status'], 'waitlist')
        self.assertEqual(again['waitlist_position'], 2)

    def test_a_freed_place_goes_to_the_head_of_the_waitlist(self):
        event_id = self.create('alice', capacity=1)['id']
        self.rsvp(event_id, 'bob', 'going')
        self.rsvp(event_id, 'carol', 'going')
        self.rsvp(event_id, 'dave', 'going')
        self.rsvp(event_id, 'bob', 'not_going')
        self.assertEqual(self.detail(event_id, 'carol')['my_rsvp'], 'going')
        self.assertEqual(self.detail(event_id, 'dave')['my_rsvp'],
                         'waitlist')
        again = self.rsvp(event_id, 'dave', 'going').get_json()
        self.assertEqual(again['status'], 'waitlist')
        self.assertEqual(again['waitlist_position'], 1)

    def test_a_waitlisted_user_who_answers_maybe_leaves_the_queue(self):
        event_id = self.create('alice', capacity=1)['id']
        self.rsvp(event_id, 'bob', 'going')
        self.rsvp(event_id, 'carol', 'going')
        data = self.rsvp(event_id, 'carol', 'maybe').get_json()
        self.assertEqual(data['status'], 'maybe')
        self.assertIsNone(data['waitlist_position'])
        self.assertEqual(data['counts']['waitlist'], 0)

    def test_a_draft_is_409_for_its_hosts(self):
        event_id = self.create('alice', publish=False,
                               cohosts=['carol'])['id']
        for name in ('alice', 'carol'):
            with self.subTest(user=name):
                response = self.rsvp(event_id, name, 'going')
                self.assert_error(response, 409, 'Conflict')
        self.assertEqual(self.rsvp_rows(event_id), {})

    def test_a_draft_is_404_for_everyone_who_does_not_host_it(self):
        event_id = self.create('alice', publish=False,
                               cohosts=['carol'])['id']
        for name in ('bob', 'dave'):
            with self.subTest(user=name):
                response = self.rsvp(event_id, name, 'going')
                self.assert_error(response, 404, 'Not Found')
                response = self.send('get', f'/api/events/{event_id}', name)
                self.assert_error(response, 404, 'Not Found')
        self.assertEqual(self.rsvp_rows(event_id), {})

    def test_a_cancelled_event_is_409(self):
        event_id = self.plant(status='cancelled')
        for name in ('alice', 'bob'):
            with self.subTest(user=name):
                response = self.rsvp(event_id, name, 'going')
                self.assert_error(response, 409, 'Conflict')
        self.assertEqual(self.rsvp_rows(event_id), {})

    def test_an_ended_event_is_409_whether_stored_or_by_the_clock(self):
        by_clock = self.plant_ended()
        stored = self.plant_ended(status='ended')
        for event_id in (by_clock, stored):
            with self.subTest(event_id=event_id):
                response = self.rsvp(event_id, 'bob', 'going')
                self.assert_error(response, 409, 'Conflict')
                self.assertEqual(self.rsvp_rows(event_id), {})

    def test_the_closed_event_answer_comes_before_a_bad_status(self):
        event_id = self.create('alice', publish=False)['id']
        response = self.rsvp(event_id, 'alice', 'sure')
        self.assert_error(response, 409, 'Conflict')
        cancelled = self.plant(status='cancelled')
        response = self.rsvp(cancelled, 'bob', 'sure')
        self.assert_error(response, 409, 'Conflict')

    def test_a_draft_that_is_not_yours_is_404_before_a_bad_status(self):
        event_id = self.create('alice', publish=False)['id']
        response = self.rsvp(event_id, 'bob', 'sure')
        self.assert_error(response, 404, 'Not Found')

    def test_a_bad_status_is_400_and_stores_nothing(self):
        event_id = self.create('alice')['id']
        for status in ('waitlist', 'GOING', 'sure', '', None, 5, ['going'],
                       {'going': True}, True):
            with self.subTest(status=status):
                response = self.rsvp(event_id, 'bob', status)
                self.assert_error(response, 400, 'Bad Request')
        response = self.send('post', f'/api/events/{event_id}/rsvp', 'bob',
                             json={})
        self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.rsvp_rows(event_id), {})

    def test_a_body_that_is_not_a_json_object_is_400(self):
        event_id = self.create('alice')['id']
        for kwargs in NOT_OBJECTS:
            with self.subTest(kwargs=kwargs):
                response = self.send('post', f'/api/events/{event_id}/rsvp',
                                     'bob', **kwargs)
                self.assert_error(response, 400, 'Bad Request')
        self.assertEqual(self.rsvp_rows(event_id), {})

    def test_an_unknown_event_is_404(self):
        for event_id in UNKNOWN_IDS:
            with self.subTest(event_id=event_id):
                response = self.rsvp(event_id, 'bob', 'going')
                self.assert_error(response, 404, 'Not Found')

    def test_a_bad_status_on_an_unknown_event_is_404(self):
        response = self.rsvp(999999, 'bob', 'sure')
        self.assert_error(response, 404, 'Not Found')


class OtherRoutesTests(EventsApiCase):
    def test_the_event_error_handler_leaves_a_bookmark_404_alone(self):
        user_id = self.ids['alice']
        for method, url, kwargs in (
                ('delete', f'/api/users/{user_id}/bookmarks/999999', {}),
                ('post', f'/api/users/{user_id}/bookmarks',
                 {'json': {'post_id': 999999}})):
            with self.subTest(method=method):
                response = self.send(method, url, 'alice', **kwargs)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.get_json(), {'error': 'Not Found'})
        response = self.send('get', '/api/events/999999', 'alice')
        self.assert_error(response, 404, 'Not Found')

    def test_the_event_error_handler_leaves_a_bookmark_400_alone(self):
        response = self.send(
            'post', f"/api/users/{self.ids['alice']}/bookmarks", 'alice',
            json={'post_id': 'one'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {
            'error': 'Bad Request',
            'message': 'must include an integer post_id field'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
