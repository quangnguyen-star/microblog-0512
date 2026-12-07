"""The tag page, the trending page, and the controls that follow tags and mute
tags, words and people."""
from flask import abort, current_app, flash, redirect, render_template, \
    request, url_for
from flask_babel import _
from flask_login import current_user, login_required
import sqlalchemy as sa
from app import db, usage
from app.feed import FeedError
from app.feed import mutes as feed_mutes
from app.feed import tags as feed_tags
from app.feed.linkify import linkify_tags, tag_mentions
from app.feed.listing import unlocked_for
from app.feed.serialize import iso_z
from app.feed.summary import get_summary
from app.feed.timelines import tag_posts_query
from app.feed.trending import block_tag, trending_for, unblock_tag
from app.main import bp
from app.main.forms import EmptyForm
from app.main.routes import admin_required, bookmarked_ids_of, safe_next_url
from app.models import MutedTerm, Tag, User, UserMute
from app.moderation import utcnow
from app.pagination import last_page_redirect, requested_page

# Tag ids beyond the database integer range cannot match a row, and sqlite
# raises on them instead of answering with no rows.
MAX_TAG_ID = 2 ** 63 - 1

# Each summary request can spend the shared hourly Gemini budget and hold a
# thread for up to 65 seconds, so a user gets a few an hour.
SUMMARY_SCOPE = 'tag_summary_user'
SUMMARY_PER_HOUR = 20


def trending_box():
    """What the trending box shows the signed-in user: the entries and the
    time they were computed. A template calls it, so only the pages that
    show the box read the list."""
    entries, computed_at = trending_for(current_user)
    return {'entries': entries, 'computed_at': computed_at}


def holds_mutes():
    """Whether the signed-in user muted any word, tag or person."""
    return feed_mutes.held_count(current_user) > 0 or bool(db.session.scalar(
        sa.select(sa.exists().where(UserMute.user_id == current_user.id))))


def seconds_to_next_hour():
    """How long until the usage window of an hour rolls over (UTC)."""
    now = utcnow()
    return 3600 - (now.minute * 60 + now.second)


def mute_settings():
    """What the settings section lists for the signed-in user: the tags they
    follow and the words, tags and people they muted."""
    terms = db.session.scalars(
        sa.select(MutedTerm).where(MutedTerm.user_id == current_user.id)
        .order_by(MutedTerm.value)).all()
    people = db.session.scalars(
        sa.select(User).join(UserMute, UserMute.muted_user_id == User.id)
        .where(UserMute.user_id == current_user.id)
        .order_by(User.username)).all()
    return {
        'followed': feed_tags.followed_tags(current_user),
        'words': [term for term in terms if term.kind == 'word'],
        'tags': [term for term in terms if term.kind == 'tag'],
        'users': people,
        'held': len(terms),
        'limit': feed_mutes.MUTE_LIMIT,
        'word_max': feed_mutes.MUTE_VALUE_MAX,
        'tag_max': feed_tags.TAG_MAX + 1,
    }


@bp.app_context_processor
def inject_tag_helpers():
    return {'linkify_tags': linkify_tags, 'tag_mentions': tag_mentions,
            'trending_box': trending_box, 'mute_settings': mute_settings,
            'is_muting_user': feed_mutes.is_muting_user}


def tag_name_or_404(name):
    """The stored form of the tag name in a URL: lower-case, a leading # (as
    %23) dropped. A name that cannot be a tag has no page."""
    stored = feed_tags.tag_name_of(name)
    if stored is None:
        abort(404)
    return stored


def change(action, success, failure):
    """Run `action` for a form that carries a valid CSRF token and say what
    came of it in a flashed message. A refusal of the service is the message;
    any other error is not caught."""
    if not EmptyForm().validate_on_submit():
        flash(failure)
        return
    try:
        action()
    except FeedError as error:
        flash(str(error.message))
        return
    flash(success)


def back_to(endpoint, **values):
    """Redirect to the page the form named in `next`, else to `endpoint`."""
    target = request.form.get('next')
    if target:
        return redirect(safe_next_url(target))
    return redirect(url_for(endpoint, **values))


@bp.route('/trending')
@login_required
def trending():
    entries, computed_at = trending_for(current_user)
    return render_template('trending.html', title=_('Trending'),
                           entries=entries, computed_at=computed_at)


