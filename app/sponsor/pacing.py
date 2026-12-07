"""Pacing: how much a campaign may spend on promoted views, and when.

A promoted view costs VIEW_CENTS and is served only from 08:00 to 22:00 UTC.
Every campaign day has one `pacing_slot` row for each of those 14 hours, with
an allowance of floor(daily cap / 14 * 1.2) and at least 1 cent (a cap under 12
cents would otherwise never serve), and one sentinel row with hour
DAY_SLOT_HOUR whose allowance is the daily cap itself: the hour allowances add
up to 1.2 times the daily cap, so the day cap needs a guard of its own. Serving
takes the price from both rows with ONE conditional UPDATE (`spent + price <=
allowance`), so two views at the same moment, or the job running twice, can
never take more than a row allows. The view must also leave the campaign's
account holding at least what its approved and posted offers are owed, so a
campaign's views and its settlements together never pass the budget.

`serve` is the only code that spends. The job `sponsor_pacing_job` only
creates slots, completes campaigns and returns what they did not spend, so
running it again, or twice at once, cannot overspend: a slot that exists is
never reset. Each run has a wall-clock budget: it stops starting campaigns
when the budget is spent and goes through them least recently paced first, so
the next run begins with the ones this run left.

Like the rest of the package `serve` does not commit; the job commits itself,
once per campaign.
"""
import time
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from flask import current_app
from app import db
from app.feed.tags import insert_ignoring_duplicates
from app.models import Campaign, JobRun, Offer, PacingSlot, PromotedView
from app.moderation import utcnow
from app.payments import PaymentError, ledger
from app.sponsor import SponsorError, budget, campaigns

# A promoted view costs 0.01 USD.
VIEW_CENTS = 1

# Views are served from 08:00 up to, not including, 22:00 UTC: 14 hours.
FIRST_HOUR = 8
END_HOUR = 22
SERVE_HOURS = tuple(range(FIRST_HOUR, END_HOUR))

# The hour of the sentinel slot that holds the daily cap.
DAY_SLOT_HOUR = 24

# The job starts no campaign once it has run this many seconds.
BUDGET_SECONDS = 300

# The job_run row of a campaign is named with this and the campaign's id: its
# last_finished_at is when the job last looked at the campaign.
STATE_PREFIX = 'sponsor_pacing:'

# The campaigns the job looks at; a campaign in any other status is not its
# business any more, and its job_run row is dropped.
JOB_STATUSES = ('running', 'paused')

# What `serve` answers: the view was charged, it was charged earlier today
# (the post is shown again at no cost) or it is not served (None).
CHARGED = 'charged'
REPEAT = 'repeat'


class Refused(Exception):
    """A slot or the budget has no room for the view; undoes the savepoint."""


