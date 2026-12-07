"""Campaign statistics for the brand dashboard.

What a campaign spent on promoted views by day, how many views and link clicks
it earned, what a click cost and what is left to spend. Reads only; nothing
here writes or commits.
"""
import sqlalchemy as sa
from app import db
from app.models import AnalyticsEvent, LedgerEntry, Offer, Post
from app.payments import ledger
from app.sponsor import pacing


def spend_by_day(campaign):
    """What the campaign spent on views each day it spent anything, oldest
    first: `{day, spent_cents, views}`. It is read from the ledger, the
    `promoted_view` debits of the campaign's account, because the
    `promoted_view` rows go with their post when it is deleted and the ledger
    is never changed. A debit is dated when it was written, which is the day
    of the view (a view is served and posted in one transaction)."""
    by_day = sa.func.date(LedgerEntry.created_at, type_=sa.Date)
    rows = db.session.execute(
        sa.select(by_day, sa.func.sum(LedgerEntry.amount_cents),
                  sa.func.count(LedgerEntry.id))
        .where(LedgerEntry.account == ledger.campaign_account(campaign.id),
               LedgerEntry.type == ledger.PROMOTED_VIEW)
        .group_by(by_day).order_by(by_day))
    return [{'day': day.isoformat(), 'spent_cents': -int(spent),
             'views': views}
            for day, spent, views in rows]


def click_count(campaign):
    """The link clicks recorded on the posts of the campaign's offers: every
    `link_click` event of those posts, whoever clicked and however they came
    to the post, not only the clicks that followed a promoted view."""
    sponsored = (sa.select(Post.id)
                 .join(Offer, Offer.id == Post.sponsor_offer_id)
                 .where(Offer.campaign_id == campaign.id))
    return db.session.scalar(
        sa.select(sa.func.count(AnalyticsEvent.id)).where(
            AnalyticsEvent.kind == 'link_click',
            AnalyticsEvent.post_id.in_(sponsored)))


def cost_per_click(spent_cents, clicks):
    """The price of one click in whole cents, rounded half up (so a click that
    cost less than half a cent is 0), or None while there is no click."""
    if not clicks:
        return None
    return (2 * spent_cents + clicks) // (2 * clicks)


def campaign_stats(campaign):
    """The dashboard figures of `campaign`.

    `spent_cents` is the campaign's spend on views and `remaining_cents` what
    it can still spend or owe creators (0 once it ended: what was left went
    back to the brand). `views` counts the charged promoted views and `clicks`
    all the `link_click` events of its sponsored posts. `cost_per_click_cents`
    is the spend on views over the clicks, in whole cents (see
    `cost_per_click`), and null until there is a click.
    """
    days = spend_by_day(campaign)
    clicks = click_count(campaign)
    return {
        'campaign_id': campaign.id,
        'status': campaign.status,
        'budget_cents': campaign.budget_cents,
        'daily_cap_cents': campaign.daily_cap_cents,
        'spent_cents': campaign.spent_cents,
        'remaining_cents': pacing.remaining_cents(campaign),
        'views': sum(day['views'] for day in days),
        'clicks': clicks,
        'cost_per_click_cents': cost_per_click(campaign.spent_cents, clicks),
        'spend_by_day': days}
