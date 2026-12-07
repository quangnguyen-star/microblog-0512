"""Sharing a report: by link, and as a post.

A share is a row with an unguessable token (`secrets.token_urlsafe`, 256
bits) and the link `PUBLIC_BASE_URL + PUBLIC_PATH % token`, which a visitor
opens with no account. What the link shows is `get_public_report`: the role,
the level, the scores and the text of the strengths, and never an answer, a
question, a turn number or the owner. Only an `ok` report with a score can be
shared. A room has at most one live link; revoking it makes it a 404 for good
(`revoke_share`), and sharing again issues a new token, so an old link never
comes back.

The same functions take the room as an id or as the PracticeRoom itself, and
either way look the room up as its owner's: someone else's room is a 404, an
administrator's included. Every function that writes commits.
"""
import re
import secrets
from flask import current_app
from flask_babel import lazy_gettext as _l
from langdetect import LangDetectException, detect
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import Post, PracticeReport, PracticeRoom, PracticeShare
from app.moderation import utcnow
from app.practice import SKILL_LABELS, PracticeError, rooms
from app.practice.report import (
    NOT_ENOUGH_EVIDENCE, OK, overall_value, stored_list)

# The path of the public page, which the web card serves.
PUBLIC_PATH = '/practice/shared/%s'
TOKEN_BYTES = 32
TOKEN_SHAPE = re.compile(r'[A-Za-z0-9_-]{1,64}')
POST_LIMIT = 140
POST_HEAD = 'My practice interview report:'


def share_url(token):
    """The public address of the page `token` opens."""
    base = current_app.config['PUBLIC_BASE_URL'].rstrip('/')
    return base + PUBLIC_PATH % token


def share_view(share):
    return {'room_id': share.room_id, 'token': share.token,
            'url': share_url(share.token),
            'created_at': share.created_at.isoformat() + 'Z'}


def find_owned_room(user, room):
    """The room of `user` that `room` (a PracticeRoom or its id) names."""
    return rooms.find_room(user, getattr(room, 'id', room))


def scored_overall(room_id):
    """The overall score of the report of room `room_id`, which has to be
    ok and have one. Raises PracticeError 409."""
    row = db.session.execute(
        sa.select(PracticeReport.status, PracticeReport.overall)
        .where(PracticeReport.room_id == room_id)).one_or_none()
    if row is None or row.status != OK or row.overall is None:
        raise PracticeError(409, _l('Only a scored report can be shared.'))
    return overall_value(row.overall)


def live_share(room_id):
    """The share of room `room_id` that has not been revoked, or None."""
    return db.session.scalar(
        sa.select(PracticeShare)
        .where(PracticeShare.room_id == room_id,
               PracticeShare.revoked_at.is_(None))
        .order_by(PracticeShare.id.desc()).limit(1))


def get_share(user, room):
    """The live share of a room of `user` as {room_id, token, url,
    created_at}, or None when it is not shared."""
    room_id = find_owned_room(user, room).id
    share = live_share(room_id)
    return None if share is None else share_view(share)


def take_share(room_id):
    """The live share of room `room_id`, or a new one when there is none,
    staged and flushed but not committed. The room's row is locked first, so
    that two callers take turns: the second one finds what the first made.
    The lock lasts until the caller commits or rolls back."""
    db.session.execute(
        sa.select(PracticeRoom.id).where(PracticeRoom.id == room_id)
        .with_for_update())
    share = live_share(room_id)
    if share is None:
        share = PracticeShare(
            room_id=room_id, token=secrets.token_urlsafe(TOKEN_BYTES))
        db.session.add(share)
        db.session.flush()
    return share


def create_share(user, room):
    """Share the report of a room of `user` by link and return the share
    (see `get_share`). A room that is already shared keeps its link: this
    returns it, so a double click makes one token. The room's row is locked
    for the check and the insert, which serialises two requests on
    Postgres; the token's own uniqueness is the second line.

    Raises PracticeError 404, or 409 for a report that is not scored."""
    room_id = find_owned_room(user, room).id
    scored_overall(room_id)
    try:
        share = take_share(room_id)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise PracticeError(409, _l(
            'The report could not be shared. Try again.')) from None
    return share_view(share)


