#!/usr/bin/env python
from datetime import date, datetime
import importlib
import os
import unittest
from unittest import mock
import requests
from app import create_app, countries, holidays
from app.holidays import holiday_message, holiday_on, reset_cache
from app.ttl_cache import TTLCache
import config
from config import Config

DAY = 24 * 60 * 60
HOLIDAYS_URL = 'http://localhost/stub/PublicHolidays'
COUNTRIES_URL = 'http://localhost/stub/AvailableCountries'
TODAY = datetime(2027, 6, 15, 12, 0)
NEW_YEAR = date(2027, 1, 1)
CHRISTMAS = date(2027, 12, 25)

AVAILABLE = [
    {'countryCode': 'FR', 'name': 'France'},
    {'countryCode': 'DE', 'name': 'Germany'},
]


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    NAGER_API_URL = COUNTRIES_URL
    NAGER_HOLIDAYS_URL = HOLIDAYS_URL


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


def holiday(day, name, **fields):
    entry = {'date': day.isoformat(), 'localName': name, 'name': name,
             'countryCode': 'FR', 'fixed': True, 'global': True,
             'counties': None, 'launchYear': None, 'types': ['Public']}
    entry.update(fields)
    return entry


FAILURES = {
    'timeout': {'side_effect': requests.exceptions.Timeout()},
    'connection error': {'side_effect': requests.exceptions.ConnectionError()},
    'server error': {'return_value': upstream_response(status_code=500)},
    'malformed json': {'return_value': upstream_response(
        json_error=malformed_json())},
    'unexpected shape': {'return_value': upstream_response(payload={})},
}


class HolidaysTestBase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        for module in (holidays, countries):
            patch_cache = mock.patch.object(
                module, 'cache',
                TTLCache(module.CACHE_TTL_SECONDS, clock=self.clock))
            patch_cache.start()
            self.addCleanup(patch_cache.stop)
        patch_now = mock.patch('app.holidays.utcnow', return_value=TODAY)
        self.utcnow = patch_now.start()
        self.addCleanup(patch_now.stop)
        patch_get = mock.patch('app.holidays.requests.get')
        self.get = patch_get.start()
        self.addCleanup(patch_get.stop)
        self.responses = {COUNTRIES_URL: upstream_response(payload=AVAILABLE)}
        self.get.side_effect = self.answer
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        self.addCleanup(self.app_context.pop)

    def answer(self, url, **kwargs):
        return self.responses.get(url, upstream_response(status_code=404))

    def stub_holidays(self, year, code, payload):
        self.responses['%s/%d/%s' % (HOLIDAYS_URL, year, code)] = (
            upstream_response(payload=payload))

    def fail_upstream(self, name):
        self.get.reset_mock(return_value=True, side_effect=True)
        for attribute, value in FAILURES[name].items():
            setattr(self.get, attribute, value)

    def restore_upstream(self):
        self.get.side_effect = self.answer

    def holiday_calls(self):
        return [call.args[0] for call in self.get.call_args_list
                if call.args[0].startswith(HOLIDAYS_URL)]


