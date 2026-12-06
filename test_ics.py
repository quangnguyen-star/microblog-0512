#!/usr/bin/env python
from datetime import datetime
from types import SimpleNamespace
import unittest
from unittest import mock
from app import create_app, countries
from app.ics import build_ics, escape_text, fold_line
from app.ttl_cache import TTLCache
from config import Config

NOW = datetime(2027, 1, 2, 3, 4, 5)
EURO = '€'
HAN = '\U00020bb7'

AVAILABLE = [
    {'countryCode': 'FR', 'name': 'France'},
    {'countryCode': 'DE', 'name': 'Germany'},
]


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    NAGER_API_URL = 'http://localhost/stub/AvailableCountries'


def make_event(**fields):
    values = {
        'id': 7, 'title': 'Launch party', 'description': 'Bring snacks',
        'place': 'Town hall', 'country': None,
        'starts_at': datetime(2027, 3, 4, 18, 30),
        'ends_at': datetime(2027, 3, 4, 20, 0, 15), 'status': 'scheduled'}
    values.update(fields)
    return SimpleNamespace(**values)


def physical_lines(data):
    """The lines of a file as they are on the wire, without the final CRLF."""
    assert data.endswith(b'\r\n')
    return data[:-2].split(b'\r\n')


def logical_lines(data):
    """The lines of a file after unfolding."""
    return data.decode('utf-8').replace('\r\n ', '').split('\r\n')[:-1]


def line_starting(data, name):
    found = [line for line in logical_lines(data)
             if line.startswith(name + ':')]
    return found[0] if found else None


class BuildIcsCase(unittest.TestCase):
    def build(self, now=NOW, **fields):
        return build_ics(make_event(**fields), now=now)

    def test_the_whole_file_for_a_plain_event(self):
        self.assertEqual(self.build(), (
            'BEGIN:VCALENDAR\r\n'
            'VERSION:2.0\r\n'
            'PRODID:-//Microblog//Events//EN\r\n'
            'BEGIN:VEVENT\r\n'
            'UID:event-7@microblog\r\n'
            'DTSTAMP:20270102T030405Z\r\n'
            'DTSTART:20270304T183000Z\r\n'
            'DTEND:20270304T200015Z\r\n'
            'SUMMARY:Launch party\r\n'
            'DESCRIPTION:Bring snacks\r\n'
            'LOCATION:Town hall\r\n'
            'END:VEVENT\r\n'
            'END:VCALENDAR\r\n').encode('utf-8'))

    def test_the_file_is_bytes(self):
        self.assertIsInstance(self.build(), bytes)

    def test_the_uid_comes_from_the_event_id(self):
        self.assertEqual(line_starting(self.build(id=1234), 'UID'),
                         'UID:event-1234@microblog')

    def test_start_and_end_are_utc_with_a_trailing_z(self):
        data = self.build(starts_at=datetime(2027, 12, 31, 23, 59, 58),
                          ends_at=datetime(2028, 1, 1, 0, 0, 1))
        self.assertEqual(line_starting(data, 'DTSTART'),
                         'DTSTART:20271231T235958Z')
        self.assertEqual(line_starting(data, 'DTEND'),
                         'DTEND:20280101T000001Z')

    def test_the_stamp_defaults_to_the_current_utc_time(self):
        moment = datetime(2030, 5, 6, 7, 8, 9)
        with mock.patch('app.ics.utcnow', return_value=moment):
            data = build_ics(make_event())
        self.assertEqual(line_starting(data, 'DTSTAMP'),
                         'DTSTAMP:20300506T070809Z')

    def test_the_real_clock_gives_a_well_formed_stamp(self):
        stamp = line_starting(build_ics(make_event()), 'DTSTAMP')
        self.assertRegex(stamp, r'^DTSTAMP:\d{8}T\d{6}Z$')

    def test_one_event_inside_one_calendar(self):
        lines = logical_lines(self.build())
        self.assertEqual(lines[0], 'BEGIN:VCALENDAR')
        self.assertEqual(lines[-1], 'END:VCALENDAR')
        self.assertEqual(lines.count('BEGIN:VEVENT'), 1)
        self.assertEqual(lines.count('END:VEVENT'), 1)
        self.assertIn('VERSION:2.0', lines)
        self.assertTrue(any(line.startswith('PRODID:') for line in lines))

    def test_a_cancelled_event_says_so(self):
        data = self.build(status='cancelled')
        lines = logical_lines(data)
        self.assertEqual(lines.count('STATUS:CANCELLED'), 1)
        self.assertLess(lines.index('STATUS:CANCELLED'),
                        lines.index('END:VEVENT'))

    def test_any_other_status_has_no_status_line(self):
        for status in ('scheduled', 'active', '', None):
            with self.subTest(status=status):
                self.assertIsNone(line_starting(self.build(status=status),
                                                'STATUS'))

    def test_the_description_line_is_left_out_when_empty(self):
        for description in ('', None, '   ', '\n'):
            with self.subTest(description=description):
                data = self.build(description=description)
                self.assertIsNone(line_starting(data, 'DESCRIPTION'))
                self.assertNotIn(b'DESCRIPTION', data)

    def test_the_location_line_is_left_out_without_a_place_or_country(self):
        for place in ('', None, '  '):
            with self.subTest(place=place):
                data = self.build(place=place)
                self.assertNotIn(b'LOCATION', data)


