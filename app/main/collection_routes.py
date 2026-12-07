"""The pages of collections of saved posts: the forms and /c/<slug>, with the
owner's controls to fill and order a collection.

The order of a collection is changed three ways, all through
app.lists.order.set_order: the move buttons (a form each, so they work
without a script), and static/collection_order.js, which sends the order a
drag ends in to the session-authed JSON route PUT /collections/<id>/order.
That route is the page's own: the REST API of the same name takes a bearer
token, which a signed-in browser does not have.
"""
from flask import Response, abort, current_app, flash, redirect, \
    render_template, request, url_for
from flask_babel import _
from flask_login import current_user, login_required
from flask_wtf.csrf import validate_csrf
import sqlalchemy as sa
import sqlalchemy.orm as so
from wtforms import ValidationError
from app import db
from app.creator import gating
from app.lists import ListError, order
from app.lists import collections as collection_service
from app.lists.lists import is_id
from app.main import bp
from app.main.forms import EmptyForm
from app.main.list_forms import AddPostForm, CollectionForm
from app.main.list_routes import flash_back, refuse_form, \
    say_expired_session, valid_post
from app.main.routes import bookmarked_ids_of, safe_next_url
from app.models import Bookmark, CollectionItem, Post
from app.pagination import last_page_redirect, requested_page
from app.post_view import post_view

SAVED_CHOICES = 50
DIRECTIONS = {'up': -1, 'down': 1}


def owned_collection_or_404(collection_id):
    try:
        return collection_service.get_owned_collection(
            collection_id, current_user)
    except ListError as error:
        abort(error.status)


def refuse_collection_form(error, **context):
    """refuse_form for the collection form. A cover the service refused is
    taken off the form, as the message form does with a rejected GIF: the
    picker would show it as the chosen GIF."""
    form = context['form']
    if error.status == 400:
        try:
            collection_service.clean_cover(form.gif_url.data)
        except ListError:
            form.gif_url.data = ''
    return refuse_form(error, 'lists/form.html', **context)


def form_context(form, **extra):
    return {'kind': 'collection', 'form': form,
            'name_max': collection_service.NAME_MAX,
            'description_max': collection_service.DESCRIPTION_MAX,
            'cancel_url': url_for('main.lists', view='mine'), **extra}


@bp.route('/collections/new', methods=['GET', 'POST'])
@login_required
def new_collection():
    form = CollectionForm()
    context = form_context(form, title=_('New collection'))
    if form.validate_on_submit():
        try:
            created = collection_service.create_collection(
                current_user, form.name.data, form.description.data,
                form.gif_url.data, form.is_public.data)
        except ListError as error:
            return refuse_collection_form(error, **context)
        flash(_('Your collection was created.'))
        return redirect(url_for('main.show_collection', slug=created.slug))
    say_expired_session(form)
    return render_template('lists/form.html', **context)