def hour_allowance(daily_cap_cents):
    """floor(daily cap / 14 * 1.2) in whole cents, worked in integers, and at
    least 1: a cap of 1 to 11 cents would round to 0 and never serve. The
    day's sentinel slot holds the cap, so a rounded-up hour cannot lift it."""
    return max(1, daily_cap_cents * 12 // 140)


def is_serving_hour(now):
    """True from 08:00 up to, not including, 22:00 UTC."""
    return FIRST_HOUR <= now.hour < END_HOUR


def runs_on(campaign, day):
    """True when `day` is from the campaign's start date to its end date."""
    return campaign.starts_on <= day <= campaign.ends_on


def wanted_slots(campaign):
    """The allowance of every slot of one campaign day, by hour."""
    wanted = {hour: hour_allowance(campaign.daily_cap_cents)
              for hour in SERVE_HOURS}
    wanted[DAY_SLOT_HOUR] = campaign.daily_cap_cents
    return wanted


def ensure_slots(campaign, day):
    """Create the slots of `campaign` for `day` that do not exist yet and
    return how many that was. A slot that exists is left alone, so its spend
    survives."""
    held = set(db.session.scalars(
        sa.select(PacingSlot.hour).where(PacingSlot.campaign_id == campaign.id,
                                         PacingSlot.day == day)))
    missing = [{'campaign_id': campaign.id, 'day': day, 'hour': hour,
                'allowance_cents': allowance, 'spent_cents': 0}
               for hour, allowance in wanted_slots(campaign).items()
               if hour not in held]
    if not missing:
        return 0
    insert = (postgresql.insert
              if db.session.get_bind().dialect.name == 'postgresql'
              else sqlite.insert)
    db.session.execute(
        insert(PacingSlot).values(missing).on_conflict_do_nothing(
            index_elements=['campaign_id', 'day', 'hour']))
    return len(missing)


def remaining_cents(campaign):
    """What the campaign can still spend on views or owe creators: its
    account less `budget.committed_cents`, what its offers are owed, never
    below 0. This is the one place the committed sum is read, so the offers
    card widening it to the open offers needs no change here."""
    account = ledger.campaign_account(campaign.id)
    return max(ledger.balance(account) - budget.committed_cents(campaign), 0)


def take_slots(campaign_id, day, hour):
    """Take VIEW_CENTS from the slot of `hour` and from the day's sentinel
    slot with one conditional UPDATE. Each row takes it only when it still
    has room, so the caller must see that both did (the statement counts the
    rows it changed) and undo the one that did if only one had."""
    result = db.session.execute(
        sa.update(PacingSlot)
        .where(PacingSlot.campaign_id == campaign_id, PacingSlot.day == day,
               PacingSlot.hour.in_((hour, DAY_SLOT_HOUR)),
               PacingSlot.spent_cents + VIEW_CENTS
               <= PacingSlot.allowance_cents)
        .values(spent_cents=PacingSlot.spent_cents + VIEW_CENTS)
        .execution_options(synchronize_session=False))
    return result.rowcount


def servable(campaign_id, post, day):
    """True when the campaign is running and in its dates on `day` and `post`
    is the posted offer of that campaign. One plain read that takes no lock,
    so it can answer before `serve` locks anything."""
    return db.session.scalar(
        sa.select(Campaign.id)
        .join(Offer, Offer.campaign_id == Campaign.id)
        .where(Campaign.id == campaign_id, Campaign.status == 'running',
               Campaign.starts_on <= day, Campaign.ends_on >= day,
               Offer.id == post.sponsor_offer_id, Offer.status == 'posted')
    ) is not None


def serve(campaign_id, post, viewer, now=None):
    """Charge the campaign for showing the sponsored `post` to `viewer` and
    return CHARGED, REPEAT (`viewer` was charged for this post today already,
    nothing more is taken) or None when the view is not served: outside the
    serving hours, a campaign that is not running or not in its dates, a slot
    or the day cap with no room, or a campaign whose account would drop below
    what its offers are owed. A view that is not served changes nothing.

    A repeat view is answered before any lock is taken: it moves no money, so
    it must not queue behind the viewers who are being charged. Only the
    charging path locks, the campaign row first and the ledger accounts after,
    the order every campaign move and offer step takes; the campaign is read
    again under its lock. The caller commits, which releases the locks; call
    it soon after.
    """
    now = now or utcnow()
    day = now.date()
    if not is_serving_hour(now) or not servable(campaign_id, post, day):
        return None
    if charged_today(post.id, viewer.id, day):
        return REPEAT
    campaign = campaigns.locked(campaign_id)
    if campaign is None or not servable(campaign_id, post, day):
        return None
    account = ledger.campaign_account(campaign.id)
    ledger.lock_accounts({account, ledger.PLATFORM})
    if remaining_cents(campaign) < VIEW_CENTS:
        return None
    try:
        with db.session.begin_nested():
            if take_slots(campaign.id, day, now.hour) != 2:
                raise Refused()
            view = PromotedView(post_id=post.id, user_id=viewer.id,
                                campaign_id=campaign.id, day=day,
                                cost_cents=VIEW_CENTS)
            db.session.add(view)
            db.session.flush()
            ledger.post_promoted_view(
                'promoted_view:%d:%d:%s' % (post.id, viewer.id,
                                            day.isoformat()),
                campaign.id, VIEW_CENTS, related_id=view.id)
            campaign.spent_cents += VIEW_CENTS
            db.session.flush()
    except (Refused, PaymentError):
        return None
    except IntegrityError:
        return REPEAT if charged_today(post.id, viewer.id, day) else None
    return CHARGED


def charged_today(post_id, user_id, day):
    return db.session.scalar(
        sa.select(PromotedView.id).where(
            PromotedView.post_id == post_id, PromotedView.user_id == user_id,
            PromotedView.day == day)) is not None


def is_over(campaign, now):
    """True when a running or paused campaign has nothing left to do: its end
    date has passed, or its account is empty (what is spent on views and paid
    to creators is gone, and nothing is owed)."""
    if campaign.ends_on < now.date():
        return True
    return ledger.balance(ledger.campaign_account(campaign.id)) <= 0


def pace(campaign_id, now):
    """One campaign of the job: complete it when it is over, else create the
    slots of today for a running one. Commits, and returns the counts it
    adds."""
    added = {'slots_created': 0, 'completed': 0, 'returned_cents': 0}
    campaign = campaigns.locked(campaign_id)
    if campaign is None or campaign.status not in ('running', 'paused'):
        db.session.rollback()
        return added
    if is_over(campaign, now):
        before = campaign.returned_cents
        campaigns.complete(campaign, now)
        added['completed'] = 1
        added['returned_cents'] = campaign.returned_cents - before
    elif campaign.status == 'running' and runs_on(campaign, now.date()):
        added['slots_created'] = ensure_slots(campaign, now.date())
    db.session.commit()
    return added


def state_name():
    """The SQL expression of the name of the campaign's `job_run` row."""
    return sa.literal(STATE_PREFIX).concat(sa.cast(Campaign.id, sa.String(20)))


def active_ids():
    """The ids of the running or paused campaigns, the one the job looked at
    longest ago first and the ones it never looked at before all of them, then
    by id. The order is what lets a run that ran out of budget leave the rest
    to the next one instead of starting from the lowest id again."""
    return list(db.session.scalars(
        sa.select(Campaign.id)
        .outerjoin(JobRun, JobRun.name == state_name())
        .where(Campaign.status.in_(JOB_STATUSES))
        .order_by(sa.case((JobRun.last_finished_at.is_(None), 0), else_=1),
                  JobRun.last_finished_at, Campaign.id)))


def note_paced(campaign_id, now, completed):
    """Note in a commit of its own that the job looked at the campaign at
    `now`, or drop the note of a campaign that was completed (it is not in the
    job's list any more). A failed or skipped campaign is noted too, so one
    that always fails cannot keep the head of the list. Never raises."""
    name = STATE_PREFIX + str(campaign_id)
    try:
        if completed:
            db.session.execute(sa.delete(JobRun).where(JobRun.name == name))
        else:
            insert_ignoring_duplicates(
                db.session.connection(), JobRun.__table__, [{'name': name}],
                ['name'])
            db.session.execute(
                sa.update(JobRun).where(JobRun.name == name)
                .values(last_finished_at=now)
                .execution_options(synchronize_session=False))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning(
            'sponsor_pacing could not note campaign %d: %s', campaign_id,
            type(exc).__name__)


def drop_stale_notes():
    """Delete the `job_run` row of every campaign the job does not look at any
    more: `note_paced` drops a row only when the job itself completes the
    campaign, so one that ended another way (the brand cancelled it) would
    leave its row behind. Committed on its own; never raises."""
    try:
        active = sa.select(state_name()).where(
            Campaign.status.in_(JOB_STATUSES))
        db.session.execute(sa.delete(JobRun).where(
            JobRun.name.startswith(STATE_PREFIX, autoescape=True),
            JobRun.name.not_in(active)))
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning(
            'sponsor_pacing could not drop stale notes: %s',
            type(exc).__name__)


def pace_safely(campaign_id, now):
    """`pace` that never raises: the counts it adds, or `skipped` (another
    request moved the campaign first) or `failed` (logged by the class of the
    exception only, left for the next run) as one."""
    try:
        return pace(campaign_id, now)
    except SponsorError:
        db.session.rollback()
        return {'skipped': 1}
    except Exception as exc:
        db.session.rollback()
        current_app.logger.warning(
            'sponsor_pacing failed for campaign %d: %s', campaign_id,
            type(exc).__name__)
        return {'failed': 1}


def sponsor_pacing_job(now=None, budget_seconds=BUDGET_SECONDS,
                       clock=time.monotonic):
    """Create today's pacing slots for the running campaigns, complete the
    campaigns that are over (see `is_over`) and give back what they did not
    spend. Returns a dict of counts: the slots created, the campaigns
    completed, the cents returned to brands, the campaigns skipped (another
    request moved them first), the campaigns that failed and the campaigns
    deferred (not started because `budget_seconds` of `clock` were spent).

    The campaigns go in the order of `active_ids`, the least recently paced
    first, and a campaign is noted as paced when it was looked at, so what a
    run defers comes first in the next one and a campaign with a high id is
    never starved of its completion and its refund.

    It never spends and never resets a slot that exists, so it is safe to run
    again at any moment, or twice at once: a slot is created once (UNIQUE
    campaign, day, hour), and a campaign is completed once (the state table).
    A campaign that fails is logged by exception class and left for the next
    run.
    """
    started = clock()
    now = now or utcnow()
    counts = {'slots_created': 0, 'completed': 0, 'returned_cents': 0,
              'skipped': 0, 'failed': 0, 'deferred': 0}
    drop_stale_notes()
    campaign_ids = active_ids()
    for index, campaign_id in enumerate(campaign_ids):
        if clock() - started >= budget_seconds:
            counts['deferred'] = len(campaign_ids) - index
            break
        added = pace_safely(campaign_id, now)
        for name, number in added.items():
            counts[name] += number
        note_paced(campaign_id, now, bool(added.get('completed')))
    return counts
