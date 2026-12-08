from datetime import datetime, timedelta, timezone
from functools import wraps
from flask import render_template, flash, redirect, url_for, request, g, \
    current_app, has_request_context, abort
from flask_login import current_user, login_required
from flask_babel import _, get_locale
import sqlalchemy as sa
import sqlalchemy.orm as so
from langdetect import detect, LangDetectException
from app import db
from app.analytics import hooks as analytics_hooks
from app.countries import country_name, flag_emoji, get_countries
from app.feed.listing import listed_for
from app.feed.timelines import explore_query, home_query, with_authors
from app.main.forms import AppealForm, EditProfileForm, EmptyForm, PostForm, \
    SearchForm
from app.messaging.blocks import is_blocking
from app.models import User, Post, Notification
from app.moderation.author import MODERATED_STATUSES, moderation_views
from app.pagination import CountlessPage, requested_page, last_page_redirect
from app.translate import translate
from app.main import bp


# How stale last_seen may get before a request writes it again. The profile
# shows it to the minute, and a write on every request would take the user's
# row lock and expire the loaded user on each page.
LAST_SEEN_INTERVAL = timedelta(seconds=60)


def last_seen_is_stale(last_seen, now):
    """Whether `last_seen`, a naive UTC time as the database keeps it or an
    aware one, is a missing value, in the future or at least
    LAST_SEEN_INTERVAL before `now`."""
    if last_seen is None:
        return True
    age = now - last_seen.replace(tzinfo=timezone.utc)
    return not timedelta(0) <= age < LAST_SEEN_INTERVAL


@bp.before_app_request
def before_request():
    if current_user.is_authenticated:
        now = datetime.now(timezone.utc)
        if last_seen_is_stale(current_user.last_seen, now):
            current_user.last_seen = now
            db.session.commit()
        g.search_form = SearchForm()
    g.locale = str(get_locale())


@bp.app_context_processor
def inject_bookmark_form():
    if not has_request_context():
        return {}
    # These forms only carry a CSRF token into the page. Binding them to the
    # request would read the body, which raises again on every access when
    # the request is over MAX_CONTENT_LENGTH, so an error page for such a
    # request could never render.
    return {'bookmark_form': EmptyForm(formdata=None),
            'admin_form': EmptyForm(formdata=None)}


@bp.app_context_processor
def inject_country_helpers():
    return {'country_name': country_name, 'flag_emoji': flag_emoji}


def bookmarked_ids_of(posts):
    return current_user.bookmarked_post_ids(post.id for post in posts)


def safe_next_url(target):
    if target and target.isprintable() and target.startswith('/') \
            and not target.startswith('//') and '\\' not in target:
        return target
    return url_for('main.index')


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not current_user.is_admin:
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def get_visible_post_or_404(post_id):
    return db.first_or_404(sa.select(Post).where(
        Post.id == post_id, Post.visible_to(current_user)))


def posting_block_message(user):
    if not user.is_posting_blocked():
        return None
    return _('You cannot post until %(until)s UTC.',
             until=user.posting_blocked_until.strftime('%Y-%m-%d %H:%M'))


def commit_bookmark_change():
    try:
        db.session.commit()
    except sa.exc.IntegrityError:
        db.session.rollback()


def create_post_from_form(form):
    """Save the post a validated PostForm describes and return it."""
    try:
        language = detect(form.post.data)
    except LangDetectException:
        language = ''
    post = Post(body=form.post.data, author=current_user,
                language=language, gif_url=form.gif_url.data or None,
                event_id=form.event_id.data,
                required_tier_id=form.required_tier_id.data,
                content_warning=form.content_warning.data or None)
    db.session.add(post)
    db.session.commit()
    return post


def home_posts_page(page):
    """One page of the posts the home feed shows the current user, with their
    authors loaded in one query. The feed is not counted for it (see
    CountlessPage)."""
    return CountlessPage(
        with_authors(home_query(current_user)), page,
        current_app.config['POSTS_PER_PAGE'])