@bp.route('/collections/<int:collection_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_collection(collection_id):
    collection = owned_collection_or_404(collection_id)
    form = CollectionForm(obj=collection)
    if request.method != 'POST':
        form.gif_url.data = collection.cover_gif_url or ''
    context = form_context(
        form, title=_('Edit collection'), target=collection,
        form_id=collection.id,
        delete_url=url_for('main.delete_collection_page',
                           collection_id=collection_id),
        delete_form=EmptyForm(),
        cancel_url=url_for('main.show_collection', slug=collection.slug))
    if form.validate_on_submit():
        try:
            collection_service.update_collection(
                collection, current_user, name=form.name.data,
                description=form.description.data,
                cover_gif_url=form.gif_url.data,
                is_public=form.is_public.data)
        except ListError as error:
            return refuse_collection_form(error, **context)
        flash(_('Your collection was saved.'))
        return redirect(url_for('main.show_collection', slug=collection.slug))
    say_expired_session(form)
    return render_template('lists/form.html', **context)


@bp.route('/collections/<int:collection_id>/delete', methods=['POST'])
@login_required
def delete_collection_page(collection_id):
    collection = owned_collection_or_404(collection_id)
    back = url_for('main.edit_collection', collection_id=collection_id)
    refused = valid_post(_('The collection could not be deleted. Please '
                           'try again.'), back)
    if refused:
        return refused
    collection_service.delete_collection(collection, current_user)
    flash(_('Your collection was deleted.'))
    return redirect(url_for('main.lists', view='mine'))


def saved_posts_to_add(collection):
    """The posts the owner has saved and can read that are not in the
    collection yet, the latest saved first, at most SAVED_CHOICES. A post
    locked to them is left out in the query, so that it cannot use up one of
    the choices: it cannot be added."""
    in_collection = sa.select(CollectionItem.post_id).where(
        CollectionItem.collection_id == collection.id)
    posts = db.session.scalars(
        sa.select(Post).join(Bookmark, Bookmark.post_id == Post.id)
        .options(so.joinedload(Post.author))
        .where(Bookmark.user_id == current_user.id,
               *collection_service.readable(current_user),
               gating.readable_condition(current_user.id),
               Post.id.not_in(in_collection))
        .order_by(Bookmark.timestamp.desc(), Bookmark.post_id.desc())
        .limit(SAVED_CHOICES))
    return list(posts)


def item_rows(collection, items):
    """One dict for each row of `items` as the viewer reads it, the lazy
    message made into text. `item_id` is the row's own id, which every row has
    whoever the viewer is, and `post` the Post behind a row the viewer may
    read, for the post card."""
    data = collection_service.item_dicts(collection, items, current_user)
    shown = {row['post_id'] for row in data if row['available']}
    posts = {post.id: post for post in db.session.scalars(
        sa.select(Post).options(so.joinedload(Post.author))
        .where(Post.id.in_(shown)))} if shown else {}
    rows = []
    for item, row in zip(items, data):
        row = dict(row, item_id=item.id, post=posts.get(row['post_id']))
        if row['message'] is not None:
            row['message'] = str(row['message'])
        rows.append(row)
    return rows


@bp.route('/c/<slug>')
@login_required
def show_collection(slug):
    try:
        collection = collection_service.get_collection_by_slug(
            slug, current_user)
    except ListError as error:
        abort(error.status)
    is_owner = collection.owner_id == current_user.id
    page = requested_page()
    items = db.paginate(collection_service.items_query(collection),
                        page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    out_of_range = last_page_redirect('main.show_collection', page,
                                      items.total, slug=slug)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.show_collection', slug=slug,
                       page=items.next_num) if items.has_next else None
    prev_url = url_for('main.show_collection', slug=slug,
                       page=items.prev_num) if items.has_prev else None
    rows = item_rows(collection, items.items)
    shown_posts = [row['post'] for row in rows if row['post'] is not None]
    add_form = AddPostForm()
    saved = saved_posts_to_add(collection) if is_owner else []
    add_form.post_id.choices = [
        (str(post.id), '%s: %s' % (
            post.author.username, post_view(post, current_user).body))
        for post in saved]
    all_ids = list(db.session.scalars(
        collection_service.items_query(collection).with_only_columns(
            CollectionItem.post_id))) if is_owner else []
    data = collection_service.collection_dict(collection, current_user)
    return render_template(
        'lists/collection.html', title=collection.name,
        collection=collection, data=data, is_owner=is_owner,
        rows=rows, posts=shown_posts, form=EmptyForm(), add_form=add_form,
        saved_count=len(saved), all_ids=all_ids,
        offset=(items.page - 1) * items.per_page, total=items.total,
        next_url=next_url, prev_url=prev_url,
        bookmarked_ids=bookmarked_ids_of(shown_posts))


def follow_change(collection_id, change, success, failure):
    try:
        collection = collection_service.get_collection(
            collection_id, current_user)
    except ListError as error:
        abort(error.status)
    back = safe_next_url(request.form.get('next')) \
        if request.form.get('next') \
        else url_for('main.show_collection', slug=collection.slug)
    refused = valid_post(failure, back)
    if refused:
        return refused
    try:
        change(current_user, collection)
    except ListError as error:
        return flash_back(error, back)
    flash(success)
    return redirect(back)


@bp.route('/collections/<int:collection_id>/follow', methods=['POST'])
@login_required
def follow_collection_page(collection_id):
    return follow_change(
        collection_id, collection_service.follow_collection,
        _('You follow this collection.'),
        _('The follow could not be saved. Please try again.'))


@bp.route('/collections/<int:collection_id>/unfollow', methods=['POST'])
@login_required
def unfollow_collection_page(collection_id):
    return follow_change(
        collection_id, collection_service.unfollow_collection,
        _('You no longer follow this collection.'),
        _('The follow could not be removed. Please try again.'))


@bp.route('/collections/<int:collection_id>/posts/add', methods=['POST'])
@login_required
def add_collection_post_page(collection_id):
    collection = owned_collection_or_404(collection_id)
    back = url_for('main.show_collection', slug=collection.slug)
    form = AddPostForm()
    if not form.validate_on_submit():
        flash(_('The post could not be added. Please try again.'))
        return redirect(back)
    try:
        post_id = int(form.post_id.data)
    except (TypeError, ValueError):
        flash(_('Choose one of your saved posts.'))
        return redirect(back)
    try:
        _item, created = collection_service.add_post(
            collection, current_user, post_id)
    except ListError as error:
        return flash_back(error, back)
    flash(_('The post was added to the collection.') if created
          else _('The post is in the collection already.'))
    return redirect(back)


@bp.route('/collections/<int:collection_id>/posts/<int:post_id>/remove',
          methods=['POST'])
@login_required
def remove_collection_post_page(collection_id, post_id):
    collection = owned_collection_or_404(collection_id)
    back = safe_next_url(request.form.get('next')) \
        if request.form.get('next') \
        else url_for('main.show_collection', slug=collection.slug)
    refused = valid_post(_('The post could not be taken out. Please try '
                           'again.'), back)
    if refused:
        return refused
    try:
        collection_service.remove_post(collection, current_user, post_id)
    except ListError as error:
        return flash_back(error, back)
    flash(_('The post was taken out of the collection.'))
    return redirect(back)


def moved(post_ids, post_id, direction):
    """`post_ids` with `post_id` one place earlier (direction -1) or later
    (1), None when it is not among them or already at that end."""
    if post_id not in post_ids:
        return None
    here = post_ids.index(post_id)
    there = here + direction
    if not 0 <= there < len(post_ids):
        return None
    post_ids = list(post_ids)
    post_ids[here], post_ids[there] = post_ids[there], post_ids[here]
    return post_ids


@bp.route('/collections/<int:collection_id>/posts/<int:post_id>/move',
          methods=['POST'])
@login_required
def move_collection_post(collection_id, post_id):
    collection = owned_collection_or_404(collection_id)
    back = safe_next_url(request.form.get('next')) \
        if request.form.get('next') \
        else url_for('main.show_collection', slug=collection.slug)
    refused = valid_post(_('The post could not be moved. Please try '
                           'again.'), back)
    if refused:
        return refused
    direction = DIRECTIONS.get(request.form.get('direction'))
    if direction is None or not is_id(post_id):
        abort(400)
    post_ids = list(db.session.scalars(
        collection_service.items_query(collection).with_only_columns(
            CollectionItem.post_id)))
    if post_id not in post_ids:
        abort(404)
    new_order = moved(post_ids, post_id, direction)
    if new_order is not None:
        try:
            order.set_order(collection, current_user, new_order)
        except ListError as error:
            return flash_back(error, back)
    return redirect(back)


def has_valid_csrf_header():
    """Whether the request carries the page's CSRF token in X-CSRFToken. A
    form's own check does not cover a JSON body."""
    if not current_app.config.get('WTF_CSRF_ENABLED', True):
        return True
    try:
        validate_csrf(request.headers.get('X-CSRFToken'))
    except ValidationError:
        return False
    return True


@bp.route('/collections/<int:collection_id>/order', methods=['PUT'])
@login_required
def put_collection_order(collection_id):
    """Store the order a drag ended in. The body is {"post_ids": [...]}, every
    post of the collection once, exactly what the REST API takes."""
    if not has_valid_csrf_header():
        return {'error': str(_('The order could not be saved. Reload the '
                               'page and try again.'))}, 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {'error': str(_('The body must be a JSON object.'))}, 400
    try:
        collection = collection_service.get_owned_collection(
            collection_id, current_user)
        order.set_order(collection, current_user, data.get('post_ids'))
    except ListError as error:
        return {'error': str(error.message)}, error.status
    return {'post_ids': data['post_ids']}


@bp.route('/collections/<int:collection_id>/export')
@login_required
def export_collection_csv(collection_id):
    collection = owned_collection_or_404(collection_id)
    text = collection_service.export_csv(collection, current_user)
    return Response(text, mimetype='text/csv', headers={
        'Content-Disposition':
            'attachment; filename="%s.csv"' % collection.slug})
