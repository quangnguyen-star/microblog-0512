"""The campaign pages of a brand: write a campaign, launch, pause, resume or
cancel it, and read its dashboard (spend by day, views, clicks, cost per click
and what is left of the budget) with the offers made for it.

Every rule is in app/sponsor/campaigns.py; these pages read the form and show
what the service says.
"""
from datetime import timedelta
import json
import re
from flask import abort, redirect, render_template, request, url_for
from flask_babel import _
from app import db
from app.main import bp
from app.main.forms import normalize_newlines
from app.main.sponsor_web import (
    acting_user, attempt, brand_page, checked_id, form_is_valid, money_field,
    say)
from app.models import Offer, User
from app.moderation import utcnow
from app.sponsor import SponsorError, budget, campaigns, offers, stats
from app.sponsor.rules import (
    BRIEF_MAX, BUDGET_MAX_CENTS, BUDGET_MIN_CENTS, CAMPAIGN_DAYS_MAX,
    CAMPAIGN_NAME_MAX, CAMPAIGN_TOPICS_MAX, REQUIRED_WORD_MAX,
    REQUIRED_WORDS_MAX, TOPICS)

# The offers of a campaign its page lists, newest first.
OFFERS_MAX = 50
WORD_SPLIT = re.compile(r'[,\n]')


def limits():
    """The limits the campaign form states, from the rules the service
    enforces."""
    return {'brief_max': BRIEF_MAX, 'name_max': CAMPAIGN_NAME_MAX,
            'budget_low': BUDGET_MIN_CENTS // 100,
            'budget_high': BUDGET_MAX_CENTS // 100,
            'days_max': CAMPAIGN_DAYS_MAX, 'topics_max': CAMPAIGN_TOPICS_MAX,
            'words_max': REQUIRED_WORDS_MAX, 'word_max': REQUIRED_WORD_MAX}


def moved_message(action):
    return {
        'launch': _('The campaign is running.'),
        'pause': _('The campaign is paused.'),
        'resume': _('The campaign is running again.'),
        'cancel': _('The campaign was cancelled.'),
    }[action]


def campaign_or_404(campaign_id):
    """The campaign of the signed-in brand; another brand's is a 404, as one
    that does not exist is."""
    checked_id(campaign_id)
    try:
        return campaigns.get_for_brand(acting_user(), campaign_id)
    except SponsorError:
        abort(404)


def campaign_data(form):
    """The fields of a campaign as the service takes them. Money is typed in
    dollars and sent in cents; a name left blank is left out, so a new
    campaign gets the default name and an edit keeps the one it has."""
    budget_cents = money_field(form.get('budget'), BUDGET_MIN_CENTS,
                               BUDGET_MAX_CENTS, _('The total budget'))
    daily_cents = money_field(form.get('daily_cap'), 1, budget_cents,
                              _('The daily cap'))
    data = {
        'brief': normalize_newlines(form.get('brief', '')),
        'topics': form.getlist('topics'),
        'required_words': [
            word.strip() for word in WORD_SPLIT.split(
                form.get('required_words', '')) if word.strip()],
        'budget_cents': budget_cents, 'daily_cap_cents': daily_cents,
        'starts_on': form.get('starts_on', '').strip(),
        'ends_on': form.get('ends_on', '').strip()}
    name = form.get('name', '').strip()
    if name:
        data['name'] = name
    return data


def form_values(form=None, campaign=None):
    """What the campaign form holds: what was submitted, else the campaign
    being edited, else the defaults of a new one (a 30-day run from today)."""
    if form is not None:
        return {'name': form.get('name', ''), 'brief': form.get('brief', ''),
                'budget': form.get('budget', ''),
                'daily_cap': form.get('daily_cap', ''),
                'starts_on': form.get('starts_on', ''),
                'ends_on': form.get('ends_on', ''),
                'required_words': form.get('required_words', ''),
                'topics': form.getlist('topics')}
    if campaign is not None:
        return {'name': campaign.name, 'brief': campaign.brief,
                'budget': budget.usd(campaign.budget_cents),
                'daily_cap': budget.usd(campaign.daily_cap_cents),
                'starts_on': campaign.starts_on.isoformat(),
                'ends_on': campaign.ends_on.isoformat(),
                'required_words': ', '.join(
                    json.loads(campaign.required_words_json)),
                'topics': json.loads(campaign.topics_json)}
    today = utcnow().date()
    return {'name': '', 'brief': '', 'budget': '', 'daily_cap': '',
            'starts_on': today.isoformat(),
            'ends_on': (today + timedelta(days=30)).isoformat(),
            'required_words': '', 'topics': []}