@bp.route('/', methods=['GET', 'POST'])
@bp.route('/index', methods=['GET', 'POST'])
@login_required
def index():
    blocked_message = posting_block_message(current_user)
    if blocked_message and request.method == 'POST':
        flash(blocked_message)
        return redirect(url_for('main.index'))
    form = None if blocked_message else PostForm()
    if form is not None and form.validate_on_submit():
        create_post_from_form(form)
        flash(_('Your post is now live!'))
        return redirect(url_for('main.index'))
    page = requested_page()
    posts = home_posts_page(page)
    out_of_range = posts.past_the_end and last_page_redirect(
        'main.index', page, posts.total)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.index', page=posts.next_num) \
        if posts.has_next else None
    prev_url = url_for('main.index', page=posts.prev_num) \
        if posts.has_prev else None
    return render_template('index.html', title=_('Home'), form=form,
                           posts=posts.items, next_url=next_url,
                           prev_url=prev_url,
                           posting_blocked=blocked_message,
                           bookmarked_ids=bookmarked_ids_of(posts.items))


@bp.route('/explore')
@login_required
def explore():
    page = requested_page()
    # The explore timeline is every post the site has, so it is paged without
    # counting them all, and each page loads its authors and events in one
    # query apiece rather than one per post.
    posts = CountlessPage(
        explore_query(current_user).options(
            so.selectinload(Post.author), so.selectinload(Post.event)),
        page, current_app.config['POSTS_PER_PAGE'])
    out_of_range = posts.past_the_end and last_page_redirect(
        'main.explore', page, posts.total)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.explore', page=posts.next_num) \
        if posts.has_next else None
    prev_url = url_for('main.explore', page=posts.prev_num) \
        if posts.has_prev else None
    return render_template('index.html', title=_('Explore'),
                           posts=posts.items, next_url=next_url,
                           prev_url=prev_url,
                           bookmarked_ids=bookmarked_ids_of(posts.items))


@bp.route('/user/<username>')
@login_required
def user(username):
    user = db.first_or_404(sa.select(User).where(User.username == username))
    page = requested_page()
    own_profile = user.id == current_user.id
    shown = Post.visible_to(current_user)
    if own_profile:
        # An author still sees the posts that are hidden pending review or
        # removed, labelled; nobody else does, and a post an admin hid by hand
        # stays out of it.
        shown = sa.or_(shown,
                       Post.moderation_status.in_(MODERATED_STATUSES))
    query = user.posts.select().where(shown).order_by(Post.timestamp.desc())
    posts = db.paginate(query, page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    out_of_range = last_page_redirect('main.user', page, posts.total,
                                      username=user.username)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.user', username=user.username,
                       page=posts.next_num) if posts.has_next else None
    prev_url = url_for('main.user', username=user.username,
                       page=posts.prev_num) if posts.has_prev else None
    form = EmptyForm()
    moderation = moderation_views(posts.items) if own_profile else {}
    # The Message button follows the follow rule alone; a block or a privacy
    # setting refuses the click with the generic 403 page, so neither shows.
    mutual_follow = not own_profile and current_user.is_following(user) \
        and user.is_following(current_user)
    viewer_blocks = not own_profile and is_blocking(current_user, user)
    analytics_hooks.profile_opened(user, current_user)
    return render_template('user.html', user=user, posts=posts.items,
                           next_url=next_url, prev_url=prev_url, form=form,
                           mutual_follow=mutual_follow,
                           viewer_blocks=viewer_blocks,
                           moderation=moderation,
                           appeal_form=AppealForm() if moderation else None,
                           bookmarked_ids=bookmarked_ids_of(posts.items))


@bp.route('/user/<username>/popup')
@login_required
def user_popup(username):
    user = db.first_or_404(sa.select(User).where(User.username == username))
    form = EmptyForm()
    return render_template('user_popup.html', user=user, form=form)


