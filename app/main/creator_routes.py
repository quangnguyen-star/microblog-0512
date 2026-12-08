"""The Creator mode page: turn the mode on, set up tiers, ask for writing help.

The services in app/creator own the rules and raise CreatorError; these routes
show what the service says. The tier forms send every field each time, and the
price field of a tier with a pending price holds the pending price, so saving
a description does not quietly cancel the price change.
"""
import re
from flask import redirect, render_template, request, url_for
from flask_babel import _
from flask_login import current_user, login_required
from app.creator import CreatorError, helper, profile, tiers
from app.main import bp
from app.main.creator_web import (
    FORM_EXPIRED, PERK_LABELS, creator_page, expired_form, refuse, say,
    script_csrf_ok, script_csrf_token)
from app.main.forms import EmptyForm


def tier_form_fields():
    """The tier fields a submitted form carries, as the keyword arguments of
    the tier services. A price that is not a whole number of digits is passed
    on as text, which the service refuses with its own message."""
    price = request.form.get('price', '').strip()
    return {
        'name': request.form.get('name', ''),
        'price': int(price) if re.fullmatch(r'[0-9]{1,6}', price) else price,
        'description': request.form.get('description', ''),
        'perks': request.form.getlist('perks'),
    }


def tier_rows(creator):
    """Each tier of `creator` with what its form shows: the perks it holds and
    the price the form is filled with (the pending one, when there is one)."""
    return [{
        'tier': tier,
        'perks': tiers.tier_perks(tier),
        'form_price': (tier.pending_price_cents
                       if tier.pending_price_cents is not None
                       else tier.price_cents) // 100,
    } for tier in tiers.tiers_of(creator)]


def back_to_creator():
    return redirect(url_for('main.creator'))


def repeats_a_tier(fields):
    """True when the creator already has a tier made of exactly these fields:
    the form was sent a second time (a double click, or Back and send again),
    and the tier it made is there. The fields are cleaned the way the service
    cleans them, so a bad one is still the service's message."""
    cleaned = tiers.clean_changes(fields)
    return any(
        tiers.name_key(tier.name) == tiers.name_key(cleaned['name'])
        and cleaned['price'] * 100 in (tier.price_cents,
                                       tier.pending_price_cents)
        and tier.description == cleaned['description']
        and tiers.tier_perks(tier) == cleaned['perks']
        for tier in tiers.tiers_of(current_user))


@bp.route('/creator')
@login_required
def creator():
    return render_template(
        'creator/index.html', title=_('Creator mode'), form=EmptyForm(),
        profile=profile.profile_of(current_user),
        tier_rows=tier_rows(current_user) if current_user.is_creator else [],
        max_tiers=tiers.MAX_TIERS, perk_labels=PERK_LABELS,
        tier_help_url=url_for('main.tier_help'),
        tier_help_csrf=script_csrf_token())


@bp.route('/creator/mode', methods=['POST'])
@login_required
def creator_mode():
    if expired_form():
        return back_to_creator()
    mode = request.form.get('mode')
    if mode not in ('on', 'off'):
        say(_('Choose whether to turn Creator mode on or off.'))
        return back_to_creator()
    try:
        profile.update_profile(
            current_user, is_creator=mode == 'on',
            accept_terms=True if request.form.get('accept_terms') else None)
    except CreatorError as error:
        return refuse(error, url_for('main.creator'))
    if mode == 'on':
        say(_('Creator mode is on.'))
    else:
        say(_('Creator mode is off. Your tiers and subscriptions stay as '
              'they are.'))
    return back_to_creator()


@bp.route('/creator/tiers', methods=['POST'])
@creator_page
def create_tier():
    if expired_form():
        return back_to_creator()
    fields = tier_form_fields()
    try:
        if repeats_a_tier(fields):
            say(_('That tier was already added.'))
            return back_to_creator()
        tiers.create_tier(
            current_user, fields['name'], fields['price'],
            description=fields['description'], perks=fields['perks'])
    except CreatorError as error:
        return refuse(error, url_for('main.creator'))
    say(_('The tier was added.'))
    return back_to_creator()


@bp.route('/creator/tiers/<int:tier_id>', methods=['POST'])
@creator_page
def update_tier(tier_id):
    if expired_form():
        return back_to_creator()
    try:
        tiers.update_tier(current_user, tier_id, **tier_form_fields())
    except CreatorError as error:
        return refuse(error, url_for('main.creator'))
    say(_('The tier was saved.'))
    return back_to_creator()


@bp.route('/creator/tiers/<int:tier_id>/delete', methods=['POST'])
@creator_page
def delete_tier(tier_id):
    if expired_form():
        return back_to_creator()
    try:
        tiers.delete_tier(current_user, tier_id)
    except CreatorError as error:
        if error.status == 404 and 0 < tier_id <= tiers.MAX_ID:
            say(_('You have no such tier. It may already have been deleted.'))
            return back_to_creator()
        return refuse(error, url_for('main.creator'))
    say(_('The tier was deleted.'))
    return back_to_creator()


@bp.route('/creator/tiers/help', methods=['POST'])
@login_required
def tier_help():
    """A suggested name and description for a tier, for the creator to edit:
    the answer to static/tiers.js. It changes no tier. The script sends the
    page's token as X-CSRFToken, since a JSON request has no form to carry
    it. A refusal is the service's message with its status, and a 429 carries
    Retry-After."""
    if not script_csrf_ok():
        return {'error': str(FORM_EXPIRED)}, 400, {}
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {'error': str(_('Send the perks and notes as JSON.'))}, 400, {}
    try:
        suggestion = helper.suggest(current_user, perks=data.get('perks'),
                                    bullets=data.get('bullets'))
    except CreatorError as error:
        headers = {}
        if error.retry_after is not None:
            headers['Retry-After'] = str(error.retry_after)
        return {'error': str(error.message)}, error.status, headers
    return {'name': suggestion['name'],
            'description': suggestion['description']}, 200, {}
