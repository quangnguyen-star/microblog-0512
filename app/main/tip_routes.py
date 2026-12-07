"""Tipping a post from its page, and the tip count of the posts a page lists.

The tip form is on the page of one post (/post/<id>); a list of posts shows
the count and a link to that page. tips.tip_post owns the rules (amount, note,
card, daily cap, the payment key) and raises CreatorError; these routes show
what it says. The amount is a whole number of dollars, and the form carries a
payment key made fresh for each render, so a double click or a reload of the
answer is one charge.
"""
import re
import secrets
from flask import abort, before_render_template, has_request_context, \
    redirect, request, url_for
from flask_babel import _
from flask_login import current_user, login_required
import sqlalchemy as sa
from app import db
from app.api.bookmarks import MAX_POST_ID
from app.creator import tips
from app.feed.visibility import feed_filter
from app.main import bp
from app.main.creator_web import (
    card_token_from_form, expired_form, lost_a_race, refuse, saved_cards, say)
from app.models import Payment, Post, Tip
from app.services import RetryableError

PRESET_AMOUNTS = (1, 3, 5, 10)
PERMALINK_TEMPLATE = 'post_page.html'


@before_render_template.connect
def load_tips_of_listed_posts(sender, template, context, **extra):
    """Give the post card the tip count of whichever page hands the template
    a list of posts, in one query. The page of a single post also gets what
    its tip form needs: the viewer's saved cards and a payment key of its
    own."""
    posts = context.get('posts')
    if not has_request_context() or not isinstance(posts, (list, tuple)):
        return
    context['tip_counts'] = tips.tip_counts(
        [post.id for post in posts if isinstance(post, Post)])
    if template.name == PERMALINK_TEMPLATE and current_user.is_authenticated:
        context['tip_panel'] = {
            'cards': saved_cards(current_user),
            'key': secrets.token_hex(12),
            'presets': PRESET_AMOUNTS,
        }


def chosen_amount():
    """The amount the form asks for: a preset, or the custom field when
    "custom" is chosen. Anything that is not a whole number is passed on as
    text, which the service refuses with its own message."""
    amount = request.form.get('amount', '')
    if amount == 'custom':
        amount = request.form.get('custom_amount', '')
    amount = amount.strip()
    return int(amount) if re.fullmatch(r'[0-9]{1,6}', amount) else amount


def readable_post_or_404(post_id):
    """The post a tip may name: the posts the permalink shows, no others. A
    hidden post is a 404 for everyone but an admin, and so is the
    announcement of an article that is not published."""
    if not 0 < post_id <= MAX_POST_ID:
        abort(404)
    return db.first_or_404(sa.select(Post).where(
        Post.id == post_id,
        *feed_filter(current_user, strict=False, mutes=False)))


def tip_already_sent(user, post, key, amount):
    """True when `key` already made a tip of `amount` dollars from `user` on
    `post`: the form was sent a second time. It is asked before the card is
    read, because a card typed into the form is a new card every time, and
    the payment key would then meet a different card and be refused for it
    instead of answering with the tip that was made. The key is the one
    tips.tip_post builds, `tip:<tipper id>:<key>`."""
    if (not isinstance(key, str) or not tips.KEY_PATTERN.fullmatch(key)
            or not isinstance(amount, int)):
        return False
    return db.session.scalar(
        sa.select(Tip.id).join(Payment, Payment.id == Tip.payment_id)
        .where(Payment.idem_key == 'tip:%d:%s' % (user.id, key),
               Tip.tipper_id == user.id, Tip.post_id == post.id,
               Tip.amount_cents == amount * 100).limit(1)) is not None


@bp.route('/post/<int:post_id>/tip', methods=['POST'])
@login_required
def tip_post(post_id):
    post = readable_post_or_404(post_id)
    back = url_for('main.post_permalink', post_id=post.id)
    if expired_form():
        return redirect(back)
    amount = chosen_amount()
    key = request.form.get('key')
    if tip_already_sent(current_user, post, key, amount):
        say(_('That tip was already sent.'))
        return redirect(back)
    try:
        tip, created = tips.tip_post(
            current_user, post, amount, note=request.form.get('note'),
            card_token=card_token_from_form(current_user), key=key)
    except RetryableError as error:
        if lost_a_race(error, lambda: tip_already_sent(
                current_user, post, key, amount)):
            say(_('That tip was already sent.'))
            return redirect(back)
        return refuse(error, back)
    if created:
        say(_('Thank you, your tip was sent.'))
    else:
        say(_('That tip was already sent.'))
    return redirect(back)