@bp.route('/edit_profile', methods=['GET', 'POST'])
@login_required
def edit_profile():
    countries = get_countries()
    form = EditProfileForm(current_user.username, countries=countries,
                           saved_country=current_user.country,
                           saved_privacy=current_user.message_privacy)
    if form.validate_on_submit():
        current_user.username = form.username.data
        current_user.about_me = form.about_me.data
        if countries is not None:
            current_user.country = form.country.data or None
        current_user.message_privacy = form.message_privacy.data
        db.session.commit()
        flash(_('Your changes have been saved.'))
        return redirect(url_for('main.edit_profile'))
    elif request.method == 'GET':
        form.username.data = current_user.username
        form.about_me.data = current_user.about_me
    return render_template('edit_profile.html', title=_('Edit Profile'),
                           form=form, countries_unavailable=countries is None)


@bp.route('/follow/<username>', methods=['POST'])
@login_required
def follow(username):
    form = EmptyForm()
    if form.validate_on_submit():
        user = db.session.scalar(
            sa.select(User).where(User.username == username))
        if user is None:
            flash(_('User %(username)s not found.', username=username))
            return redirect(url_for('main.index'))
        if user == current_user:
            flash(_('You cannot follow yourself!'))
            return redirect(url_for('main.user', username=username))
        current_user.follow(user)
        db.session.commit()
        flash(_('You are following %(username)s!', username=username))
        return redirect(url_for('main.user', username=username))
    else:
        return redirect(url_for('main.index'))


@bp.route('/unfollow/<username>', methods=['POST'])
@login_required
def unfollow(username):
    form = EmptyForm()
    if form.validate_on_submit():
        user = db.session.scalar(
            sa.select(User).where(User.username == username))
        if user is None:
            flash(_('User %(username)s not found.', username=username))
            return redirect(url_for('main.index'))
        if user == current_user:
            flash(_('You cannot unfollow yourself!'))
            return redirect(url_for('main.user', username=username))
        current_user.unfollow(user)
        db.session.commit()
        flash(_('You are not following %(username)s.', username=username))
        return redirect(url_for('main.user', username=username))
    else:
        return redirect(url_for('main.index'))


@bp.route('/bookmarks')
@login_required
def bookmarks():
    page = requested_page()
    posts = db.paginate(
        current_user.bookmarked_posts(include_hidden=current_user.is_admin),
        page=page, per_page=current_app.config['POSTS_PER_PAGE'],
        error_out=False)
    out_of_range = last_page_redirect('main.bookmarks', page, posts.total)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.bookmarks', page=posts.next_num) \
        if posts.has_next else None
    prev_url = url_for('main.bookmarks', page=posts.prev_num) \
        if posts.has_prev else None
    return render_template('bookmarks.html', title=_('Bookmarks'),
                           posts=posts.items, next_url=next_url,
                           prev_url=prev_url,
                           bookmarked_ids=bookmarked_ids_of(posts.items))


@bp.route('/bookmark/<int:post_id>', methods=['POST'])
@login_required
def bookmark(post_id):
    form = EmptyForm()
    if form.validate_on_submit():
        post = get_visible_post_or_404(post_id)
        current_user.add_bookmark(post)
        commit_bookmark_change()
    else:
        flash(_('Your bookmark could not be saved. Please try again.'))
    return redirect(safe_next_url(request.form.get('next'))
                    + '#post{}'.format(post_id))


@bp.route('/unbookmark/<int:post_id>', methods=['POST'])
@login_required
def unbookmark(post_id):
    form = EmptyForm()
    if form.validate_on_submit():
        post = get_visible_post_or_404(post_id)
        current_user.remove_bookmark(post)
        commit_bookmark_change()
    else:
        flash(_('Your bookmark could not be removed. Please try again.'))
    return redirect(safe_next_url(request.form.get('next'))
                    + '#post{}'.format(post_id))


