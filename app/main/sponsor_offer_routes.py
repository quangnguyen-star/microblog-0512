"""The offer pages: a brand browses the creators and makes offers, answers the
posts creators submit, and a creator reads, answers and writes for the offers
they were sent. An admin passes or rejects the sponsored posts the safety
check held back.

The services in app/sponsor (market, offers, review) own every rule; these
pages read the form and show what they say.
"""
import json
import sqlalchemy as sa
from flask import abort, redirect, render_template, request, url_for
from flask_babel import _
from app import db
from app.agents.publishing import index_post
from app.main import bp
from app.main.forms import normalize_newlines
from app.main.sponsor_web import (
    acting_user, admin_page, attempt, brand_page, checked_id, creator_page,
    form_id, form_is_valid, page_of, say)
from app.models import Campaign, OPEN_OFFER_STATES, Offer, Post, User
from app.sponsor import (
    SponsorError, campaigns, checks, market, offers, review)
from app.sponsor.rules import TOPICS

# The running campaigns the creators page offers to send offers for.
RUNNING_MAX = 50


@bp.route('/brand/creators')
@brand_page
def brand_creators():
    """The opted-in creators, those with any of the chosen topics, and a
    button to make each one an offer for the chosen running campaign."""
    brand = acting_user()
    chosen = [name for name in request.args.getlist('topic')
              if name in TOPICS]
    running = db.session.scalars(
        campaigns.campaigns_query(brand, 'running')
        .limit(RUNNING_MAX)).all()
    wanted = request.args.get('campaign', type=int)
    selected = next((c for c in running if c.id == wanted),
                    running[0] if running else None)
    items, prev_url, next_url = page_of(
        market.creators_query(chosen, brand.id))
    open_offers = set()
    if selected is not None:
        open_offers = set(db.session.scalars(
            sa.select(Offer.creator_id).where(
                Offer.campaign_id == selected.id,
                Offer.status.in_(OPEN_OFFER_STATES))))
    return render_template(
        'sponsor/creators.html', title=_('Creators'), creators=items.items,
        profiles=market.profiles_of(items.items),
        topic_names=market.profile_topics, topics=TOPICS, chosen=chosen,
        running=running, selected=selected, open_offers=open_offers,
        prev_url=prev_url, next_url=next_url)


@bp.route('/brand/offers', methods=['POST'])
@brand_page
def offer_send():
    if not form_is_valid():
        return redirect(url_for('main.brand_creators'))
    campaign_id = form_id('campaign_id')
    creator_id = form_id('creator_id')
    offer, error = attempt(offers.send, acting_user(), campaign_id,
                           creator_id)
    if error:
        say(error, 'danger')
        return redirect(url_for('main.brand_creators', campaign=campaign_id))
    say(_('Your offer was sent. The creator has 72 hours to answer.'))
    return redirect(url_for('main.campaign_page', campaign_id=campaign_id))


def brand_offer_or_404(offer_id):
    """The offer of the signed-in brand; anyone else's is a 404."""
    checked_id(offer_id)
    try:
        offer = offers.get_for(acting_user(), offer_id)
    except SponsorError:
        abort(404)
    if offer.brand_id != acting_user().id:
        abort(404)
    return offer


@bp.route('/brand/offers/<int:offer_id>/<any(approve,changes,withdraw):action>',
          methods=['POST'])
@brand_page
def brand_offer_action(offer_id, action):
    """Approve a submitted post (it goes live and the creator is paid), ask
    for changes to it with a note, or take an offer back."""
    campaign_id = brand_offer_or_404(offer_id).campaign_id
    if form_is_valid():
        brand = acting_user()
        if action == 'approve':
            offer, error = attempt(offers.approve, brand, offer_id)
            done = _('The post is live and the creator was paid.')
            if offer is not None:
                index_post(db.session.get(Post, offer.post_id),
                           offer.post_id)
        elif action == 'changes':
            offer, error = attempt(
                offers.request_changes, brand, offer_id,
                normalize_newlines(request.form.get('note', '')))
            done = _('The creator was asked for changes.')
        else:
            offer, error = attempt(offers.withdraw, brand, offer_id)
            done = _('The offer was withdrawn.')
        say(error or done, 'danger' if error else 'info')
    return redirect(url_for('main.campaign_page', campaign_id=campaign_id))


def creator_offer_or_404(offer_id):
    """The offer made to the signed-in creator; anyone else's is a 404."""
    checked_id(offer_id)
    try:
        offer = offers.get_for(acting_user(), offer_id)
    except SponsorError:
        abort(404)
    if offer.creator_id != acting_user().id:
        abort(404)
    return offer


