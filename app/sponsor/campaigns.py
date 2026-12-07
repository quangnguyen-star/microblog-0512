"""Campaigns and their states.

A brand writes a campaign as a draft, edits it or deletes it while it is a
draft and moves it along the table in app/sponsor/rules.py: draft -> running,
running <-> paused, draft, running or paused -> cancelled, running or paused
-> completed. Any other move is a 409 that names the current state. Launching
reserves the budget (once), and ending a campaign, by the brand or by the
pacing job, returns the leftover (once) and withdraws the offers still open.
A draft holds no money, so cancelling or deleting one returns nothing.

Like the rest of the package, nothing here commits. Every move locks the
campaign row first and the ledger accounts after, so two moves of one campaign
are taken one after the other.
"""
from datetime import date
import json
import re
import sqlalchemy as sa
from flask_babel import lazy_gettext as _l
from app import db
from app.models import (
    AuditLog, Campaign, Notice, OPEN_OFFER_STATUSES, Offer, SponsorReview,
    User)
from app.moderation import utcnow
from app.sponsor import SponsorError, budget
from app.sponsor.brands import require_approved
from app.sponsor.rules import (
    BRIEF_MAX, BUDGET_MAX_CENTS, BUDGET_MIN_CENTS, CAMPAIGN_DAYS_MAX,
    CAMPAIGN_NAME_MAX, CAMPAIGN_STATES, CAMPAIGN_TOPICS_MAX,
    DEFAULT_CAMPAIGN_NAME, LIST_ITEMS_MAX, MOVE_PAST, MOVES,
    REQUIRED_WORD_MAX, REQUIRED_WORDS_MAX)
from app.sponsor.text import clean_text
from app.sponsor.topics import clean_topics

REQUIRED_FIELDS = ('brief', 'topics', 'budget_cents', 'daily_cap_cents',
                   'starts_on', 'ends_on')
DATE_PATTERN = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
BRAND_URL = '/brand'


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def clean_day(value, field):
    if not isinstance(value, str) or not DATE_PATTERN.fullmatch(value):
        raise SponsorError(400, _l('The %(field)s is a date, YYYY-MM-DD.',
                                   field=field))
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise SponsorError(400, _l('The %(field)s is a date, YYYY-MM-DD.',
                                   field=field)) from None


def clean_words(value):
    """The required words: a list of at most 10 words of at most 40
    characters, a word once whatever its case. A list of more than
    LIST_ITEMS_MAX words is refused before its repeats are dropped."""
    if not isinstance(value, list):
        raise SponsorError(400, _l('Required words must be a list.'))
    if len(value) > LIST_ITEMS_MAX:
        raise SponsorError(400, _l('Give at most %(limit)d required words.',
                                   limit=LIST_ITEMS_MAX))
    words = {}
    for word in value:
        word = clean_text(word, 'required word', REQUIRED_WORD_MAX)
        words.setdefault(word.casefold(), word)
    unique = list(words.values())
    if len(unique) > REQUIRED_WORDS_MAX:
        raise SponsorError(400, _l('Give at most %(limit)d required words.',
                                   limit=REQUIRED_WORDS_MAX))
    return unique