@bp.route('/tag/<name>')
@login_required
def tag_page(name):
    name = tag_name_or_404(name)
    page = requested_page()
    posts = db.paginate(tag_posts_query(current_user, name), page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    out_of_range = last_page_redirect('main.tag_page', page, posts.total,
                                      name=name)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.tag_page', name=name, page=posts.next_num) \
        if posts.has_next else None
    prev_url = url_for('main.tag_page', name=name, page=posts.prev_num) \
        if posts.has_prev else None
    shown = unlocked_for(current_user, posts.items)
    tag = feed_tags.stored_tag(name)
    following = tag is not None \
        and feed_tags.is_following_tag(current_user, tag)
    muted = feed_mutes.find_term(current_user, 'tag', name) is not None
    return render_template('tag.html', title='#' + name, name=name,
                           following=following, muted=muted,
                           holds_mutes=not shown and holds_mutes(),
                           filtered=len(shown) < len(posts.items),
                           posts=shown, next_url=next_url,
                           prev_url=prev_url,
                           summary_url=url_for('main.tag_summary', name=name),
                           bookmarked_ids=bookmarked_ids_of(shown))


@bp.route('/tag/<name>/summary')
@login_required
def tag_summary(name):
    """The AI summary of a tag as JSON, fetched by the tag page after it has
    loaded, because making one takes 30 to 50 seconds. `text` is null when
    there is none: no key, a failed call, or too little to summarise. A user
    gets SUMMARY_PER_HOUR requests an hour; past that the answer is
    {text: null, retry_after: seconds}."""
    name = tag_name_or_404(name)
    try:
        if not usage.reserve(SUMMARY_SCOPE, current_user.id,
                             SUMMARY_PER_HOUR, 'hour'):
            return {'text': None, 'retry_after': seconds_to_next_hour()}
        summary = get_summary(name)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('The summary of a tag failed')
        summary = None
    if summary is None:
        return {'text': None, 'generated_at': None}
    return {'text': summary.text, 'generated_at': iso_z(summary.generated_at)}


@bp.route('/tag/<name>/follow', methods=['POST'])
@login_required
def tag_follow(name):
    name = tag_name_or_404(name)
    change(lambda: feed_tags.follow_tag(current_user, name),
           _('You now follow #%(name)s.', name=name),
           _('You could not follow the tag. Please try again.'))
    return back_to('main.tag_page', name=name)


@bp.route('/tag/<name>/unfollow', methods=['POST'])
@login_required
def tag_unfollow(name):
    name = tag_name_or_404(name)
    change(lambda: feed_tags.unfollow_tag(current_user, name),
           _('You no longer follow #%(name)s.', name=name),
           _('You could not unfollow the tag. Please try again.'))
    return back_to('main.tag_page', name=name)


@bp.route('/tag/<name>/mute', methods=['POST'])
@login_required
def tag_mute(name):
    name = tag_name_or_404(name)
    change(lambda: feed_mutes.add_mute(current_user, 'tag', name),
           _('You muted #%(name)s.', name=name),
           _('You could not mute the tag. Please try again.'))
    return back_to('main.tag_page', name=name)


@bp.route('/tag/<name>/unmute', methods=['POST'])
@login_required
def tag_unmute(name):
    name = tag_name_or_404(name)
    change(lambda: feed_mutes.remove_mute(current_user, 'tag', name),
           _('You unmuted #%(name)s.', name=name),
           _('You could not unmute the tag. Please try again.'))
    return back_to('main.tag_page', name=name)


@bp.route('/user/<username>/mute', methods=['POST'])
@login_required
def mute_profile(username):
    user = db.first_or_404(sa.select(User).where(User.username == username))
    change(lambda: feed_mutes.mute_user(current_user, user),
           _('You muted %(username)s.', username=user.username),
           _('You could not mute the user. Please try again.'))
    return redirect(url_for('main.user', username=user.username))


@bp.route('/user/<username>/unmute', methods=['POST'])
@login_required
def unmute_profile(username):
    user = db.first_or_404(sa.select(User).where(User.username == username))
    change(lambda: feed_mutes.unmute_user(current_user, user),
           _('You unmuted %(username)s.', username=user.username),
           _('You could not unmute the user. Please try again.'))
    return redirect(url_for('main.user', username=user.username))


def muting(kind, value, add):
    """The service call that mutes (`add`) or unmutes a word, a tag or a
    person, `kind` being 'word', 'tag' or 'user'. None for any other kind."""
    if kind == 'user':
        name = value.strip().lstrip('@')
        service = feed_mutes.mute_user if add else feed_mutes.unmute_user
        return lambda: service(current_user, name)
    if kind in feed_mutes.MUTE_KINDS:
        service = feed_mutes.add_mute if add else feed_mutes.remove_mute
        return lambda: service(current_user, kind, value)
    return None


def change_mute(add):
    kind = request.form.get('kind', '')
    value = request.form.get('value', '')
    action = muting(kind, value, add)
    if action is None:
        flash(_('Choose a word, a tag or a person.'))
    elif add:
        change(action, _('Muted.'),
               _('Your mute could not be saved. Please try again.'))
    else:
        change(action, _('Unmuted.'),
               _('Your mute could not be removed. Please try again.'))
    return redirect(url_for('main.settings'))


@bp.route('/settings/mute', methods=['POST'])
@login_required
def settings_mute():
    return change_mute(True)


@bp.route('/settings/unmute', methods=['POST'])
@login_required
def settings_unmute():
    return change_mute(False)


@bp.route('/settings/follow-tag', methods=['POST'])
@login_required
def settings_follow_tag():
    value = request.form.get('value', '')
    shown = feed_tags.tag_name_of(value) or value.strip()
    change(lambda: feed_tags.follow_tag(current_user, value),
           _('You now follow #%(name)s.', name=shown),
           _('You could not follow the tag. Please try again.'))
    return redirect(url_for('main.settings'))


@bp.route('/admin/tags')
@admin_required
def admin_tags():
    blocked = db.session.scalars(
        sa.select(Tag).where(Tag.trend_blocked_at.is_not(None))
        .order_by(Tag.name)).all()
    return render_template('admin/tags.html', title=_('Blocked tags'),
                           blocked=blocked)


@bp.route('/admin/tags/block', methods=['POST'])
@admin_required
def admin_block_tag():
    value = request.form.get('name', '')
    shown = feed_tags.tag_name_of(value) or value.strip()
    change(lambda: block_tag(current_user, value),
           _('#%(name)s is blocked from trending.', name=shown),
           _('The tag could not be blocked. Please try again.'))
    return redirect(url_for('main.admin_tags'))


@bp.route('/admin/tags/<int:tag_id>/unblock', methods=['POST'])
@admin_required
def admin_unblock_tag(tag_id):
    if not 0 < tag_id <= MAX_TAG_ID:
        abort(404)
    tag = db.get_or_404(Tag, tag_id)
    change(lambda: unblock_tag(current_user, tag),
           _('#%(name)s can trend again.', name=tag.name),
           _('The tag could not be unblocked. Please try again.'))
    return redirect(url_for('main.admin_tags'))
