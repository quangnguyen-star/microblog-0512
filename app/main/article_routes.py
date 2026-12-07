"""The author pages of articles: the list, the editor, the buttons that move
an article between drafts, scheduled, published and unpublished, and the
revisions. The admin page of the domains a call to action may link to is
here too."""
from datetime import datetime, timedelta
from flask import abort, current_app, flash, redirect, render_template, \
    request, url_for
from flask_babel import _
from flask_login import current_user, login_required
import pytz
from pytz.exceptions import AmbiguousTimeError, NonExistentTimeError
import sqlalchemy as sa
from app import db
from app.api.bookmarks import MAX_POST_ID
from app.articles import ArticleError, domains, require_author, service
from app.articles.editing import save_changes
from app.articles.slugs import public_url
from app.main import bp
from app.main.article_forms import ArticleForm, CtaDomainForm
from app.main.forms import EmptyForm
from app.main.routes import admin_required
from app.models import Article, ArticleRevision
from app.moderation import utcnow
from app.pagination import last_page_redirect, requested_page

CTA_FIELDS = ('heading', 'text', 'label', 'url')
TIME_FORMAT = '%Y-%m-%d %H:%M'
DUPLICATE_WINDOW = timedelta(seconds=10)


def status_labels():
    return {
        'draft': _('Draft'),
        'scheduled': _('Scheduled'),
        'published': _('Published'),
        'unpublished': _('Unpublished'),
    }


def author_of_request():
    return current_user._get_current_object()


def author_zone():
    """The time zone the signed-in author types and reads times in."""
    return pytz.timezone(current_user.effective_timezone())


