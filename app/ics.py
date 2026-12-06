import re
from app.countries import country_name
from app.moderation import utcnow

PRODID = '-//Microblog//Events//EN'
MAX_LINE_OCTETS = 75
TIME_FORMAT = '%Y%m%dT%H%M%SZ'
CONTROL_CHARACTERS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


def escape_text(value):
    """Escape a text value per RFC 5545: backslash, comma, semicolon and
    every kind of line break. Other control characters are dropped."""
    value = value.replace('\r\n', '\n').replace('\r', '\n')
    value = CONTROL_CHARACTERS.sub('', value)
    return (value.replace('\\', '\\\\').replace(';', '\\;')
            .replace(',', '\\,').replace('\n', '\\n'))


def fold_line(line):
    """Split a content line into pieces of at most 75 octets, joined by a
    CRLF and one space. The space counts toward the 75 of the piece it opens,
    and a piece never ends inside a UTF-8 sequence."""
    pieces = []
    current = []
    size = 0
    for character in line:
        width = len(character.encode('utf-8'))
        if size + width > MAX_LINE_OCTETS:
            pieces.append(''.join(current))
            current = [' ']
            size = 1
        current.append(character)
        size += width
    pieces.append(''.join(current))
    return '\r\n'.join(pieces)


def location_of(event):
    parts = []
    place = (event.place or '').strip()
    if place:
        parts.append(place)
    if event.country:
        code = event.country.upper()
        parts.append(country_name(code) or code)
    return ', '.join(parts)


def build_ics(event, now=None):
    """Return the iCalendar file of an event as bytes.

    `event` needs id, title, description, place, country, starts_at, ends_at
    (naive UTC) and status. The file holds one VEVENT, uses CRLF line ends and
    folds every line at 75 octets.
    """
    if now is None:
        now = utcnow()
    lines = [
        'BEGIN:VCALENDAR',
        'VERSION:2.0',
        'PRODID:' + PRODID,
        'BEGIN:VEVENT',
        'UID:event-%s@microblog' % event.id,
        'DTSTAMP:' + now.strftime(TIME_FORMAT),
        'DTSTART:' + event.starts_at.strftime(TIME_FORMAT),
        'DTEND:' + event.ends_at.strftime(TIME_FORMAT),
        'SUMMARY:' + escape_text(event.title or ''),
    ]
    if (event.description or '').strip():
        lines.append('DESCRIPTION:' + escape_text(event.description))
    location = location_of(event)
    if location:
        lines.append('LOCATION:' + escape_text(location))
    if event.status == 'cancelled':
        lines.append('STATUS:CANCELLED')
    lines.extend(['END:VEVENT', 'END:VCALENDAR'])
    return ''.join(fold_line(line) + '\r\n' for line in lines).encode('utf-8')