def offer_view(offer, campaign=None, brand=None):
    """What a creator reads about an offer: the campaign, the brand's name,
    the words the post must hold and what can be done now. A list passes the
    campaign and brand it read for all its offers at once."""
    campaign = campaign or db.session.get(Campaign, offer.campaign_id)
    return {
        'offer': offer, 'campaign': campaign,
        'brand': offers.brand_label(brand or offer.brand),
        'words': json.loads(campaign.required_words_json),
        'can_answer': offer.status == 'sent',
        'can_submit': offer.status in offers.SUBMIT_FROM}


def offer_views(items):
    """`offer_view` of each of `items`, with their campaigns and brands read
    in two queries, not two per offer."""
    campaign_rows = {campaign.id: campaign for campaign in db.session.scalars(
        sa.select(Campaign).where(
            Campaign.id.in_(list({offer.campaign_id for offer in items}))))}
    brand_rows = {user.id: user for user in db.session.scalars(
        sa.select(User).where(
            User.id.in_(list({offer.brand_id for offer in items}))))}
    return [offer_view(offer, campaign_rows[offer.campaign_id],
                       brand_rows[offer.brand_id]) for offer in items]


@bp.route('/offers')
@creator_page
def creator_offers():
    items, prev_url, next_url = page_of(
        offers.offers_query(acting_user())
        .where(Offer.creator_id == acting_user().id))
    return render_template(
        'sponsor/offers.html', title=_('Offers'),
        offers=offer_views(items.items),
        prev_url=prev_url, next_url=next_url)


def offer_page(offer, error=None, body=None, gif_url=None):
    return render_template(
        'sponsor/offer.html', title=_('Offer'), view=offer_view(offer),
        error=error, body=offer.submitted_body if body is None else body,
        gif_url=offer.submitted_gif_url if gif_url is None else gif_url,
        body_max=offers.BODY_MAX, rounds_max=offers.CHANGE_ROUNDS_MAX)


@bp.route('/offers/<int:offer_id>')
@creator_page
def creator_offer(offer_id):
    return offer_page(creator_offer_or_404(offer_id))


@bp.route('/offers/<int:offer_id>/<any(accept,decline):action>',
          methods=['POST'])
@creator_page
def creator_offer_answer(offer_id, action):
    creator_offer_or_404(offer_id)
    if form_is_valid():
        answer = offers.accept if action == 'accept' else offers.decline
        _answered, error = attempt(answer, acting_user(), offer_id)
        say(error or (_('You accepted the offer. Write the post now.')
                      if action == 'accept'
                      else _('You declined the offer.')),
            'danger' if error else 'info')
    return redirect(url_for('main.creator_offers'))


@bp.route('/offers/<int:offer_id>/submit', methods=['POST'])
@creator_page
def creator_offer_submit(offer_id):
    """Send the post for an accepted offer. A post that misses a required
    word is refused and stays in the form to be changed."""
    offer = creator_offer_or_404(offer_id)
    if not form_is_valid():
        return redirect(url_for('main.creator_offer', offer_id=offer_id))
    body = normalize_newlines(request.form.get('body', ''))
    gif_url = request.form.get('gif_url', '').strip()
    sent, error = attempt(offers.submit, acting_user(), offer_id, body,
                          gif_url or None)
    if error:
        return offer_page(offer, error, body, gif_url), 400
    say(_('Your post is waiting for an admin to read it first.')
        if sent.status == 'in_review'
        else _('Your post was sent to the brand.'))
    return redirect(url_for('main.creator_offers'))


@bp.route('/admin/sponsor-review')
@admin_page
def admin_sponsor_review():
    status = request.args.get('status', 'pending')
    try:
        query = review.queue_query(status)
    except SponsorError:
        abort(404)
    items, prev_url, next_url = page_of(query)
    details = review.details(items.items)
    return render_template(
        'sponsor/review.html', title=_('Sponsored post review'),
        status=status, statuses=review.STATUSES,
        unavailable=checks.UNAVAILABLE,
        rows=[{'review': item, 'info': details[item.id],
               'verdict': review.verdict_of(item)} for item in items.items],
        prev_url=prev_url, next_url=next_url)


@bp.route('/admin/sponsor-review/<int:offer_id>/<any(pass,reject):action>',
          methods=['POST'])
@admin_page
def admin_sponsor_decide(offer_id, action):
    checked_id(offer_id)
    if form_is_valid():
        note = normalize_newlines(request.form.get('note', '')).strip()
        _decided, error = attempt(review.decide, acting_user(), offer_id,
                                  action == 'pass', note or None)
        say(error or (_('The post was passed on to the brand.')
                      if action == 'pass'
                      else _('The post was returned to the creator.')),
            'danger' if error else 'info')
    return redirect(url_for('main.admin_sponsor_review'))