def revoke_share(user, room):
    """Revoke the link of a room of `user`: it answers 404 from now on.
    Raises PracticeError 404, also for a room that is not shared."""
    room_id = find_owned_room(user, room).id
    revoked = db.session.execute(
        sa.update(PracticeShare)
        .where(PracticeShare.room_id == room_id,
               PracticeShare.revoked_at.is_(None))
        .values(revoked_at=utcnow())
        .execution_options(synchronize_session=False)).rowcount
    if revoked == 0:
        db.session.rollback()
        raise PracticeError(404, _l('This report is not shared.'))
    db.session.commit()


def post_body(role, overall, url):
    """"My practice interview report: <role> <overall>/5 <url>", at most 140
    characters. It is the role that is cut (with an ellipsis, or left out
    when even that does not fit), never the link: half a link is no link, so
    when the head, the score and the link alone are over 140 (a very long
    PUBLIC_BASE_URL) the post is refused, a PracticeError 409."""
    score = '%.1f/5' % overall
    fixed = len(POST_HEAD) + len(score) + len(url) + 2
    if fixed > POST_LIMIT:
        raise PracticeError(409, _l(
            'The link to this report is too long for a post. Share the link '
            'itself instead.'))
    room = POST_LIMIT - fixed - 1
    if len(role) > room:
        role = role[:room - 1].rstrip() + '…' if room >= 2 else ''
    return ' '.join(part for part in (POST_HEAD, role, score, url) if part)


def language_of(body):
    """The language code of `body`, '' when it cannot be told."""
    try:
        return detect(body)
    except LangDetectException:
        return ''


def share_as_post(user, room):
    """Share the report by link and post it as `user`: a post with the body
    of `post_body`. Returns the post. The same share gives the same post
    (the body carries the token), so a double click posts once; sharing
    again after a revoke has a new token and so makes a new post.

    The share, the look for a post with the same body and the insert of one
    are a single transaction under the room's lock (see `take_share`): two
    calls at the same moment take turns, and the second finds the post of the
    first. A refusal leaves nothing behind, not even the share.

    Raises PracticeError 404, 409 for a report that is not scored or a link
    too long to post, 403 for a user who may not post at the moment."""
    found = find_owned_room(user, room)
    room_id, role = found.id, found.role
    overall = scored_overall(room_id)
    if user.is_posting_blocked():
        raise PracticeError(403, _l(
            'You cannot post until %(until)s UTC.',
            until=user.posting_blocked_until.strftime('%Y-%m-%d %H:%M')))
    user_id = user.id
    try:
        body = post_body(
            role, overall, share_url(take_share(room_id).token))
        post = db.session.scalar(sa.select(Post).where(
            Post.user_id == user_id, Post.body == body).limit(1))
        if post is None:
            post = Post(body=body, user_id=user_id, language=language_of(body))
            db.session.add(post)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise PracticeError(409, _l(
            'The report could not be shared. Try again.')) from None
    except BaseException:
        db.session.rollback()
        raise
    return post


def get_public_report(token):
    """What the link `token` shows, or None (a 404) for a token that is not
    one, is unknown or was revoked: {role, level, overall, skills: [{skill,
    label, score, note}], strengths: [text]}. Nothing the user wrote and no
    turn is in it."""
    if not isinstance(token, str) or not TOKEN_SHAPE.fullmatch(token):
        return None
    row = db.session.execute(
        sa.select(PracticeRoom.role, PracticeRoom.level,
                  PracticeReport.overall, PracticeReport.skills_json,
                  PracticeReport.strengths_json)
        .select_from(PracticeShare)
        .join(PracticeRoom, PracticeRoom.id == PracticeShare.room_id)
        .join(PracticeReport, PracticeReport.room_id == PracticeShare.room_id)
        .where(PracticeShare.token == token,
               PracticeShare.revoked_at.is_(None),
               PracticeReport.status == OK)).one_or_none()
    if row is None:
        return None
    skills = []
    for entry in stored_list(row.skills_json):
        skill = entry.get('skill')
        score = entry.get('score')
        skills.append({
            'skill': skill, 'label': SKILL_LABELS.get(skill, skill),
            'score': score,
            'note': None if score is not None else NOT_ENOUGH_EVIDENCE})
    return {
        'role': row.role, 'level': row.level,
        'overall': overall_value(row.overall), 'skills': skills,
        'strengths': [point['text']
                      for point in stored_list(row.strengths_json)]}
