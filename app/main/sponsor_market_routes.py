"""The settings pages of the sponsored posts: the topics a user follows (they
decide which promoted posts the home timeline may show) and a creator's
marketplace profile (opt in, a rate per post and up to 5 topics).

The services in app/sponsor (topics, market) own every rule; these pages read
the form and show what they say.
"""
from flask import redirect, render_template, request, url_for
from flask_babel import _
from flask_login import login_required
from app.main import bp
from app.main.sponsor_web import (
    acting_user, attempt, creator_page, form_is_valid, money_field, say)
from app.sponsor import market, topics
from app.sponsor.rules import (
    CREATOR_TOPICS_MAX, RATE_MAX_CENTS, RATE_MIN_CENTS, TOPICS)


@bp.route('/settings/topics', methods=['GET', 'POST'])
@login_required
def settings_topics():
    user = acting_user()
    if request.method == 'POST' and form_is_valid():
        chosen, error = attempt(topics.set_user_topics, user,
                                request.form.getlist('topics'))
        if error:
            say(error, 'danger')
        else:
            say(_('The topics you follow were saved.'))
        return redirect(url_for('main.settings_topics'))
    return render_template(
        'sponsor/topics.html', title=_('Topics'), topics=TOPICS,
        followed=topics.user_topics(user))


def profile_form(user, form=None):
    """What the marketplace form holds: the submitted fields, else the saved
    profile."""
    if form is not None:
        return {'enabled': form.get('enabled') == 'y',
                'rate': form.get('rate', ''),
                'topics': form.getlist('topics')}
    profile = market.profile_of(user)
    cents = profile.rate_cents if profile else None
    return {'enabled': bool(profile and profile.enabled),
            'rate': '' if cents is None else '%d.%02d' % divmod(cents, 100),
            'topics': market.profile_topics(profile)}


def profile_page(user, values, error=None):
    return render_template(
        'sponsor/marketplace.html', title=_('Creator marketplace'),
        values=values, error=error, topics=TOPICS,
        topics_max=CREATOR_TOPICS_MAX, rate_low=RATE_MIN_CENTS // 100,
        rate_high=RATE_MAX_CENTS // 100)


def profile_data(form):
    """The marketplace profile fields a form sets: a blank rate clears it."""
    rate = form.get('rate', '').strip()
    return {'enabled': form.get('enabled') == 'y',
            'rate_cents': money_field(rate, RATE_MIN_CENTS, RATE_MAX_CENTS,
                                      _('Your rate per post'))
            if rate else None,
            'topics': form.getlist('topics')}


@bp.route('/settings/marketplace', methods=['GET', 'POST'])
@creator_page
def settings_marketplace():
    user = acting_user()
    if request.method == 'GET':
        return profile_page(user, profile_form(user))
    if not form_is_valid():
        return redirect(url_for('main.settings_marketplace'))
    _saved, error = attempt(lambda: market.save_profile(
        user, profile_data(request.form)))
    if error:
        return profile_page(user, profile_form(user, request.form),
                            error), 400
    say(_('Your marketplace profile was saved.'))
    return redirect(url_for('main.settings_marketplace'))