class HolidayOnCase(HolidaysTestBase):
    def setUp(self):
        super().setUp()
        self.stub_holidays(2027, 'FR', [
            holiday(NEW_YEAR, "New Year's Day"),
            holiday(CHRISTMAS, 'Christmas Day')])

    def test_a_nationwide_holiday_gives_its_english_name(self):
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.assertEqual(holiday_on(CHRISTMAS, 'FR'), 'Christmas Day')

    def test_the_name_field_is_used_not_the_local_name(self):
        self.stub_holidays(2027, 'DE', [
            holiday(NEW_YEAR, 'New Year', localName='Neujahr')])
        self.assertEqual(holiday_on(NEW_YEAR, 'DE'), 'New Year')

    def test_an_ordinary_day_is_none(self):
        self.assertIsNone(holiday_on(date(2027, 1, 2), 'FR'))

    def test_a_regional_only_entry_is_none(self):
        self.stub_holidays(2027, 'DE', [
            holiday(NEW_YEAR, 'Regional day', **{'global': False}),
            holiday(CHRISTMAS, 'Regional public day',
                    **{'global': False, 'types': ['Public']})])
        self.assertIsNone(holiday_on(NEW_YEAR, 'DE'))
        self.assertIsNone(holiday_on(CHRISTMAS, 'DE'))

    def test_an_entry_without_the_public_type_is_none(self):
        self.stub_holidays(2027, 'DE', [
            holiday(NEW_YEAR, 'Bank day', types=['Bank']),
            holiday(CHRISTMAS, 'Observance', types=['Observance', 'School'])])
        self.assertIsNone(holiday_on(NEW_YEAR, 'DE'))
        self.assertIsNone(holiday_on(CHRISTMAS, 'DE'))

    def test_public_among_other_types_counts(self):
        self.stub_holidays(2027, 'DE', [
            holiday(NEW_YEAR, 'Mixed day', types=['Bank', 'Public'])])
        self.assertEqual(holiday_on(NEW_YEAR, 'DE'), 'Mixed day')

    def test_missing_global_and_types_fields_count_as_nationwide(self):
        entry = {'date': NEW_YEAR.isoformat(), 'name': 'Bare day'}
        self.stub_holidays(2027, 'DE', [entry])
        self.assertEqual(holiday_on(NEW_YEAR, 'DE'), 'Bare day')

    def test_the_first_matching_entry_wins(self):
        self.stub_holidays(2027, 'DE', [
            holiday(NEW_YEAR, 'Regional day', **{'global': False}),
            holiday(NEW_YEAR, 'First national day'),
            holiday(NEW_YEAR, 'Second national day')])
        self.assertEqual(holiday_on(NEW_YEAR, 'DE'), 'First national day')

    def test_entries_without_a_usable_name_or_date_are_skipped(self):
        self.stub_holidays(2027, 'DE', [
            {'date': NEW_YEAR.isoformat()},
            {'date': NEW_YEAR.isoformat(), 'name': '   '},
            {'date': NEW_YEAR.isoformat(), 'name': 7},
            {'name': 'No date'},
            {'date': 20270101, 'name': 'Numeric date'},
            holiday(NEW_YEAR, '  Real day  ')])
        self.assertEqual(holiday_on(NEW_YEAR, 'DE'), 'Real day')

    def test_the_country_code_is_case_insensitive(self):
        self.assertEqual(holiday_on(NEW_YEAR, 'fr'), "New Year's Day")
        self.assertEqual(self.holiday_calls(), [HOLIDAYS_URL + '/2027/FR'])

    def test_the_configured_base_url_is_the_one_called(self):
        holiday_on(NEW_YEAR, 'FR')
        args, kwargs = self.get.call_args
        self.assertEqual(args[0], HOLIDAYS_URL + '/2027/FR')
        self.assertEqual(kwargs['timeout'], 5)

    def test_a_changed_base_url_is_followed(self):
        self.app.config['NAGER_HOLIDAYS_URL'] = 'http://127.0.0.1:9/other/'
        holiday_on(NEW_YEAR, 'FR')
        self.assertEqual(self.get.call_args.args[0],
                         'http://127.0.0.1:9/other/2027/FR')


