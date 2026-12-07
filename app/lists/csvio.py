"""Importing and exporting lists as CSV.

A list's CSV is one handle (username) per line. The import reads the first
column of each record, drops a leading @ and skips blank lines, which still
count for the line numbers it reports. Line numbers are the file's own: a
record that a quoted field spreads over several lines is reported at the
line where it starts.

A username can start with a character a spreadsheet reads as a formula or
that the import would take for markup (an @), so the export puts a ' in front
of any that does, and the import takes that ' off again. The import refuses a
control character, so the export leaves out an account whose username holds
one: it could be added by id, but its handle could never be imported.

Every function that writes commits once and raises ListError.
"""
from dataclasses import dataclass, field
import csv
import io
import re
from flask_babel import lazy_gettext as _l
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.lists import ListError
from app.lists.lists import MEMBER_LIMIT, blocked_with, not_found
from app.lists.members import lock_list, members_query, place, refusal_of
from app.lists.text import is_plain
from app.models import ListMember, User
from app.moderation import utcnow

IMPORT_LIMIT = 500
BOM = '\N{ZERO WIDTH NO-BREAK SPACE}'
# 500 handles of at most 64 characters each fit with room to spare
CSV_MAX_CHARS = 100_000
LINE_BREAKS = '\r\n'
# What a spreadsheet reads as a formula (= + - @, and a tab or CR that hides
# one), after any ' that an earlier export put in front. A value that starts
# like this gets one more ' on export, so the import can take exactly one off.
FORMULA_START = re.compile(r"'*[=+\-@\t\r]")


@dataclass
class Placement:
    """What an import did: how many accounts it added, how many were on the
    list already, and the lines it refused as {line, handle, reason} with
    reason unknown, blocked, left or full."""
    added: int = 0
    already: int = 0
    rejected: list = field(default_factory=list)


def export_csv(user_list, owner):
    """The handles of the accounts on `owner`'s list, one per line, in the
    order they were added. An account whose username the import would refuse
    (a control character or a surrogate in it) is left out."""
    if user_list.owner_id != owner.id:
        raise not_found()
    query = members_query(user_list).order_by(None).order_by(
        ListMember.added_at, User.id)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator='\n')
    for user in db.session.scalars(query):
        if is_plain(user.username):
            writer.writerow([escaped(user.username)])
    return out.getvalue()


def escaped(username):
    """`username` as the export writes it: with a ' in front when it starts
    like a formula, so a spreadsheet shows it as text."""
    if FORMULA_START.match(username):
        return "'" + username
    return username


def too_large():
    return ListError(400, _l('That file is too large.'))


def bad_character():
    return ListError(400, _l(
        'The file holds a control character or a character that is not '
        'text. Only line breaks are allowed.'))


def broken_handle():
    return ListError(400, _l('A handle cannot contain a line break.'))


def handle_of(cell):
    """The handle a cell of the CSV names, None when the cell is blank. A
    cell the export escaped is the username as it was written; any other
    loses its leading @. A cell with a line break or another control
    character is a 400."""
    if '\r' in cell or '\n' in cell:
        raise broken_handle()
    if not is_plain(cell):
        raise bad_character()
    cell = cell.strip()
    if cell.startswith("'") and FORMULA_START.match(cell, 1):
        return cell[1:]
    return cell.removeprefix('@').strip() or None


def parse_handles(text):
    """[(line number, handle)] of every record of `text` that has a handle.
    A control character anywhere in it, a line break aside, is a 400."""
    if isinstance(text, bytes):
        if len(text) > CSV_MAX_CHARS:
            raise too_large()
        try:
            text = text.decode('utf-8')
        except UnicodeDecodeError:
            raise ListError(400, _l('The file must be UTF-8 text.'))
    if not isinstance(text, str):
        raise ListError(400, _l('Send the handles as CSV text.'))
    if len(text) > CSV_MAX_CHARS:
        raise too_large()
    text = text.lstrip(BOM)
    if not is_plain(text, allow=LINE_BREAKS):
        raise bad_character()
    handles = []
    reader = csv.reader(io.StringIO(text, newline=''))
    last_line = 0
    try:
        for cells in reader:
            number = last_line + 1
            last_line = reader.line_num
            handle = handle_of(cells[0]) if cells else None
            if handle is not None:
                handles.append((number, handle))
    except csv.Error:
        raise ListError(400, _l('The file is not valid CSV.'))
    if len(handles) > IMPORT_LIMIT:
        raise ListError(400, _l('You can import at most %(max)d handles at '
                                'a time.', max=IMPORT_LIMIT))
    return handles


def accounts_named(names):
    """{username: User} for each of `names` that is an account."""
    if not names:
        return {}
    return {user.username: user for user in db.session.scalars(
        sa.select(User).where(User.username.in_(names)))}


def import_csv(user_list, owner, text):
    """Add the accounts a CSV names to `owner`'s list. The valid handles are
    added, in one commit; an unknown handle, one that blocked the owner, one
    that left the list by itself and one that does not fit in the list are
    listed with their line number and the rest is still added. A line that
    names an account that is on the list already, or that an earlier line
    added, counts as `already`; a handle that is refused is listed again each
    time it is named.

    More than IMPORT_LIMIT handles, or a file that is not text, is a 400 and
    nothing is added. A public list tells each added account once, as adding
    them one by one does."""
    if user_list.owner_id != owner.id:
        raise not_found()
    handles = parse_handles(text)
    user_list = lock_list(user_list)
    accounts = accounts_named({handle for _line, handle in handles})
    ids = [account.id for account in accounts.values()]
    rows = {row.user_id: row for row in db.session.scalars(
        sa.select(ListMember).where(ListMember.list_id == user_list.id,
                                    ListMember.user_id.in_(ids)))}
    blocked = blocked_with(user_list.owner_id, ids)
    room = MEMBER_LIMIT - db.session.scalar(
        sa.select(sa.func.count()).select_from(ListMember).where(
            ListMember.list_id == user_list.id,
            ListMember.removed_at.is_(None)))
    result = Placement()
    now = utcnow()
    for number, handle in handles:
        account = accounts.get(handle)
        if account is None:
            result.rejected.append(
                {'line': number, 'handle': handle, 'reason': 'unknown'})
            continue
        row = rows.get(account.id)
        if row is not None and row.removed_at is None:
            result.already += 1
            continue
        reason = refusal_of(user_list, account, row, blocked)
        if reason is None and room < 1:
            reason = 'full'
        if reason is not None:
            result.rejected.append(
                {'line': number, 'handle': handle, 'reason': reason})
            continue
        rows[account.id] = place(user_list, account, row, now)
        result.added += 1
        room -= 1
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise ListError(409, _l('The list changed while it was being '
                                'imported. Try again.'))
    return result
