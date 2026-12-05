#!/usr/bin/env python
import re
import unittest
from unittest import mock
import requests
import sqlalchemy as sa
from app import create_app, db, countries
from app.countries import country_name, flag_emoji, get_countries
from app.models import User
from app.ttl_cache import TTLCache
from config import Config

SAVED = 'Your changes have been saved.'
NOT_A_CHOICE = 'Not a valid choice.'
UNAVAILABLE = 'Country list unavailable right now'
FRANCE_FLAG = '\U0001F1EB\U0001F1F7'
GERMANY_FLAG = '\U0001F1E9\U0001F1EA'
DAY = 24 * 60 * 60

AVAILABLE = [
    {'countryCode': 'FR', 'name': 'France'},
    {'countryCode': 'DE', 'name': 'Germany'},
    {'countryCode': 'AT', 'name': 'Austria'},
]


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    NAGER_API_URL = 'http://localhost/stub/AvailableCountries'


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def upstream_response(status_code=200, payload=None, json_error=None):
    response = mock.Mock(status_code=status_code)
    if json_error is not None:
        response.json.side_effect = json_error
    else:
        response.json.return_value = payload
    return response


def malformed_json():
    return requests.exceptions.JSONDecodeError('Expecting value', '<html>', 0)


FAILURES = {
    'timeout': {'side_effect': requests.exceptions.Timeout()},
    'connection error': {'side_effect': requests.exceptions.ConnectionError()},
    'server error': {'return_value': upstream_response(status_code=500)},
    'malformed json': {'return_value': upstream_response(
        json_error=malformed_json())},
    'unexpected shape': {'return_value': upstream_response(payload={})},
}


def option_tag(html, code):
    match = re.search(r'<option[^>]*value="%s"[^>]*>' % re.escape(code), html)
    return match.group(0) if match else None


def option_label(html, code):
    match = re.search(r'<option[^>]*value="%s"[^>]*>([^<]*)</option>'
                      % re.escape(code), html)
    return match.group(1) if match else None


class CountriesTestBase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patch_cache = mock.patch.object(
            countries, 'cache',
            TTLCache(countries.CACHE_TTL_SECONDS, clock=self.clock))
        patch_cache.start()
        self.addCleanup(patch_cache.stop)
        patch_get = mock.patch('app.countries.requests.get')
        self.get = patch_get.start()
        self.addCleanup(patch_get.stop)
        self.get.return_value = upstream_response(payload=AVAILABLE)
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def fail_upstream(self, name):
        self.get.reset_mock(return_value=True, side_effect=True)
        for attribute, value in FAILURES[name].items():
            setattr(self.get, attribute, value)