class HolidayMessageCase(HolidaysTestBase):
    def setUp(self):
        super().setUp()
        self.stub_holidays(2027, 'FR', [holiday(NEW_YEAR, "New Year's Day")])
        self.stub_holidays(2027, 'ZZ', [holiday(NEW_YEAR, 'Unknown day')])

    def test_the_sentence_names_the_day_the_holiday_and_the_country(self):
        self.assertEqual(holiday_message(NEW_YEAR, 'FR'),
                         "2027-01-01 is New Year's Day in France")

    def test_a_lower_case_code_gives_the_same_sentence(self):
        self.assertEqual(holiday_message(NEW_YEAR, 'fr'),
                         "2027-01-01 is New Year's Day in France")

    def test_a_country_missing_from_the_list_falls_back_to_the_code(self):
        self.assertEqual(holiday_message(NEW_YEAR, 'ZZ'),
                         '2027-01-01 is Unknown day in ZZ')

    def test_without_a_country_list_the_code_stands_in(self):
        self.responses[COUNTRIES_URL] = upstream_response(status_code=500)
        self.assertEqual(holiday_message(NEW_YEAR, 'FR'),
                         "2027-01-01 is New Year's Day in FR")

    def test_a_day_that_is_not_a_holiday_gives_none(self):
        self.assertIsNone(holiday_message(date(2027, 1, 2), 'FR'))

    def test_a_regional_or_non_public_entry_gives_none(self):
        self.stub_holidays(2027, 'DE', [
            holiday(NEW_YEAR, 'Regional day', **{'global': False}),
            holiday(CHRISTMAS, 'Bank day', types=['Bank'])])
        self.assertIsNone(holiday_message(NEW_YEAR, 'DE'))
        self.assertIsNone(holiday_message(CHRISTMAS, 'DE'))

    def test_nothing_is_asked_for_a_country_that_is_not_two_letters(self):
        self.assertIsNone(holiday_message(NEW_YEAR, None))
        self.assertEqual(self.get.call_count, 0)


class HolidayCacheCase(HolidaysTestBase):
    def setUp(self):
        super().setUp()
        self.stub_holidays(2027, 'FR', [holiday(NEW_YEAR, "New Year's Day")])
        self.stub_holidays(2027, 'DE', [holiday(NEW_YEAR, 'Neujahr')])
        self.stub_holidays(2028, 'FR', [holiday(date(2028, 1, 1), 'Day 2028')])

    def test_a_second_call_the_same_day_makes_no_upstream_call(self):
        holiday_on(NEW_YEAR, 'FR')
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.assertEqual(len(self.holiday_calls()), 1)

    def test_one_answer_serves_every_date_of_that_year_and_country(self):
        holiday_on(NEW_YEAR, 'FR')
        self.assertIsNone(holiday_on(date(2027, 6, 1), 'FR'))
        self.assertEqual(len(self.holiday_calls()), 1)

    def test_each_year_and_country_is_asked_once(self):
        holiday_on(NEW_YEAR, 'FR')
        holiday_on(NEW_YEAR, 'DE')
        holiday_on(date(2028, 1, 1), 'FR')
        holiday_on(NEW_YEAR, 'FR')
        holiday_on(NEW_YEAR, 'DE')
        holiday_on(date(2028, 1, 1), 'FR')
        self.assertEqual(self.holiday_calls(), [
            HOLIDAYS_URL + '/2027/FR', HOLIDAYS_URL + '/2027/DE',
            HOLIDAYS_URL + '/2028/FR'])

    def test_an_answer_is_kept_for_a_day(self):
        holiday_on(NEW_YEAR, 'FR')
        self.clock.advance(DAY - 1)
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.assertEqual(len(self.holiday_calls()), 1)
        self.clock.advance(1)
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.assertEqual(len(self.holiday_calls()), 2)

    def test_404_and_204_are_cached_as_no_holidays(self):
        for status_code in (404, 204):
            with self.subTest(status_code=status_code):
                reset_cache()
                self.get.reset_mock()
                self.responses[HOLIDAYS_URL + '/2027/IT'] = upstream_response(
                    status_code=status_code, json_error=ValueError('empty'))
                self.assertIsNone(holiday_on(NEW_YEAR, 'IT'))
                self.assertIsNone(holiday_on(NEW_YEAR, 'IT'))
                self.assertEqual(len(self.holiday_calls()), 1)
                self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
                self.assertEqual(len(self.holiday_calls()), 2)
                self.clock.advance(DAY - 1)
                self.assertIsNone(holiday_on(NEW_YEAR, 'IT'))
                self.assertEqual(len(self.holiday_calls()), 2)
                self.clock.advance(1)
                self.assertIsNone(holiday_on(NEW_YEAR, 'IT'))
                self.assertEqual(len(self.holiday_calls()), 3)

    def test_an_empty_list_is_an_answer_not_a_failure(self):
        self.stub_holidays(2027, 'IT', [])
        self.assertIsNone(holiday_on(NEW_YEAR, 'IT'))
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.assertEqual(len(self.holiday_calls()), 2)

    def test_an_expired_answer_is_never_served(self):
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.clock.advance(DAY + 1)
        self.fail_upstream('timeout')
        self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
        self.assertEqual(self.get.call_count, 1)
        self.clock.advance(60)
        self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
        self.assertEqual(self.get.call_count, 2)

    def test_reset_cache_forgets_answers_and_the_failure_marker(self):
        holiday_on(NEW_YEAR, 'FR')
        self.fail_upstream('timeout')
        holiday_on(NEW_YEAR, 'DE')
        self.restore_upstream()
        self.assertIsNone(holiday_on(NEW_YEAR, 'DE'))
        reset_cache()
        self.assertEqual(holiday_on(NEW_YEAR, 'DE'), 'Neujahr')
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.assertEqual(len(self.holiday_calls()), 3)