def local_time(value):
    """`value`, a naive UTC datetime, as the signed-in author reads it: the
    date and the time in their zone, and the zone's offset from UTC then."""
    moment = pytz.utc.localize(value).astimezone(author_zone())
    minutes = int(moment.utcoffset().total_seconds() // 60)
    hours, minutes_past = divmod(abs(minutes), 60)
    return '%s UTC%s%02d:%02d' % (
        moment.strftime(TIME_FORMAT), '-' if minutes < 0 else '+', hours,
        minutes_past)


def own_article(article_id):
    """The article of the signed-in author, or the 404 for an unknown id,
    an id no row can have and someone else's article."""
    if not 0 < article_id <= MAX_POST_ID:
        abort(404)
    article = db.session.get(Article, article_id)
    try:
        require_author(current_user, article)
    except ArticleError as error:
        abort(error.status)
    return article


def edit_url(article):
    return url_for('main.article_edit', article_id=article.id)


def revision_count(article):
    return db.session.scalar(
        sa.select(sa.func.count()).select_from(ArticleRevision)
        .where(ArticleRevision.article_id == article.id))


def initial_values(article):
    values = {
        'title': article.title,
        'body_md': article.body_md,
        'tags': ', '.join(service.tag_names_of(article)),
        'gif_url': article.cover_gif_url or '',
        'slug': article.slug,
    }
    for name in CTA_FIELDS:
        values['cta_' + name] = getattr(article, 'cta_' + name) or ''
    return values


def submitted_cta(form):
    """The call to action typed in the form, None when its four fields are
    all empty, which takes the call to action off the article."""
    cta = {name: (form['cta_' + name].data or '').strip()
           for name in CTA_FIELDS}
    return cta if any(cta.values()) else None


def submitted_fields(form):
    return {
        'title': form.title.data,
        'body_md': form.body_md.data,
        'tags': form.tags.data,
        'cover_gif_url': form.gif_url.data or None,
        'cta': submitted_cta(form),
    }


def recent_duplicate(author, fields):
    """The draft `author` saved in the last DUPLICATE_WINDOW with every field
    in `fields` (title, text, tags, cover and call to action), None when
    there is none. A form sent twice, by a double click, saves one draft; one
    that differs in any field is a new draft. Values the service would
    refuse are not looked up, so that its refusal is the answer."""
    try:
        title = service.clean_title(fields['title'])
        body_md = service.clean_body(fields['body_md'])
        tags = set(service.clean_tags(fields['tags']))
        cover = service.clean_cover(fields['cover_gif_url'])
        cta = service.clean_cta(fields['cta'])
    except ArticleError:
        return None
    candidates = db.session.scalars(
        sa.select(Article)
        .where(Article.author_id == author.id, Article.status == 'draft',
               Article.title == title, Article.body_md == body_md,
               Article.created_at >= utcnow() - DUPLICATE_WINDOW)
        .order_by(Article.id.desc())).all()
    for draft in candidates:
        if (draft.cover_gif_url == cover
                and service.current_cta(draft) == cta
                and set(service.tag_names_of(draft)) == tags):
            return draft
    return None


@bp.route('/articles')
@login_required
def articles():
    page = requested_page()
    rows = db.paginate(
        sa.select(Article).where(Article.author_id == current_user.id)
        .order_by(Article.updated_at.desc(), Article.id.desc()),
        page=page, per_page=current_app.config['POSTS_PER_PAGE'],
        error_out=False)
    out_of_range = last_page_redirect('main.articles', page, rows.total)
    if out_of_range:
        return out_of_range
    next_url = url_for('main.articles', page=rows.next_num) \
        if rows.has_next else None
    prev_url = url_for('main.articles', page=rows.prev_num) \
        if rows.has_prev else None
    return render_template(
        'articles/index.html', title=_('Articles'), articles=rows.items,
        status_labels=status_labels(), local_time=local_time,
        can_manage_domains=current_user.is_admin, next_url=next_url,
        prev_url=prev_url, newer_label=_('Newer articles'),
        older_label=_('Older articles'))


@bp.route('/articles/new', methods=['GET', 'POST'])
@login_required
def article_new():
    return handle_article_form(None)


@bp.route('/articles/<int:article_id>/edit', methods=['GET', 'POST'])
@login_required
def article_edit(article_id):
    return handle_article_form(own_article(article_id))


def handle_article_form(article):
    """The form of a new article (`article` is None) or of one the signed-in
    author wrote. A refusal of the service shows the form again with what was
    typed."""
    editing = article is not None
    show_saved = editing and request.method == 'GET'
    form = ArticleForm(data=initial_values(article) if show_saved else None,
                       with_slug=editing)
    error = None
    if request.method == 'POST':
        if not form.validate_on_submit():
            error = _('The form could not be saved. Please try again.')
        else:
            author = author_of_request()
            try:
                if editing:
                    slug = (form.slug.data or '').strip() or service.UNCHANGED
                    save_changes(author, article, slug=slug,
                                 **submitted_fields(form))
                else:
                    fields = submitted_fields(form)
                    article = recent_duplicate(author, fields) \
                        or service.create_article(author, **fields)
            except ArticleError as failure:
                if failure.status == 404:
                    abort(404)
                error = str(failure.message)
            else:
                flash(_('Article saved.') if editing else _('Draft saved.'))
                return redirect(edit_url(article))
    return render_template(
        'articles/form.html',
        title=_('Edit article') if editing else _('New article'),
        form=form, article=article, error=error,
        state_form=EmptyForm(formdata=None), status_labels=status_labels(),
        local_time=local_time, zone_name=author_zone().zone,
        public_address=public_url(article.slug) if editing else None,
        revision_count=revision_count(article) if editing else 0,
        form_url=edit_url(article) if editing else url_for('main.article_new'),
        cancel_url=url_for('main.articles'))


def parse_when(value, zone):
    """A datetime from what the schedule form sent (a datetime-local value,
    which is a time in `zone`, the author's), None when it is missing or not
    one. The service reads a time without an offset as UTC, so it is
    converted here. A time that the clocks skip on the way into summer time
    is a 400 that says so, and one they show twice on the way out is the
    first of the two."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if when.tzinfo is not None:
        return when
    try:
        try:
            local = zone.localize(when, is_dst=None)
        except AmbiguousTimeError:
            local = zone.localize(when, is_dst=True)
        return local.astimezone(pytz.utc).replace(tzinfo=None)
    except NonExistentTimeError:
        raise ArticleError(400, _(
            '%(time)s does not exist in %(zone)s: the clocks skip it when '
            'they go forward. Pick a time before or after it.',
            time=when.strftime(TIME_FORMAT), zone=zone.zone)) from None
    except OverflowError:
        return None


def act(article_id, perform, done, leave=None):
    """Run one POST action of the editor and answer it.

    `perform(author, article)` is a service call. A refusal that is not a 404
    is flashed on the page `leave` names, the editor by default, so a button
    that is no longer right is never a 500.
    """
    article = own_article(article_id)
    page_url = edit_url(article)
    if not EmptyForm().validate_on_submit():
        flash(_('Your request could not be completed. Please try again.'),
              'danger')
        return redirect(page_url)
    try:
        perform(author_of_request(), article)
    except ArticleError as error:
        if error.status == 404:
            abort(404)
        flash(str(error.message), 'danger')
        return redirect(page_url)
    flash(done)
    return redirect(leave or page_url)


@bp.route('/articles/<int:article_id>/schedule', methods=['POST'])
@login_required
def article_schedule(article_id):
    return act(
        article_id,
        lambda author, article: service.schedule_article(
            author, article,
            parse_when(request.form.get('publish_at'), author_zone())),
        _('Article scheduled.'))


@bp.route('/articles/<int:article_id>/draft', methods=['POST'])
@login_required
def article_draft(article_id):
    return act(article_id, service.unschedule_article,
               _('Article taken back to a draft.'))


@bp.route('/articles/<int:article_id>/publish', methods=['POST'])
@login_required
def article_publish(article_id):
    return act(article_id, service.publish_article, _('Article published.'))


@bp.route('/articles/<int:article_id>/unpublish', methods=['POST'])
@login_required
def article_unpublish(article_id):
    return act(article_id, service.unpublish_article,
               _('Article unpublished.'))


def delete_confirmed(author, article):
    """Delete `article` once the confirmation page sent its answer."""
    if request.form.get('confirm') != 'yes':
        raise ArticleError(400, _(
            'To delete an article, use Delete article and confirm on the '
            'page that opens.'))
    service.delete_article(author, article)


@bp.route('/articles/<int:article_id>/delete', methods=['GET', 'POST'])
@login_required
def article_delete(article_id):
    """GET asks whether to delete a draft or an unpublished article for good,
    and the POST of that page deletes it. A POST that does not carry the
    answer deletes nothing."""
    if request.method == 'POST':
        return act(article_id, delete_confirmed, _('Article deleted.'),
                   leave=url_for('main.articles'))
    article = own_article(article_id)
    if article.status not in service.DELETABLE:
        flash(_('A %(status)s article cannot be deleted. Take it back to a '
                'draft or unpublish it first.', status=article.status),
              'danger')
        return redirect(edit_url(article))
    return render_template(
        'articles/delete.html', title=_('Delete article'), article=article,
        form=EmptyForm(formdata=None))


@bp.route('/articles/<int:article_id>/revisions')
@login_required
def article_revisions(article_id):
    article = own_article(article_id)
    revisions = service.list_revisions(author_of_request(), article)
    return render_template(
        'articles/revisions.html', title=_('Revisions'), article=article,
        rows=[{'revision': revision,
               'cta': service.revision_dict(revision)['cta']}
              for revision in revisions],
        local_time=local_time)


@bp.route('/admin/cta-domains', methods=['GET', 'POST'])
@admin_required
def cta_domains():
    form = CtaDomainForm()
    error = None
    if request.method == 'POST':
        if not form.validate_on_submit():
            error = _('The form could not be saved. Please try again.')
        else:
            try:
                domain = domains.add_domain(author_of_request(),
                                            form.domain.data)
            except ArticleError as failure:
                error = str(failure.message)
            else:
                flash(_('%(domain)s was added.', domain=domain.domain))
                return redirect(url_for('main.cta_domains'))
    return render_template(
        'articles/domains.html', title=_('Call to action domains'),
        form=form, error=error, rows=domains.list_domains(),
        remove_form=EmptyForm(formdata=None))


@bp.route('/admin/cta-domains/<domain>/remove', methods=['POST'])
@admin_required
def cta_domain_remove(domain):
    if not EmptyForm().validate_on_submit():
        flash(_('Your request could not be completed. Please try again.'),
              'danger')
        return redirect(url_for('main.cta_domains'))
    try:
        removed = domains.remove_domain(author_of_request(), domain)
    except ArticleError as error:
        if error.status == 404:
            flash(str(error.message), 'danger')
            return redirect(url_for('main.cta_domains'))
        abort(error.status)
    flash(_('%(domain)s was removed.', domain=removed))
    return redirect(url_for('main.cta_domains'))