class CountryListCase(CountriesTestBase):
    def setUp(self):
        super().setUp()
        self.app_context = self.app.app_context()
        self.app_context.push()
        self.addCleanup(self.app_context.pop)

    def test_list_is_sorted_by_name(self):
        self.assertEqual(get_countries(), [
            ('AT', 'Austria'), ('FR', 'France'), ('DE', 'Germany')])

    def test_request_reads_the_configured_url_with_a_short_timeout(self):
        get_countries()
        args, kwargs = self.get.call_args
        self.assertEqual(args[0], TestConfig.NAGER_API_URL)
        self.assertEqual(kwargs['timeout'], 5)

    def test_malformed_entries_are_dropped(self):
        self.get.return_value = upstream_response(payload=[
            'FR', None, 7, {}, {'countryCode': 'FR'}, {'name': 'France'},
            {'countryCode': 'F', 'name': 'Short'},
            {'countryCode': 'FRA', 'name': 'Long'},
            {'countryCode': 'F1', 'name': 'Digit'},
            {'countryCode': 'FR\n', 'name': 'Newline'},
            {'countryCode': 7, 'name': 'Number'},
            {'countryCode': 'IT', 'name': ''},
            {'countryCode': 'IT', 'name': '   '},
            {'countryCode': 'IT', 'name': 7},
            {'countryCode': 'de', 'name': 'Germany'},
            {'countryCode': 'AT', 'name': 'Austria'},
        ])
        self.assertEqual(get_countries(), [('AT', 'Austria'),
                                           ('DE', 'Germany')])

    def test_a_payload_with_no_valid_entry_is_a_failure(self):
        for payload in ([], [{}], [{'countryCode': 'F', 'name': 'x'}], {},
                        {'countryCode': 'FR', 'name': 'France'}, 'oops', None):
            with self.subTest(payload=payload):
                countries.cache.clear()
                self.get.return_value = upstream_response(payload=payload)
                self.assertIsNone(get_countries())

    def test_every_kind_of_failure_gives_none(self):
        for name in FAILURES:
            with self.subTest(failure=name):
                countries.cache.clear()
                self.fail_upstream(name)
                self.assertIsNone(get_countries())

    def test_non_200_statuses_are_failures(self):
        for status_code in (301, 400, 404, 429, 503):
            with self.subTest(status_code=status_code):
                countries.cache.clear()
                self.get.return_value = upstream_response(
                    status_code=status_code, payload=AVAILABLE)
                self.assertIsNone(get_countries())

    def test_list_is_kept_for_a_day(self):
        get_countries()
        self.clock.advance(DAY - 1)
        self.assertEqual(len(get_countries()), 3)
        self.assertEqual(self.get.call_count, 1)
        self.clock.advance(1)
        self.assertEqual(len(get_countries()), 3)
        self.assertEqual(self.get.call_count, 2)

    def test_expired_list_is_served_while_the_service_is_down(self):
        expected = get_countries()
        self.clock.advance(DAY + 1)
        self.fail_upstream('timeout')
        self.assertEqual(get_countries(), expected)

    def test_no_retry_for_a_minute_after_a_failure(self):
        self.fail_upstream('connection error')
        self.assertIsNone(get_countries())
        self.clock.advance(59)
        self.assertIsNone(get_countries())
        self.assertEqual(self.get.call_count, 1)
        self.clock.advance(1)
        self.assertIsNone(get_countries())
        self.assertEqual(self.get.call_count, 2)

    def test_no_retry_for_a_minute_when_serving_the_expired_list(self):
        expected = get_countries()
        self.clock.advance(DAY)
        self.fail_upstream('server error')
        self.assertEqual(get_countries(), expected)
        self.clock.advance(59)
        self.assertEqual(get_countries(), expected)
        self.assertEqual(self.get.call_count, 1)
        self.clock.advance(1)
        self.assertEqual(get_countries(), expected)
        self.assertEqual(self.get.call_count, 2)

    def test_service_recovers_after_the_pause(self):
        self.fail_upstream('timeout')
        self.assertIsNone(get_countries())
        self.get.side_effect = None
        self.get.return_value = upstream_response(payload=AVAILABLE)
        self.assertIsNone(get_countries())
        self.clock.advance(60)
        self.assertEqual(len(get_countries()), 3)

    def test_failures_log_only_the_class_name_and_status(self):
        secret = 'secret-detail https://upstream.invalid/path?key=abc'
        with self.assertLogs(self.app.logger, level='WARNING') as logs:
            self.get.side_effect = requests.exceptions.ConnectionError(secret)
            get_countries()
            countries.cache.clear()
            self.get.side_effect = None
            self.get.return_value = upstream_response(
                status_code=502, payload={'detail': secret})
            get_countries()
            countries.cache.clear()
            self.get.return_value = upstream_response(
                json_error=requests.exceptions.JSONDecodeError(
                    secret, secret, 0))
            get_countries()
        output = '\n'.join(logs.output)
        self.assertIn('ConnectionError', output)
        self.assertIn('502', output)
        self.assertIn('JSONDecodeError', output)
        self.assertNotIn('secret-detail', output)
        self.assertNotIn('upstream.invalid', output)

    def test_country_name(self):
        self.assertEqual(country_name('FR'), 'France')
        self.assertEqual(country_name('fr'), 'France')
        self.assertIsNone(country_name('ZZ'))

    def test_country_name_of_nothing_asks_no_one(self):
        self.assertIsNone(country_name(None))
        self.assertIsNone(country_name(''))
        self.assertEqual(self.get.call_count, 0)

    def test_country_name_is_none_when_there_is_no_list(self):
        self.fail_upstream('timeout')
        self.assertIsNone(country_name('FR'))

    def test_flag_emoji_is_built_from_the_letters(self):
        self.assertEqual(flag_emoji('FR'), FRANCE_FLAG)
        self.assertEqual(flag_emoji('fr'), FRANCE_FLAG)
        self.assertEqual(flag_emoji('De'), GERMANY_FLAG)

    def test_flag_emoji_is_empty_for_anything_else(self):
        for code in (None, '', 'F', 'FRA', 'F1', '1F', 'F ', ' FR', 'FR\n',
                     'F-', 'ÉÉ', 7, ['FR']):
            with self.subTest(code=code):
                self.assertEqual(flag_emoji(code), '')


