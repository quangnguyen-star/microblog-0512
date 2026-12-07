"""Campaign statistics for the brand dashboard.

What a campaign spent on promoted views by day, how many views and link clicks
it earned, what a click cost and what is left to spend. Reads only; nothing
here writes or commits.
"""
import sqlalchemy as sa
from app import db
from app.models import AnalyticsEvent, Offer, Post, PromotedView
from app.sponsor import pacing


def spend_by_day(campaign):
    """What the campaign spent on views each day it spent anything, oldest
    first: `{day, spent_cents, views}`."""
    rows = db.session.execute(
        sa.select(PromotedView.day,
                  sa.func.coalesce(sa.func.sum(PromotedView.cost_cents), 0),
                  sa.func.count(PromotedView.id))
        .where(PromotedView.campaign_id == campaign.id)
        .group_by(PromotedView.day).order_by(PromotedView.day))
    return [{'day': day.isoformat(), 'spent_cents': spent, 'views': views}
            for day, spent, views in rows]


def click_count(campaign):
    """The link clicks recorded on the posts of the campaign's offers."""
    sponsored = (sa.select(Post.id)
                 .join(Offer, Offer.id == Post.sponsor_offer_id)
                 .where(Offer.campaign_id == campaign.id))
    return db.session.scalar(
        sa.select(sa.func.count(AnalyticsEvent.id)).where(
            AnalyticsEvent.kind == 'link_click',
            AnalyticsEvent.post_id.in_(sponsored)))


def cost_per_click(spent_cents, clicks):
    """The price of one click in whole cents, rounded half up, or None while
    there is no click."""
    if not clicks:
        return None
    return (2 * spent_cents + clicks) // (2 * clicks)


def campaign_stats(campaign):
    """The dashboard figures of `campaign`.

    `spent_cents` is the campaign's spend on views and `remaining_cents` what
    it can still spend or owe creators (0 once it ended: what was left went
    back to the brand). `views` counts the charged promoted views and `clicks`
    the `link_click` events of its sponsored posts. `cost_per_click_cents` is
    null until there is a click.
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