def clean_fields(data, current=None):
    """The checked column values of a campaign written from `data`.

    `current` is the draft being edited: a field `data` leaves out keeps its
    value, and the rules are checked on the result, so an edit cannot leave
    the daily cap above a budget it lowered. A new campaign must carry every
    field in REQUIRED_FIELDS. A name that is given as null, and an end date
    in the past (checked when a campaign is created or an edit names the end
    date), are 400s like every other limit."""
    if current is None:
        missing = [name for name in REQUIRED_FIELDS if name not in data]
        if missing:
            raise SponsorError(400, _l('Missing: %(fields)s.',
                                       fields=', '.join(missing)))
        held = {}
    else:
        held = {
            'name': current.name, 'brief': current.brief,
            'topics': json.loads(current.topics_json),
            'required_words': json.loads(current.required_words_json),
            'budget_cents': current.budget_cents,
            'daily_cap_cents': current.daily_cap_cents,
            'starts_on': current.starts_on.isoformat(),
            'ends_on': current.ends_on.isoformat()}
    values = {**held, **{name: data[name] for name in (
        'name', 'brief', 'topics', 'required_words', 'budget_cents',
        'daily_cap_cents', 'starts_on', 'ends_on') if name in data}}
    budget_cents = values['budget_cents']
    daily_cap = values['daily_cap_cents']
    if not is_int(budget_cents) or not (
            BUDGET_MIN_CENTS <= budget_cents <= BUDGET_MAX_CENTS):
        raise SponsorError(400, _l(
            'The total budget is a whole number of cents between %(low)d '
            'and %(high)d.', low=BUDGET_MIN_CENTS, high=BUDGET_MAX_CENTS))
    if not is_int(daily_cap) or not 0 < daily_cap <= budget_cents:
        raise SponsorError(400, _l(
            'The daily cap is a whole number of cents above 0 and no more '
            'than the total budget.'))
    starts_on = clean_day(values['starts_on'], 'start date')
    ends_on = clean_day(values['ends_on'], 'end date')
    if ends_on < starts_on:
        raise SponsorError(400, _l('The end date is before the start date.'))
    if (ends_on - starts_on).days > CAMPAIGN_DAYS_MAX:
        raise SponsorError(400, _l(
            'The start and end dates are at most %(limit)d days apart.',
            limit=CAMPAIGN_DAYS_MAX))
    if current is None or 'ends_on' in data:
        check_not_past(ends_on, utcnow())
    return {
        'name': clean_text(values.get('name', DEFAULT_CAMPAIGN_NAME), 'name',
                           CAMPAIGN_NAME_MAX),
        'brief': clean_text(values['brief'], 'brief', BRIEF_MAX,
                            line_breaks=True),
        'topics_json': json.dumps(
            clean_topics(values['topics'], CAMPAIGN_TOPICS_MAX)),
        'required_words_json': json.dumps(
            clean_words(values.get('required_words', []))),
        'budget_cents': budget_cents, 'daily_cap_cents': daily_cap,
        'starts_on': starts_on, 'ends_on': ends_on}


def check_not_past(ends_on, now):
    """A campaign that ends before `now` could never run: a 400."""
    if ends_on < now.date():
        raise SponsorError(400, _l('The end date is in the past.'))


def not_found():
    return SponsorError(404, _l('Campaign not found.'))


def locked(campaign_id):
    """The campaign, locked until the transaction ends and read fresh, or
    None."""
    return db.session.scalar(
        sa.select(Campaign).where(Campaign.id == campaign_id)
        .with_for_update().execution_options(populate_existing=True))


def get_for_brand(brand, campaign_id):
    """The campaign of `brand`. Another brand's campaign is a 404, so the
    answer does not say it exists."""
    campaign = db.session.get(Campaign, campaign_id)
    if campaign is None or campaign.brand_id != brand.id:
        raise not_found()
    return campaign


def campaigns_query(brand, status=None):
    query = sa.select(Campaign).where(Campaign.brand_id == brand.id)
    if status is not None:
        if status not in CAMPAIGN_STATES:
            raise SponsorError(400, _l('Unknown campaign state.'))
        query = query.where(Campaign.status == status)
    return query.order_by(Campaign.id.desc())


def create(brand, data):
    """Save a new draft campaign for `brand`. Only an approved brand may; a
    brand an admin has not approved is a 403."""
    require_approved(brand)
    campaign = Campaign(brand_id=brand.id, **clean_fields(data))
    db.session.add(campaign)
    db.session.flush()
    return campaign


def update(brand, campaign_id, data):
    """Change the fields `data` names of a draft campaign of `brand`. A
    campaign that was launched can no longer be edited (409)."""
    require_approved(brand)
    campaign = locked(campaign_id)
    if campaign is None or campaign.brand_id != brand.id:
        raise not_found()
    if campaign.status != 'draft':
        raise SponsorError(409, _l(
            'Only a draft can be edited, and this campaign is %(status)s.',
            status=campaign.status))
    for column, value in clean_fields(data, campaign).items():
        setattr(campaign, column, value)
    db.session.flush()
    return campaign


def check_move(campaign, action):
    if campaign.status not in MOVES[action][0]:
        raise SponsorError(409, _l(
            'This campaign is %(status)s and cannot be %(action)s.',
            status=campaign.status, action=MOVE_PAST[action]))


