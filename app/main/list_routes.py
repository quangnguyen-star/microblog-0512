"""The pages of lists of accounts: /lists with the Lists tab, the forms, the
members page and /l/<slug>.

The pages call the services in app/lists, which check every value and raise
ListError. A list that the viewer may not see, and a change to somebody else's
list, is a 404 page; a refused value is said on the page it came from. Nothing
here is reachable without signing in.
"""
from flask import Response, abort, current_app, flash, redirect, \
    render_template, request, url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
from werkzeug.exceptions import RequestEntityTooLarge
from app import db
from app.lists import ListError, csvio, members, share, suggest
from app.lists import collections as collection_service
from app.lists import lists as list_service
from app.lists.timeline import followed_posts_query, list_posts_query
from app.errors.handlers import handles_oversize
from app.main import bp
from app.main.forms import EmptyForm
from app.main.list_forms import AddMemberForm, ImportForm, ListForm
from app.main.routes import bookmarked_ids_of, safe_next_url
from app.models import Collection, User
from app.pagination import MAX_PAGE, last_page_redirect, requested_page

VIEWS = ('updates', 'mine', 'following')
UPDATED_COLLECTIONS = 10
MEMBER_PREVIEW = 20
LISTS_PAGE = 'lists_page'
COLLECTIONS_PAGE = 'collections_page'
REJECT_LABELS = {
    'unknown': _l('No account has this handle.'),
    'blocked': _l("This account can't be added to your list."),
    'left': _l('This account left the list and cannot be added again.'),
    'full': _l('The list is full.'),
}


def flash_back(error, back_url):
    """Say a refusal of a service on the page the user came from."""
    flash(str(error.message), 'danger')
    return redirect(back_url)


def refuse_form(error, template, **context):
    """Show the form again with the refusal of a service. A 403 or 404 is an
    error page: the list or collection is not the user's to change."""
    if error.status in (400, 409, 429):
        return render_template(template, error=str(error.message),
                               **context), error.status
    abort(error.status)


def say_expired_session(form):
    """Tell the person whose form came back because its CSRF token was
    refused (the page was open too long). The form is shown again with a new
    token, so without this the text returns and nothing says why it was not
    saved."""
    if form.errors.get('csrf_token'):
        flash(_('Your session expired. Please try again.'))


def valid_post(failure, back_url):
    """None when the posted form carries a valid CSRF token, else the
    redirect that says `failure`."""
    if EmptyForm().validate_on_submit():
        return None
    flash(failure)
    return redirect(back_url)


def paginate_param(query, param):
    """The page of `query` that the request asks for in `param`, the last one
    when it asks past the end. A page with two lists to page keeps one
    parameter for each."""
    page = min(max(request.args.get(param, 1, type=int), 1), MAX_PAGE)
    per_page = current_app.config['POSTS_PER_PAGE']
    result = db.paginate(query, page=page, per_page=per_page, error_out=False)
    if page > 1 and not result.items and result.total:
        result = db.paginate(query, page=result.pages, per_page=per_page,
                             error_out=False)
    return result


def page_links(result, param, **keep):
    """The (previous, next) links of a page of /lists?view=following."""
    prev_url = url_for('main.lists', view='following', **keep,
                       **{param: result.prev_num}) if result.has_prev else None
    next_url = url_for('main.lists', view='following', **keep,
                       **{param: result.next_num}) if result.has_next else None
    return prev_url, next_url


def owned_list_or_404(list_id):
    try:
        return list_service.get_owned_list(list_id, current_user)
    except ListError as error:
        abort(error.status)