def set_post_hidden(post_id, hidden):
    form = EmptyForm()
    if form.validate_on_submit():
        post = db.get_or_404(Post, post_id)
        if not hidden and post.moderation_status in MODERATED_STATUSES:
            flash(_('This post is under moderation and cannot be unhidden.'))
        else:
            post.hidden = hidden
            db.session.commit()
    else:
        flash(_('The post could not be updated. Please try again.'))
    return redirect(safe_next_url(request.form.get('next'))
                    + '#post{}'.format(post_id))


@bp.route('/post/<int:post_id>/hide', methods=['POST'])
@admin_required
def hide_post(post_id):
    return set_post_hidden(post_id, True)


@bp.route('/post/<int:post_id>/unhide', methods=['POST'])
@admin_required
def unhide_post(post_id):
    return set_post_hidden(post_id, False)


@bp.route('/user/<username>/make_admin', methods=['POST'])
@admin_required
def make_admin(username):
    form = EmptyForm()
    if form.validate_on_submit():
        user = db.first_or_404(
            sa.select(User).where(User.username == username))
        user.is_admin = True
        db.session.commit()
        flash(_('%(username)s is now an admin.', username=user.username))
    else:
        flash(_('The user could not be made an admin. Please try again.'))
    next_url = request.form.get('next')
    if next_url:
        return redirect(safe_next_url(next_url))
    return redirect(url_for('main.user', username=username))


@bp.route('/translate', methods=['POST'])
@login_required
def translate_text():
    data = request.get_json()
    return {'text': translate(data['text'],
                              data['source_language'],
                              data['dest_language'])}


@bp.route('/search')
@login_required
def search():
    q = request.args.get('q', '')
    if not q.strip():
        return render_template('search.html', title=_('Search'), posts=[],
                               next_url=None, prev_url=None,
                               bookmarked_ids=set())
    page = requested_page()
    per_page = current_app.config['POSTS_PER_PAGE']
    posts, total = Post.search(q, page, per_page,
                               include_hidden=current_user.is_admin,
                               viewer=current_user)
    out_of_range = last_page_redirect('main.search', page, total, q=q)
    if out_of_range:
        return out_of_range
    posts = listed_for(current_user, posts)
    # The index already left out the posts the viewer may not read, so
    # `total` counts only what they may see; listed_for drops what is hidden
    # or muted for them after the ranking, so a page it emptied would offer
    # older posts next to "No results found".
    next_url = url_for('main.search', q=q, page=page + 1) \
        if posts and total > page * per_page else None
    prev_url = url_for('main.search', q=q, page=page - 1) \
        if page > 1 else None
    return render_template('search.html', title=_('Search'), posts=posts,
                           next_url=next_url, prev_url=prev_url,
                           bookmarked_ids=bookmarked_ids_of(posts))


@bp.route('/send_message/<recipient>', methods=['GET', 'POST'])
@login_required
def send_message(recipient):
    return redirect(url_for('main.user', username=recipient))


@bp.route('/export_posts')
@login_required
def export_posts():
    if current_user.get_task_in_progress('export_posts'):
        flash(_('An export task is currently in progress'))
    else:
        current_user.launch_task('export_posts', _('Exporting posts...'))
        db.session.commit()
    return redirect(url_for('main.user', username=current_user.username))


@bp.route('/notifications')
@login_required
def notifications():
    since = request.args.get('since', 0.0, type=float)
    query = current_user.notifications.select().where(
        Notification.timestamp > since).order_by(Notification.timestamp.asc())
    notifications = db.session.scalars(query)
    return [{
        'name': n.name,
        'data': n.get_data(),
        'timestamp': n.timestamp
    } for n in notifications]


@bp.route('/health', methods=['GET'], provide_automatic_options=False)
def health():
    try:
        db.session.execute(sa.text('SELECT 1'))
    except sa.exc.SQLAlchemyError:
        db.session.rollback()
        return ({'status': 'error', 'app': 'up', 'database': 'down'}, 503,
                {'Cache-Control': 'no-store'})
    return ({'status': 'ok', 'app': 'up', 'database': 'up'}, 200,
            {'Cache-Control': 'no-store'})
