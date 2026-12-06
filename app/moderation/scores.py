"""Read side of the AI scoring assistant: what a moderator is shown.

The assistant only suggests. Nothing here, or in the scoring that fills these
rows, hides, removes or warns.
"""
from datetime import timezone
from flask import current_app
import sqlalchemy as sa
from app import db
from app.models import ModerationScore
from app.moderation.rules import CRITERIA

ACTION_FOR_SCORE = {0: 'dismiss', 1: 'dismiss', 2: 'warn', 3: 'remove'}


def scoring_enabled():
    """True only while GEMINI_API_KEY holds something; blank is unset."""
    return bool(str(current_app.config.get('GEMINI_API_KEY') or '').strip())


def criterion_action(score):
    """remove, warn or dismiss for a score, or None when it is not an integer
    from 0 to 3. A boolean is not a score, as in is_scored."""
    if not isinstance(score, int) or isinstance(score, bool):
        return None
    return ACTION_FOR_SCORE.get(score)


def is_scored(entry):
    """A criterion counts only with an integer score that was not dropped."""
    if not isinstance(entry, dict):
        return False
    score = entry.get('score')
    return (isinstance(score, int) and not isinstance(score, bool)
            and entry.get('dropped') is None)


def overall_suggestion(criteria):
    """remove, warn, dismiss or None for a criteria dict.

    A criterion at 3 means remove and one at 2 means warn, even when others
    were dropped. Dismiss needs all four scored: a dropped criterion might
    have been the one that matters.
    """
    scores = [criteria[name]['score'] for name in CRITERIA
              if is_scored(criteria.get(name))]
    if 3 in scores:
        return 'remove'
    if 2 in scores:
        return 'warn'
    if len(scores) == len(CRITERIA) and max(scores) <= 1:
        return 'dismiss'
    return None


def score_for_post(post_id):
    """The post's row for the highest rubric version, or None."""
    return db.session.scalar(
        sa.select(ModerationScore)
        .where(ModerationScore.post_id == post_id)
        .order_by(ModerationScore.rubric_version_id.desc()).limit(1))


def scores_for_posts(post_ids):
    """{post_id: row} for the highest rubric version of each post, in one
    query. A post with no row is left out."""
    post_ids = list(set(post_ids))
    if not post_ids:
        return {}
    newest = (
        sa.select(ModerationScore.post_id,
                  sa.func.max(ModerationScore.rubric_version_id)
                  .label('rubric_version_id'))
        .where(ModerationScore.post_id.in_(post_ids))
        .group_by(ModerationScore.post_id).subquery())
    rows = db.session.scalars(
        sa.select(ModerationScore).join(
            newest, sa.and_(
                ModerationScore.post_id == newest.c.post_id,
                ModerationScore.rubric_version_id
                == newest.c.rubric_version_id)))
    return {row.post_id: row for row in rows}


def not_scored_criterion(reason=None):
    return {'status': 'not_scored', 'score': None, 'rationale': None,
            'evidence': [], 'reason': reason}


def criterion_view(entry):
    """One criterion of a scored row. A dropped one is never a score."""
    if isinstance(entry, dict) and entry.get('dropped') is not None:
        return not_scored_criterion(entry['dropped'])
    if not is_scored(entry):
        return not_scored_criterion()
    return {
        'status': 'scored',
        'score': entry['score'],
        'rationale': entry.get('rationale'),
        'evidence': [{'start': span['start'], 'end': span['end']}
                     for span in entry.get('evidence') or []],
        'reason': None,
    }


def score_view(row):
    """The dict the queue, the page and the API show for a post's score.

    With no Gemini key every row, and no row, reads as not_scored: whatever an
    earlier run stored is not shown while scoring is off. A queued or scoring
    row, or no row, reads as queued. Only a scored row carries the version,
    time, suggestion and criteria.
    """
    view = {
        'status': 'not_scored',
        'rubric_version': None,
        'prompt_version': None,
        'scored_at': None,
        'suggestion': None,
        'max_score': None,
        'criteria': {name: not_scored_criterion() for name in CRITERIA},
    }
    if not scoring_enabled():
        return view
    if row is None or row.status in ('queued', 'scoring'):
        view['status'] = 'queued'
    elif row.status == 'scored':
        stored = row.criteria
        view.update(
            status='scored',
            rubric_version=row.rubric_version_id,
            prompt_version=row.prompt_version,
            scored_at=row.scored_at.replace(
                tzinfo=timezone.utc).isoformat() if row.scored_at else None,
            suggestion=row.suggestion,
            max_score=row.max_score,
            criteria={name: criterion_view(stored.get(name))
                      for name in CRITERIA})
    return view