class EscapingCase(unittest.TestCase):
    def test_backslash_comma_semicolon_and_newline(self):
        self.assertEqual(escape_text('a\\b'), 'a\\\\b')
        self.assertEqual(escape_text('a,b'), 'a\\,b')
        self.assertEqual(escape_text('a;b'), 'a\\;b')
        self.assertEqual(escape_text('a\nb'), 'a\\nb')

    def test_every_kind_of_line_break_becomes_a_backslash_n(self):
        self.assertEqual(escape_text('a\r\nb\rc\nd'), 'a\\nb\\nc\\nd')

    def test_a_backslash_before_a_comma_is_escaped_once_each(self):
        self.assertEqual(escape_text('\\,'), '\\\\\\,')

    def test_control_characters_are_dropped_and_a_tab_is_kept(self):
        self.assertEqual(escape_text('a\x00b\x0bc\x0cd\x1fe\x7ff\tg'),
                         'abcdef\tg')

    def test_title_and_description_are_escaped_in_the_file(self):
        data = build_ics(make_event(title='Fish, chips; and \\ more',
                                    description='Line one\nLine two, here;'),
                         now=NOW)
        self.assertEqual(line_starting(data, 'SUMMARY'),
                         'SUMMARY:Fish\\, chips\\; and \\\\ more')
        self.assertEqual(line_starting(data, 'DESCRIPTION'),
                         'DESCRIPTION:Line one\\nLine two\\, here\\;')

    def test_text_cannot_start_a_new_line_in_the_file(self):
        data = build_ics(make_event(
            title='Hi\r\nEND:VEVENT\r\nBEGIN:VEVENT',
            description='x\rSTATUS:CANCELLED'), now=NOW)
        lines = logical_lines(data)
        self.assertEqual(lines.count('END:VEVENT'), 1)
        self.assertEqual(lines.count('BEGIN:VEVENT'), 1)
        self.assertNotIn('STATUS:CANCELLED', lines)
        self.assertEqual(line_starting(data, 'SUMMARY'),
                         'SUMMARY:Hi\\nEND:VEVENT\\nBEGIN:VEVENT')


class FoldingCase(unittest.TestCase):
    def test_a_short_line_is_left_alone(self):
        line = 'SUMMARY:' + 'a' * 67
        self.assertEqual(fold_line(line), line)

    def test_a_75_octet_line_is_not_folded_and_a_76_octet_line_is(self):
        self.assertNotIn('\r\n', fold_line('a' * 75))
        self.assertEqual(fold_line('a' * 76), 'a' * 75 + '\r\n ' + 'a')

    def test_continuation_lines_hold_a_space_and_74_octets(self):
        data = build_ics(make_event(title='a' * 200), now=NOW)
        summary = [line for line in physical_lines(data)
                   if line.startswith(b'SUMMARY:') or line.startswith(b' ')]
        self.assertEqual([len(line) for line in summary], [75, 75, 60])
        self.assertTrue(all(line.startswith(b' ') for line in summary[1:]))

    def test_a_multibyte_title_is_never_cut_inside_a_character(self):
        data = build_ics(make_event(title=EURO * 30), now=NOW)
        lines = physical_lines(data)
        summary = [line for line in lines
                   if line.startswith(b'SUMMARY:') or line.startswith(b' ')]
        self.assertEqual(summary, [
            b'SUMMARY:' + EURO.encode('utf-8') * 22,
            b' ' + EURO.encode('utf-8') * 8])
        self.assertEqual(line_starting(data, 'SUMMARY'),
                         'SUMMARY:' + EURO * 30)

    def test_every_physical_line_fits_75_octets_and_decodes_on_its_own(self):
        titles = ['é' * 100, EURO * 100, HAN * 100,
                  'ab' + 'é' * 99, 'a' + EURO * 99, 'abc' + HAN * 99]
        for title in titles:
            with self.subTest(title=title[:6]):
                data = build_ics(
                    make_event(title=title, description=title, place=title),
                    now=NOW)
                for line in physical_lines(data):
                    self.assertLessEqual(len(line), 75)
                    line.decode('utf-8')
                self.assertEqual(line_starting(data, 'SUMMARY'),
                                 'SUMMARY:' + title)

    def test_every_long_property_is_folded(self):
        data = build_ics(make_event(title='t' * 100, description='d' * 100,
                                    place='p' * 100), now=NOW)
        lines = physical_lines(data)
        self.assertTrue(all(len(line) <= 75 for line in lines))
        self.assertEqual(line_starting(data, 'DESCRIPTION'),
                         'DESCRIPTION:' + 'd' * 100)
        self.assertEqual(line_starting(data, 'LOCATION'),
                         'LOCATION:' + 'p' * 100)

    def test_an_escape_sequence_survives_unfolding(self):
        title = 'a' * 66 + ',;\\' + 'b' * 10
        data = build_ics(make_event(title=title), now=NOW)
        self.assertEqual(line_starting(data, 'SUMMARY'),
                         'SUMMARY:' + 'a' * 66 + '\\,\\;\\\\' + 'b' * 10)