def show_updates():
    page = requested_page()
    posts = db.paginate(followed_posts_query(current_user), page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    out_of_range = last_page_redirect('main.lists', page, posts.total,
                                      view='updates')
    if out_of_range:
        return out_of_range
    next_url = url_for('main.lists', view='updates', page=posts.next_num) \
        if posts.has_next else None
    prev_url = url_for('main.lists', view='updates', page=posts.prev_num) \
        if posts.has_prev else None
    updated = db.session.scalars(
        collection_service.followed_collections_query(current_user)
        .order_by(None)
        .order_by(Collection.updated_at.desc(), Collection.id.desc())
        .limit(UPDATED_COLLECTIONS)).all()
    return render_template(
        'lists/index.html', title=_('Lists'), view='updates', form=EmptyForm(),
        posts=posts.items, next_url=next_url, prev_url=prev_url,
        updated_collections=collection_service.collection_dicts(
            updated, current_user),
        bookmarked_ids=bookmarked_ids_of(posts.items))


def show_mine():
    my_lists = db.session.scalars(
        list_service.lists_query(current_user)).all()
    my_collections = db.session.scalars(
        collection_service.collections_query(current_user)).all()
    return render_template(
        'lists/index.html', title=_('Lists'), view='mine', form=EmptyForm(),
        my_lists=list_service.list_dicts(my_lists, current_user),
        my_collections=collection_service.collection_dicts(
            my_collections, current_user),
        list_limit=list_service.LIST_LIMIT,
        collection_limit=collection_service.COLLECTION_LIMIT)


def show_following():
    followed_lists = paginate_param(
        share.followed_lists_query(current_user), LISTS_PAGE)
    followed_collections = paginate_param(
        collection_service.followed_collections_query(current_user),
        COLLECTIONS_PAGE)
    keep_collections = {COLLECTIONS_PAGE: followed_collections.page} \
        if followed_collections.page > 1 else {}
    keep_lists = {LISTS_PAGE: followed_lists.page} \
        if followed_lists.page > 1 else {}
    lists_prev, lists_next = page_links(followed_lists, LISTS_PAGE,
                                        **keep_collections)
    collections_prev, collections_next = page_links(
        followed_collections, COLLECTIONS_PAGE, **keep_lists)
    return render_template(
        'lists/index.html', title=_('Lists'), view='following',
        form=EmptyForm(),
        followed_lists=list_service.list_dicts(
            followed_lists.items, current_user),
        followed_collections=collection_service.collection_dicts(
            followed_collections.items, current_user),
        lists_prev=lists_prev, lists_next=lists_next,
        collections_prev=collections_prev,
        collections_next=collections_next)


@bp.route('/lists')
@login_required
def lists():
    view = request.args.get('view')
    if view == 'mine':
        return show_mine()
    if view == 'following':
        return show_following()
    return show_updates()


@bp.route('/lists/new', methods=['GET', 'POST'])
@login_required
def new_list():
    form = ListForm()
    context = {'title': _('New list'), 'kind': 'list', 'form': form,
               'name_max': list_service.NAME_MAX,
               'description_max': list_service.DESCRIPTION_MAX,
               'cancel_url': url_for('main.lists', view='mine')}
    if form.validate_on_submit():
        try:
            created = list_service.create_list(
                current_user, form.name.data, form.description.data,
                form.is_public.data)
        except ListError as error:
            return refuse_form(error, 'lists/form.html', **context)
        flash(_('Your list was created.'))
        return redirect(url_for('main.show_list', slug=created.slug))
    say_expired_session(form)
    return render_template('lists/form.html', **context)


@bp.route('/lists/<int:list_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_list(list_id):
    user_list = owned_list_or_404(list_id)
    form = ListForm(obj=user_list)
    context = {'title': _('Edit list'), 'kind': 'list', 'form': form,
               'name_max': list_service.NAME_MAX,
               'description_max': list_service.DESCRIPTION_MAX,
               'target': user_list, 'form_id': user_list.id,
               'delete_url': url_for('main.delete_list', list_id=list_id),
               'delete_form': EmptyForm(),
               'cancel_url': url_for('main.show_list', slug=user_list.slug)}
    if form.validate_on_submit():
        try:
            list_service.update_list(
                user_list, current_user, name=form.name.data,
                description=form.description.data,
                is_public=form.is_public.data)
        except ListError as error:
            return refuse_form(error, 'lists/form.html', **context)
        flash(_('Your list was saved.'))
        return redirect(url_for('main.show_list', slug=user_list.slug))
    say_expired_session(form)
    return render_template('lists/form.html', **context)


@bp.route('/lists/<int:list_id>/delete', methods=['POST'])
@login_required
def delete_list(list_id):
    user_list = owned_list_or_404(list_id)
    back = url_for('main.edit_list', list_id=list_id)
    refused = valid_post(_('The list could not be deleted. Please try '
                           'again.'), back)
    if refused:
        return refused
    list_service.delete_list(user_list, current_user)
    flash(_('Your list was deleted.'))
    return redirect(url_for('main.lists', view='mine'))


@bp.route('/l/<slug>')
@login_required
def show_list(slug):
    try:
        data = share.list_page(slug, current_user)
    except ListError as error:
        abort(error.status)
    page = requested_page()
    posts = db.paginate(list_posts_query(data.user_list, current_user),
                        page=page,
                        per_page=current_app.config['POSTS_PER_PAGE'],
                        error_out=False)
    out_of_range = last_page_redirect('main.show_list', page, posts.total,
                                      slug=slug)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.show_list', slug=slug, page=posts.next_num) \
        if posts.has_next else None
    prev_url = url_for('main.show_list', slug=slug, page=posts.prev_num) \
        if posts.has_prev else None
    preview = db.session.scalars(
        members.members_query(data.user_list).limit(MEMBER_PREVIEW)).all()
    return render_template(
        'lists/show.html', title=data.user_list.name, data=data,
        user_list=data.user_list, form=EmptyForm(), posts=posts.items,
        next_url=next_url, prev_url=prev_url, member_preview=preview,
        bookmarked_ids=bookmarked_ids_of(posts.items))


@bp.route('/lists/<int:list_id>/follow', methods=['POST'])
@login_required
def follow_list_page(list_id):
    try:
        user_list = list_service.get_list(list_id, current_user)
    except ListError as error:
        abort(error.status)
    back = url_for('main.show_list', slug=user_list.slug)
    refused = valid_post(_('The follow could not be saved. Please try '
                           'again.'), back)
    if refused:
        return refused
    try:
        share.follow_list(current_user, user_list)
    except ListError as error:
        return flash_back(error, back)
    flash(_('You follow this list.'))
    return redirect(back)


@bp.route('/lists/<int:list_id>/unfollow', methods=['POST'])
@login_required
def unfollow_list_page(list_id):
    try:
        user_list = share.get_list_to_unfollow(list_id, current_user)
    except ListError as error:
        abort(error.status)
    back = url_for('main.show_list', slug=user_list.slug) \
        if list_service.is_shown(user_list, current_user) \
        else url_for('main.lists', view='following')
    target = request.form.get('next')
    if target:
        back = safe_next_url(target)
    refused = valid_post(_('The follow could not be removed. Please try '
                           'again.'), back)
    if refused:
        return refused
    share.unfollow_list(current_user, user_list)
    flash(_('You no longer follow this list.'))
    return redirect(back)


@bp.route('/lists/<int:list_id>/copy', methods=['POST'])
@login_required
def copy_list_page(list_id):
    try:
        source = list_service.get_list(list_id, current_user)
    except ListError as error:
        abort(error.status)
    back = url_for('main.show_list', slug=source.slug)
    refused = valid_post(_('The list could not be copied. Please try '
                           'again.'), back)
    if refused:
        return refused
    try:
        copy = share.copy_list(current_user, source)
    except ListError as error:
        return flash_back(error, back)
    flash(_('The list was copied into a new private list of yours.'))
    return redirect(url_for('main.show_list', slug=copy.slug))


def render_members(user_list, **extra):
    """The members page of `user_list`: who is on it, the forms to add,
    import and export, and the account suggestions (the fallback unless
    `extra` brings the answer to a request for them)."""
    page = requested_page()
    accounts = db.paginate(members.members_query(user_list), page=page,
                           per_page=current_app.config['POSTS_PER_PAGE'],
                           error_out=False)
    here = 'main.manage_members'
    out_of_range = last_page_redirect(here, page, accounts.total,
                                      list_id=user_list.id)
    if out_of_range:
        return out_of_range
    next_url = url_for(here, list_id=user_list.id, page=accounts.next_num) \
        if accounts.has_next else None
    prev_url = url_for(here, list_id=user_list.id, page=accounts.prev_num) \
        if accounts.has_prev else None
    suggestions = extra.pop('suggestions', None) \
        or suggest.overview(user_list, current_user)
    return render_template(
        'lists/members.html', title=_('Members of %(name)s',
                                      name=user_list.name),
        user_list=user_list, accounts=accounts.items, total=accounts.total,
        next_url=next_url, prev_url=prev_url, form=EmptyForm(),
        add_form=AddMemberForm(), import_form=ImportForm(),
        suggestions=suggestions, unavailable_message=suggest.UNAVAILABLE,
        reject_labels=REJECT_LABELS, member_limit=list_service.MEMBER_LIMIT,
        import_limit=csvio.IMPORT_LIMIT, **extra)


@bp.route('/lists/<int:list_id>/members')
@login_required
def manage_members(list_id):
    return render_members(owned_list_or_404(list_id))


@bp.route('/lists/<int:list_id>/members/add', methods=['POST'])
@login_required
def add_list_member(list_id):
    user_list = owned_list_or_404(list_id)
    back = url_for('main.manage_members', list_id=list_id)
    form = AddMemberForm()
    if not form.validate_on_submit():
        flash(_('The account could not be added. Please try again.'))
        return redirect(back)
    try:
        row, created = members.add_member(user_list, current_user,
                                          form.username.data)
    except ListError as error:
        return flash_back(error, back)
    username = db.session.get(User, row.user_id).username
    if created:
        flash(_('%(username)s was added to the list.', username=username))
    else:
        flash(_('%(username)s is on the list already.', username=username))
    return redirect(back)


@bp.route('/lists/<int:list_id>/members/<int:user_id>/remove',
          methods=['POST'])
@login_required
def remove_list_member(list_id, user_id):
    user_list = owned_list_or_404(list_id)
    back = url_for('main.manage_members', list_id=list_id)
    refused = valid_post(_('The account could not be removed. Please try '
                           'again.'), back)
    if refused:
        return refused
    try:
        members.remove_member(user_list, current_user, user_id)
    except ListError as error:
        return flash_back(error, back)
    flash(_('The account was taken off the list.'))
    return redirect(back)


@bp.route('/lists/<int:list_id>/suggestions', methods=['POST'])
@login_required
def suggest_list_accounts(list_id):
    user_list = owned_list_or_404(list_id)
    back = url_for('main.manage_members', list_id=list_id)
    refused = valid_post(_('The suggestions could not be asked for. Please '
                           'try again.'), back)
    if refused:
        return refused
    try:
        answer = suggest.suggest(user_list, current_user)
    except ListError as error:
        return flash_back(error, back)
    return render_members(user_list, suggestions=answer)


@bp.route('/lists/<int:list_id>/import', methods=['POST'])
@handles_oversize
@login_required
def import_list_page(list_id):
    user_list = owned_list_or_404(list_id)
    back = url_for('main.manage_members', list_id=list_id)
    try:
        form = ImportForm()
    except RequestEntityTooLarge:
        # The request is over MAX_CONTENT_LENGTH, so nothing in it was read.
        return flash_back(csvio.too_large(), back)
    if not form.validate_on_submit():
        flash(_('The file could not be read. Please try again.'))
        return redirect(back)
    upload = form.file.data
    if upload:
        # one byte past the limit is enough for the import to refuse it
        text = upload.read(csvio.CSV_MAX_CHARS + 1)
    else:
        text = form.csv.data or ''
    if not text.strip():
        flash(_('Choose a CSV file or paste the handles to import.'))
        return redirect(back)
    try:
        result = csvio.import_csv(user_list, current_user, text)
    except ListError as error:
        return flash_back(error, back)
    return render_members(user_list, import_result=result)


@bp.route('/lists/<int:list_id>/export')
@login_required
def export_list_csv(list_id):
    user_list = owned_list_or_404(list_id)
    text = csvio.export_csv(user_list, current_user)
    return Response(text, mimetype='text/csv', headers={
        'Content-Disposition':
            'attachment; filename="%s.csv"' % user_list.slug})