class EditProfileCountryCase(CountriesTestBase):
    def setUp(self):
        super().setUp()
        with self.app.app_context():
            user = User(username='alice', email='alice@example.com')
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            self.user_id = user.id
            self.token = user.get_token()
            db.session.commit()
        self.client = self.app.test_client()
        response = self.client.post('/auth/login', data={
            'username': 'alice', 'password': 'cat'})
        self.assertEqual(response.status_code, 302)

    def country_of_alice(self):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(User.country).where(User.id == self.user_id))

    def set_country(self, code):
        with self.app.app_context():
            db.session.get(User, self.user_id).country = code
            db.session.commit()

    def edit_page(self):
        response = self.client.get('/edit_profile')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def save(self, **fields):
        data = {'username': 'alice', 'about_me': ''}
        data.update(fields)
        response = self.client.post('/edit_profile', data=data,
                                    follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def profile(self):
        response = self.client.get('/user/alice')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def api_user(self):
        response = self.client.get(
            '/api/users/%d' % self.user_id,
            headers={'Authorization': 'Bearer ' + self.token})
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_edit_page_offers_a_blank_option_and_the_countries(self):
        html = self.edit_page()
        self.assertIn('Country', html)
        self.assertIn('<select', html)
        self.assertNotIn(UNAVAILABLE, html)
        self.assertEqual(option_label(html, ''), '')
        self.assertEqual(option_label(html, 'FR'), 'France')
        self.assertEqual(option_label(html, 'DE'), 'Germany')
        self.assertLess(html.index('>Austria<'), html.index('>France<'))
        self.assertLess(html.index('>France<'), html.index('>Germany<'))
        self.assertIn('selected', option_tag(html, ''))

    def test_saving_a_country_shows_the_flag_and_name_on_the_profile(self):
        html = self.save(country='FR')
        self.assertIn(SAVED, html)
        self.assertEqual(self.country_of_alice(), 'FR')
        self.assertIn('selected', option_tag(html, 'FR'))
        self.assertIn('%s France</small>' % FRANCE_FLAG, self.profile())
        self.assertEqual(self.api_user()['country'], 'FR')

    def test_profile_without_a_country_shows_nothing(self):
        profile = self.profile()
        self.assertNotIn('profile-country', profile)
        self.assertNotIn(FRANCE_FLAG, profile)
        self.assertIsNone(self.api_user()['country'])
        self.assertEqual(self.get.call_count, 0)

    def test_second_view_within_a_day_makes_no_new_upstream_call(self):
        self.edit_page()
        self.clock.advance(DAY - 1)
        self.edit_page()
        self.assertEqual(self.get.call_count, 1)
        self.clock.advance(1)
        self.edit_page()
        self.assertEqual(self.get.call_count, 2)

    def test_service_down_and_no_cache_shows_the_notice(self):
        self.fail_upstream('timeout')
        html = self.edit_page()
        self.assertIn(UNAVAILABLE, html)
        self.assertNotIn('<select', html)
        self.assertNotIn('name="country"', html)

    def test_service_down_keeps_the_saved_country_and_saves_the_rest(self):
        self.set_country('DE')
        self.fail_upstream('server error')
        html = self.save(about_me='hello there', country='FR')
        self.assertIn(SAVED, html)
        self.assertIn(UNAVAILABLE, html)
        self.assertEqual(self.country_of_alice(), 'DE')
        with self.app.app_context():
            user = db.session.get(User, self.user_id)
            self.assertEqual(user.about_me, 'hello there')
        self.assertIn('%s DE</small>' % GERMANY_FLAG, self.profile())

    def test_service_down_still_saves_the_username(self):
        self.fail_upstream('timeout')
        html = self.save(username='alice2')
        self.assertIn(SAVED, html)
        with self.app.app_context():
            self.assertEqual(
                db.session.get(User, self.user_id).username, 'alice2')

    def test_service_down_with_a_stale_cache_still_shows_names(self):
        self.save(country='FR')
        self.clock.advance(2 * DAY)
        self.fail_upstream('timeout')
        self.assertIn('%s France</small>' % FRANCE_FLAG, self.profile())
        html = self.edit_page()
        self.assertNotIn(UNAVAILABLE, html)
        self.assertEqual(option_label(html, 'FR'), 'France')
        self.assertIn('selected', option_tag(html, 'FR'))

    def test_each_kind_of_failure_gives_the_same_notice(self):
        for name in FAILURES:
            with self.subTest(failure=name):
                countries.cache.clear()
                self.fail_upstream(name)
                html = self.edit_page()
                self.assertIn(UNAVAILABLE, html)
                self.assertNotIn('<select', html)

    def test_no_retry_within_a_minute_after_a_failure(self):
        self.set_country('DE')
        self.fail_upstream('timeout')
        self.edit_page()
        self.clock.advance(30)
        self.edit_page()
        self.profile()
        self.assertEqual(self.get.call_count, 1)
        self.clock.advance(30)
        self.edit_page()
        self.assertEqual(self.get.call_count, 2)

    def test_failure_text_never_reaches_the_page(self):
        secret = 'secret-detail https://upstream.invalid/path?key=abc'
        self.get.side_effect = requests.exceptions.ConnectionError(secret)
        html = self.edit_page()
        self.assertIn(UNAVAILABLE, html)
        self.assertNotIn('secret-detail', html)
        self.assertNotIn('upstream.invalid', html)

    def test_clearing_the_country_with_the_blank_option_sets_null(self):
        self.save(country='FR')
        html = self.save(country='')
        self.assertIn(SAVED, html)
        self.assertIsNone(self.country_of_alice())
        self.assertIsNone(self.api_user()['country'])
        profile = self.profile()
        self.assertNotIn('profile-country', profile)
        self.assertNotIn(FRANCE_FLAG, profile)

    def test_an_unknown_code_is_a_form_error(self):
        self.set_country('FR')
        for code in ('XX', 'fr', 'FRA', ' FR', 'France'):
            with self.subTest(code=code):
                html = self.save(username='alice2', country=code)
                self.assertIn(NOT_A_CHOICE, html)
                self.assertNotIn(SAVED, html)
                self.assertEqual(self.country_of_alice(), 'FR')
                with self.app.app_context():
                    self.assertEqual(
                        db.session.get(User, self.user_id).username, 'alice')

    def test_a_saved_code_missing_from_the_list_is_still_offered(self):
        self.set_country('XK')
        html = self.edit_page()
        self.assertEqual(option_label(html, 'XK'), 'XK')
        self.assertIn('selected', option_tag(html, 'XK'))
        self.assertIn(SAVED, self.save(about_me='hello', country='XK'))
        self.assertEqual(self.country_of_alice(), 'XK')

    def test_saving_other_fields_never_wipes_a_code_missing_from_the_list(self):
        self.set_country('XK')
        self.assertIn(SAVED, self.save(about_me='hello'))
        self.assertEqual(self.country_of_alice(), 'XK')

    def test_profile_falls_back_to_the_code_for_an_unknown_name(self):
        self.set_country('XK')
        self.assertIn('%s XK</small>' % flag_emoji('XK'), self.profile())

    def test_a_submission_without_a_country_field_keeps_the_saved_one(self):
        self.set_country('FR')
        self.assertIn(SAVED, self.save(about_me='hello'))
        self.assertEqual(self.country_of_alice(), 'FR')

    def test_country_is_read_only_over_the_api(self):
        self.set_country('FR')
        response = self.client.put(
            '/api/users/%d' % self.user_id,
            json={'country': 'DE', 'about_me': 'hello'},
            headers={'Authorization': 'Bearer ' + self.token})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['country'], 'FR')
        self.assertEqual(response.get_json()['about_me'], 'hello')
        self.assertEqual(self.country_of_alice(), 'FR')


if __name__ == '__main__':
    unittest.main(verbosity=2)