class HolidayFailureCase(HolidaysTestBase):
    def setUp(self):
        super().setUp()
        self.stub_holidays(2027, 'FR', [holiday(NEW_YEAR, "New Year's Day")])
        self.stub_holidays(2027, 'DE', [holiday(NEW_YEAR, 'Neujahr')])

    def test_every_kind_of_failure_gives_none(self):
        for name in FAILURES:
            with self.subTest(failure=name):
                reset_cache()
                self.fail_upstream(name)
                self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
                self.assertIsNone(holiday_message(NEW_YEAR, 'FR'))

    def test_other_non_200_statuses_are_failures(self):
        for status_code in (301, 400, 403, 429, 500, 503):
            with self.subTest(status_code=status_code):
                reset_cache()
                self.get.reset_mock(return_value=True, side_effect=True)
                self.get.return_value = upstream_response(
                    status_code=status_code,
                    payload=[holiday(NEW_YEAR, 'Never shown')])
                self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
                self.assertEqual(self.get.call_count, 1)
                self.assertIsNone(holiday_on(NEW_YEAR, 'DE'))
                self.assertEqual(self.get.call_count, 1)

    def test_a_body_that_is_not_a_holiday_list_is_a_failure(self):
        bodies = ({}, 'oops', None, 7, {'name': 'x'},
                  [holiday(NEW_YEAR, 'Mixed'), 'oops'], [None], [7])
        for payload in bodies:
            with self.subTest(payload=payload):
                reset_cache()
                self.get.reset_mock(return_value=True, side_effect=True)
                self.get.return_value = upstream_response(payload=payload)
                self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
                self.assertIsNone(holiday_on(NEW_YEAR, 'DE'))
                self.assertEqual(self.get.call_count, 1)

    def test_a_failure_stops_every_country_and_year_for_a_minute(self):
        self.fail_upstream('timeout')
        self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
        self.assertEqual(self.get.call_count, 1)
        self.restore_upstream()
        self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
        self.assertIsNone(holiday_on(NEW_YEAR, 'DE'))
        self.assertIsNone(holiday_on(date(2028, 1, 1), 'FR'))
        self.assertIsNone(holiday_message(NEW_YEAR, 'DE'))
        self.assertEqual(self.get.call_count, 1)
        self.clock.advance(59)
        self.assertIsNone(holiday_on(NEW_YEAR, 'DE'))
        self.assertEqual(self.get.call_count, 1)

    def test_the_marker_expires_after_a_minute(self):
        self.fail_upstream('server error')
        self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
        self.restore_upstream()
        self.clock.advance(60)
        self.assertEqual(holiday_on(NEW_YEAR, 'DE'), 'Neujahr')
        self.assertEqual(self.get.call_count, 2)
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.assertEqual(self.get.call_count, 3)

    def test_a_failed_pair_is_asked_again_after_the_pause(self):
        self.fail_upstream('connection error')
        self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
        self.restore_upstream()
        self.clock.advance(60)
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")

    def test_a_fresh_answer_is_still_served_during_the_pause(self):
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.fail_upstream('timeout')
        self.assertIsNone(holiday_on(NEW_YEAR, 'DE'))
        self.assertEqual(self.get.call_count, 1)
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.assertEqual(self.get.call_count, 1)

    def test_a_failure_is_not_cached_as_no_holidays(self):
        self.fail_upstream('timeout')
        self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
        self.restore_upstream()
        self.clock.advance(60)
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")

    def test_failures_log_only_the_class_name_and_status(self):
        secret = 'secret-detail https://upstream.invalid/path?key=abc'
        with self.assertLogs(self.app.logger, level='WARNING') as logs:
            self.get.side_effect = requests.exceptions.ConnectionError(secret)
            holiday_on(NEW_YEAR, 'FR')
            reset_cache()
            self.get.side_effect = None
            self.get.return_value = upstream_response(
                status_code=502, payload={'detail': secret})
            holiday_on(NEW_YEAR, 'FR')
            reset_cache()
            self.get.return_value = upstream_response(
                json_error=requests.exceptions.JSONDecodeError(
                    secret, secret, 0))
            holiday_on(NEW_YEAR, 'FR')
            reset_cache()
            self.get.return_value = upstream_response(
                payload={'detail': secret})
            holiday_on(NEW_YEAR, 'FR')
        output = '\n'.join(logs.output)
        self.assertIn('ConnectionError', output)
        self.assertIn('502', output)
        self.assertIn('JSONDecodeError', output)
        self.assertNotIn('secret-detail', output)
        self.assertNotIn('upstream.invalid', output)
        self.assertNotIn('/2027/FR', output)