def form_page(campaign, values, error=None):
    return render_template(
        'sponsor/campaign_form.html',
        title=_('Edit campaign') if campaign else _('New campaign'),
        campaign=campaign, values=values, error=error, topics=TOPICS,
        **limits())


@bp.route('/brand/campaigns/new')
@brand_page
def campaign_new():
    return form_page(None, form_values())


@bp.route('/brand/campaigns', methods=['POST'])
@brand_page
def campaign_create():
    if not form_is_valid():
        return redirect(url_for('main.campaign_new'))
    campaign, error = attempt(lambda: campaigns.create(
        acting_user(), campaign_data(request.form)))
    if error:
        return form_page(None, form_values(request.form), error), 400
    say(_('The campaign was saved as a draft. Launch it when you are '
          'ready.'))
    return redirect(url_for('main.campaign_page', campaign_id=campaign.id))


@bp.route('/brand/campaigns/<int:campaign_id>/edit', methods=['GET', 'POST'])
@brand_page
def campaign_edit(campaign_id):
    campaign = campaign_or_404(campaign_id)
    if campaign.status != 'draft':
        say(_('Only a draft can be edited, and this campaign is %(status)s.',
              status=campaign.status), 'danger')
        return redirect(url_for('main.campaign_page',
                                campaign_id=campaign_id))
    if request.method == 'GET':
        return form_page(campaign, form_values(campaign=campaign))
    if not form_is_valid():
        return redirect(url_for('main.campaign_edit',
                                campaign_id=campaign_id))
    _saved, error = attempt(lambda: campaigns.update(
        acting_user(), campaign_id, campaign_data(request.form)))
    if error:
        return form_page(campaign, form_values(request.form), error), 400
    say(_('The campaign was saved.'))
    return redirect(url_for('main.campaign_page', campaign_id=campaign_id))


def offers_of(campaign):
    """The newest offers of `campaign` with the username of each creator."""
    query = (offers.offers_query(acting_user(), campaign_id=campaign.id)
             .join(User, User.id == Offer.creator_id)
             .add_columns(User.username).limit(OFFERS_MAX))
    shown = []
    for offer, username in db.session.execute(query):
        status = offers.shown_status(offer, True)
        # The brand reads the text of a post only while it waits for the
        # brand or is live (see api.sponsor_offers.offer_dict).
        readable = offer.status in ('submitted', 'posted')
        shown.append({
            'offer': offer, 'creator': username, 'status': status,
            'body': offer.submitted_body if readable else None,
            'gif_url': offer.submitted_gif_url if readable else None})
    return shown


@bp.route('/brand/campaigns/<int:campaign_id>')
@brand_page
def campaign_page(campaign_id):
    campaign = campaign_or_404(campaign_id)
    return render_template(
        'sponsor/campaign.html', title=campaign.name, campaign=campaign,
        stats=stats.campaign_stats(campaign),
        topics=json.loads(campaign.topics_json),
        words=json.loads(campaign.required_words_json),
        offers=offers_of(campaign),
        balance_cents=budget.balance(acting_user()),
        change_rounds_max=offers.CHANGE_ROUNDS_MAX)


@bp.route('/brand/campaigns/<int:campaign_id>/'
          '<any(launch,pause,resume,cancel):action>', methods=['POST'])
@brand_page
def campaign_move(campaign_id, action):
    campaign_or_404(campaign_id)
    if form_is_valid():
        move = {'launch': campaigns.launch_campaign,
                'pause': campaigns.pause, 'resume': campaigns.resume,
                'cancel': campaigns.cancel}[action]
        _moved, error = attempt(move, acting_user(), campaign_id)
        say(error or moved_message(action), 'danger' if error else 'info')
    return redirect(url_for('main.campaign_page', campaign_id=campaign_id))