class LineEndsCase(unittest.TestCase):
    def test_the_file_ends_with_a_crlf(self):
        self.assertTrue(build_ics(make_event(), now=NOW).endswith(b'\r\n'))

    def test_every_line_end_is_a_crlf(self):
        event = make_event(title='t' * 200, description='one\ntwo\r\nthree',
                           status='cancelled')
        data = build_ics(event, now=NOW)
        self.assertEqual(data.count(b'\r'), data.count(b'\r\n'))
        self.assertEqual(data.count(b'\n'), data.count(b'\r\n'))
        self.assertNotIn(b'\n', data.replace(b'\r\n', b''))
        self.assertNotIn(b'\r', data.replace(b'\r\n', b''))


class LocationCase(unittest.TestCase):
    def setUp(self):
        patch_cache = mock.patch.object(
            countries, 'cache', TTLCache(countries.CACHE_TTL_SECONDS))
        patch_cache.start()
        self.addCleanup(patch_cache.stop)
        patch_get = mock.patch('app.countries.requests.get')
        self.get = patch_get.start()
        self.addCleanup(patch_get.stop)
        self.get.return_value = mock.Mock(status_code=200)
        self.get.return_value.json.return_value = AVAILABLE
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        self.addCleanup(self.app_context.pop)

    def location(self, **fields):
        data = build_ics(make_event(**fields), now=NOW)
        return line_starting(data, 'LOCATION')

    def test_the_place_then_the_country_name(self):
        self.assertEqual(self.location(country='FR'),
                         'LOCATION:Town hall\\, France')

    def test_a_lower_case_code_is_understood(self):
        self.assertEqual(self.location(country='de'),
                         'LOCATION:Town hall\\, Germany')

    def test_a_country_alone_is_the_whole_location(self):
        for place in ('', None, '  '):
            with self.subTest(place=place):
                self.assertEqual(self.location(place=place, country='FR'),
                                 'LOCATION:France')

    def test_an_unknown_country_falls_back_to_the_code(self):
        self.assertEqual(self.location(country='zz'),
                         'LOCATION:Town hall\\, ZZ')

    def test_without_a_country_list_the_code_stands_in(self):
        self.get.return_value = mock.Mock(status_code=500)
        self.assertEqual(self.location(country='FR'),
                         'LOCATION:Town hall\\, FR')

    def test_no_country_means_no_country_lookup(self):
        for country in (None, ''):
            with self.subTest(country=country):
                self.assertEqual(self.location(country=country),
                                 'LOCATION:Town hall')
        self.assertEqual(self.get.call_count, 0)

    def test_the_place_is_escaped_and_kept_whole(self):
        self.assertEqual(self.location(place='Hall; 2nd floor, east',
                                       country='FR'),
                         'LOCATION:Hall\\; 2nd floor\\, east\\, France')


class NoAppContextCase(unittest.TestCase):
    def test_an_event_without_a_country_needs_no_app(self):
        data = build_ics(make_event(), now=NOW)
        self.assertIn(b'SUMMARY:Launch party\r\n', data)


if __name__ == '__main__':
    unittest.main(verbosity=2)
