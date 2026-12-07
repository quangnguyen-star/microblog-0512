"""Pacing: how much a campaign may spend on promoted views, and when.

A promoted view costs VIEW_CENTS and is served only from 08:00 to 22:00 UTC.
Every campaign day has one `pacing_slot` row for each of those 14 hours, with
an allowance of floor(daily cap / 14 * 1.2), and one sentinel row with hour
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
never reset.

Like the rest of the package `serve` does not commit; the job commits itself,
once per campaign.
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from flask import current_app
from app import db
from app.analytics import events as analytics_events
from app.models import Campaign, Offer, PacingSlot, PromotedView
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

# The job looks at this many running or paused campaigns at a time.
JOB_BATCH = 100

# What `serve` answers: the view was charged, it was charged earlier today
# (the post is shown again at no cost) or it is not served (None).
CHARGED = 'charged'
REPEAT = 'repeat'


class Refused(Exception):
    """A slot or the budget has no room for the view; undoes the savepoint."""


def hour_allowance(daily_cap_cents):
    """floor(daily cap / 14 * 1.2) in whole cents, worked in integers."""
    return daily_cap_cents * 12 // 140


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
    account less what its approved and posted offers are owed, never below
    0."""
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


def serve(campaign_id, post, viewer, now=None):
    """Charge the campaign for showing the sponsored `post` to `viewer` and
    return CHARGED, REPEAT (`viewer` was charged for this post today already,
    nothing more is taken) or None when the view is not served: outside the
    serving hours, a campaign that is not running or not in its dates, a slot
    or the day cap with no room, or a campaign whose account would drop below
    what its offers are owed. A view that is not served changes nothing.

    The campaign row is locked first and the ledger accounts after, the order
    every campaign move and offer step takes. The caller commits, which
    releases the locks; call it soon after.
    """
    now = now or utcnow()
    day = now.date()
    if not is_serving_hour(now):
        return None
    campaign = campaigns.locked(campaign_id)
    if (campaign is None or campaign.status != 'running'
            or not runs_on(campaign, day)):
        return None
    offer = (None if post.sponsor_offer_id is None
             else db.session.get(Offer, post.sponsor_offer_id))
    if (offer is None or offer.campaign_id != campaign.id
            or offer.status != 'posted'):
        return None
    if charged_today(post.id, viewer.id, day):
        return REPEAT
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
    analytics_events.record_event(
        'post_view', post.user_id, post_id=post.id, actor_id=viewer.id,
        occurred_at=now)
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


def active_ids(after):
    """The ids of the next running or paused campaigns after `after`."""
    return list(db.session.scalars(
        sa.select(Campaign.id)
        .where(Campaign.status.in_(('running', 'paused')),
               Campaign.id > after)
        .order_by(Campaign.id).limit(JOB_BATCH)))


def sponsor_pacing_job(now=None):
    """Create today's pacing slots for the running campaigns, complete the
    campaigns that are over (see `is_over`) and give back what they did not
    spend. Returns a dict of counts: the slots created, the campaigns
    completed, the cents returned to brands, the campaigns skipped (another
    request moved them first) and the campaigns that failed.

    It never spends and never resets a slot that exists, so it is safe to run
    again at any moment, or twice at once: a slot is created once (UNIQUE
    campaign, day, hour), and a campaign is completed once (the state table).
    A campaign that fails is logged by exception class and left for the next
    run.
    """
    now = now or utcnow()
    counts = {'slots_created': 0, 'completed': 0, 'returned_cents': 0,
              'skipped': 0, 'failed': 0}
    after = 0
    while True:
        campaign_ids = active_ids(after)
        if not campaign_ids:
            break
        for campaign_id in campaign_ids:
            after = campaign_id
            try:
                for name, added in pace(campaign_id, now).items():
                    counts[name] += added
            except SponsorError:
                db.session.rollback()
                counts['skipped'] += 1
            except Exception as exc:
                db.session.rollback()
                current_app.logger.warning(
                    'sponsor_pacing failed for campaign %d: %s', campaign_id,
                    type(exc).__name__)
                counts['failed'] += 1
    return counts