def move(brand_id, campaign_id, action, now=None):
    """Move campaign `campaign_id` of brand `brand_id` by `action` (launch,
    pause, resume, cancel or complete) and return it. A move the state table
    does not allow is a 409 naming the state the campaign is in, and nothing
    changes. Launch reserves the budget, and cancel and complete end the
    campaign (see `end`)."""
    now = now or utcnow()
    campaign = locked(campaign_id)
    if campaign is None or campaign.brand_id != brand_id:
        raise not_found()
    check_move(campaign, action)
    if action == 'launch':
        start(campaign, now)
    elif action == 'pause':
        campaign.status = 'paused'
        campaign.paused_at = now
    elif action == 'resume':
        campaign.status = 'running'
        campaign.paused_at = None
    else:
        end(campaign, MOVES[action][1], now)
    db.session.flush()
    return campaign


def start(campaign, now):
    """Reserve the budget and start the campaign. A campaign whose end date
    has passed is a 400, and the balance is checked before the status
    changes, so a short brand stays at draft."""
    check_not_past(campaign.ends_on, now)
    budget.reserve(campaign)
    campaign.status = 'running'
    campaign.launched_at = now
    brand = db.session.get(User, campaign.brand_id)
    AuditLog.record(brand, 'brand_campaign_launched', target=campaign,
                    budget_cents=campaign.budget_cents)


def void_reviews(offer_ids, now):
    """Close the admin reviews of the offers `offer_ids` that still wait
    (status `void`): a post whose offer was withdrawn or expired has nobody
    left to decide it, and an open review would sit in the admin queue for
    ever. Called in the transaction that ends the offers."""
    if offer_ids:
        db.session.execute(
            sa.update(SponsorReview)
            .where(SponsorReview.offer_id.in_(offer_ids),
                   SponsorReview.status == 'pending')
            .values(status='void', decided_at=now))


def end(campaign, status, now):
    """Finish a campaign as `status` (cancelled or completed): the offers
    still open are withdrawn, and the reviews of those that waited for an
    admin are closed, so nothing stays committed against them or in the
    admin queue, what the campaign does not owe creators goes back to the
    brand (see `budget.return_unspent`) and the brand is told. A draft was
    never funded: cancelling it returns nothing. The return is once: the
    state check keeps a second end out."""
    funded = campaign.status != 'draft'
    campaign.status = status
    campaign.paused_at = None
    if status == 'cancelled':
        campaign.cancelled_at = now
    else:
        campaign.completed_at = now
    returned = 0
    if funded:
        withdrawn = db.session.scalars(
            sa.select(Offer).where(Offer.campaign_id == campaign.id,
                                   sa.text(OPEN_OFFER_STATUSES))).all()
        for offer in withdrawn:
            offer.status = 'cancelled'
        void_reviews([offer.id for offer in withdrawn], now)
        returned = budget.return_unspent(campaign)
    brand = db.session.get(User, campaign.brand_id)
    AuditLog.record(brand if status == 'cancelled' else None,
                    'brand_campaign_ended', target=campaign, outcome=status,
                    returned_cents=returned)
    Notice.send(brand, 'brand_campaign_ended', url=BRAND_URL,
                campaign_id=campaign.id,
                text='Your campaign %s was %s.' % (campaign.name, status))


def delete(brand, campaign_id):
    """Delete a draft campaign of `brand`. A draft holds no money, so nothing
    returns. A campaign that was launched is kept (409), whatever state it
    is in now, because the ledger and the offers refer to it."""
    campaign = locked(campaign_id)
    if campaign is None or campaign.brand_id != brand.id:
        raise not_found()
    if campaign.status != 'draft':
        raise SponsorError(409, _l(
            'Only a draft can be deleted, and this campaign is %(status)s.',
            status=campaign.status))
    AuditLog.record(brand, 'brand_campaign_ended', target=campaign,
                    outcome='deleted', returned_cents=0)
    db.session.delete(campaign)
    db.session.flush()


def launch_campaign(brand, campaign_id, now=None):
    require_approved(brand)
    return move(brand.id, campaign_id, 'launch', now)


def pause(brand, campaign_id, now=None):
    return move(brand.id, campaign_id, 'pause', now)


def resume(brand, campaign_id, now=None):
    return move(brand.id, campaign_id, 'resume', now)


def cancel(brand, campaign_id, now=None):
    return move(brand.id, campaign_id, 'cancel', now)


def complete(campaign, now=None):
    """Complete a running or paused campaign: the pacing job calls this once
    the end date has passed or the budget is used up. The campaign's brand
    does not ask for it, so there is no brand to check."""
    return move(campaign.brand_id, campaign.id, 'complete', now)