class YearWindowCase(HolidaysTestBase):
    def test_the_current_year_and_the_five_after_it_are_looked_up(self):
        for year in range(2027, 2033):
            with self.subTest(year=year):
                day = date(year, 1, 1)
                self.stub_holidays(year, 'FR', [holiday(day, 'Day %d' % year)])
                self.assertEqual(holiday_on(day, 'FR'), 'Day %d' % year)
        self.assertEqual(len(self.holiday_calls()), 6)

    def test_a_year_six_ahead_is_not_asked_about(self):
        self.stub_holidays(2033, 'FR', [holiday(date(2033, 1, 1), 'Far day')])
        self.assertIsNone(holiday_on(date(2033, 1, 1), 'FR'))
        self.assertIsNone(holiday_message(date(2033, 1, 1), 'FR'))
        self.assertEqual(self.get.call_count, 0)

    def test_an_absurd_year_is_not_asked_about(self):
        self.assertIsNone(holiday_on(date(9999, 12, 31), 'FR'))
        self.assertIsNone(holiday_on(date(1, 1, 1), 'FR'))
        self.assertEqual(self.get.call_count, 0)

    def test_a_past_year_is_not_asked_about(self):
        self.stub_holidays(2026, 'FR', [
            holiday(date(2026, 12, 25), 'Old day')])
        self.assertIsNone(holiday_on(date(2026, 12, 25), 'FR'))
        self.assertIsNone(holiday_on(date(1999, 1, 1), 'FR'))
        self.assertEqual(self.get.call_count, 0)

    def test_the_window_follows_the_clock(self):
        self.stub_holidays(2027, 'FR', [holiday(NEW_YEAR, "New Year's Day")])
        self.stub_holidays(2035, 'FR', [holiday(date(2035, 1, 1), 'Day 2035')])
        self.assertIsNone(holiday_on(date(2035, 1, 1), 'FR'))
        self.utcnow.return_value = datetime(2030, 12, 31, 23, 59)
        self.assertIsNone(holiday_on(NEW_YEAR, 'FR'))
        self.assertEqual(holiday_on(date(2035, 1, 1), 'FR'), 'Day 2035')
        self.assertEqual(self.holiday_calls(), [HOLIDAYS_URL + '/2035/FR'])

    def test_a_date_outside_the_window_never_sets_the_failure_marker(self):
        self.stub_holidays(2027, 'FR', [holiday(NEW_YEAR, "New Year's Day")])
        self.fail_upstream('server error')
        for day in (date(9999, 1, 1), date(2033, 1, 1), date(2026, 1, 1)):
            self.assertIsNone(holiday_on(day, 'FR'))
        self.assertEqual(self.get.call_count, 0)
        self.restore_upstream()
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")
        self.assertEqual(self.get.call_count, 1)


class DatetimeDayCase(HolidaysTestBase):
    def test_a_datetime_counts_as_its_date(self):
        self.stub_holidays(2027, 'FR', [holiday(NEW_YEAR, "New Year's Day")])
        self.assertEqual(holiday_on(datetime(2027, 1, 1, 15, 30), 'FR'),
                         "New Year's Day")
        self.assertEqual(holiday_message(datetime(2027, 1, 1, 23, 59), 'FR'),
                         "2027-01-01 is New Year's Day in France")
        self.assertIsNone(holiday_on(datetime(2027, 1, 2, 0, 0), 'FR'))


class NoCountryCase(HolidaysTestBase):
    def test_a_missing_or_malformed_country_makes_no_upstream_call(self):
        countries_given = (None, '', '   ', '\n', 'F', 'FRA', 'F1', '1F', 'F-',
                           ' FR', 'FR ', 'FR\n', 'ÉÉ', 7, ['FR'],
                           b'FR')
        for country in countries_given:
            with self.subTest(country=country):
                self.assertIsNone(holiday_on(NEW_YEAR, country))
                self.assertIsNone(holiday_message(NEW_YEAR, country))
        self.assertEqual(self.get.call_count, 0)

    def test_a_missing_country_does_not_set_the_failure_marker(self):
        self.stub_holidays(2027, 'FR', [holiday(NEW_YEAR, "New Year's Day")])
        self.assertIsNone(holiday_on(NEW_YEAR, None))
        self.assertEqual(holiday_on(NEW_YEAR, 'FR'), "New Year's Day")


class ConfigCase(unittest.TestCase):
    KEYS = ('NAGER_HOLIDAYS_URL', 'EVENTS_JOB_SECONDS')

    def setUp(self):
        self.addCleanup(importlib.reload, config)

    def reloaded(self, **values):
        with mock.patch.dict(os.environ):
            for key in self.KEYS:
                os.environ.pop(key, None)
            os.environ.update(values)
            return importlib.reload(config).Config

    def test_defaults(self):
        loaded = self.reloaded()
        self.assertEqual(loaded.NAGER_HOLIDAYS_URL,
                         'https://date.nager.at/api/v3/PublicHolidays')
        self.assertEqual(loaded.EVENTS_JOB_SECONDS, 300)

    def test_empty_values_fall_back_to_the_defaults(self):
        loaded = self.reloaded(NAGER_HOLIDAYS_URL='', EVENTS_JOB_SECONDS='')
        self.assertEqual(loaded.NAGER_HOLIDAYS_URL,
                         'https://date.nager.at/api/v3/PublicHolidays')
        self.assertEqual(loaded.EVENTS_JOB_SECONDS, 300)

    def test_environment_overrides(self):
        loaded = self.reloaded(
            NAGER_HOLIDAYS_URL='http://127.0.0.1:9/holidays',
            EVENTS_JOB_SECONDS='45')
        self.assertEqual(loaded.NAGER_HOLIDAYS_URL,
                         'http://127.0.0.1:9/holidays')
        self.assertEqual(loaded.EVENTS_JOB_SECONDS, 45)


if __name__ == '__main__':
    unittest.main(verbosity=2)
