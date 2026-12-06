"""The web side of translation, content warnings and post edits: the Translate
call a post card makes, the reveal of a warned post, the admin's warning
controls, the edit and history pages, and the language settings.

The services of app.posts_ext decide everything; a route reads the request,
calls one, and shows what came back. A 403 or 404 from a service is an error
page, the way report_post answers them, and anything else is a message the
person can act on.
"""
import sqlalchemy as sa
from flask import abort, flash, g, redirect, render_template, request, \
    url_for
from flask_babel import _, lazy_gettext as _l
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from markupsafe import Markup
from wtforms import BooleanField, SelectField, StringField, SubmitField, \
    TextAreaField
from app import db
from app.api.bookmarks import MAX_POST_ID
from app.api.translation import ensure_readable, translate_for
from app.feed.visibility import feed_filter
from app.main import bp
from app.main.forms import EmptyForm, normalize_newlines, strip_whitespace
from app.main.routes import admin_required, safe_next_url
from app.models import Post
from app.moderation import utcnow
from app.post_view import post_view
from app.posts_ext import PostExtError
from app.posts_ext.edits import EDIT_WINDOW, edit_post, naive_utc, \
    post_history
from app.posts_ext.translation import SUPPORTED_LANGUAGES
from app.posts_ext.warnings import set_content_warning

SCRIPT_KEY = 'post_ext.script_sent'

LANGUAGE_LABELS = {
    'en': _l('English'),
    'vi': _l('Vietnamese'),
    'es': _l('Spanish'),
    'fr': _l('French'),
    'ja': _l('Japanese'),
}


class TranslateForm(FlaskForm):
    """The JSON body of a Translate click: the language, and the CSRF token
    the card carries."""
    lang = StringField()


class EditPostForm(FlaskForm):
    """No length validators on purpose: edit_post owns the messages, the
    form only guards CSRF."""
    body = TextAreaField(_l('Your post'), filters=[normalize_newlines])
    content_warning = StringField(
        _l('Content warning (optional)'), filters=[strip_whitespace])
    submit = SubmitField(_l('Save changes'))


class LanguageSettingsForm(FlaskForm):
    language = SelectField(_l('Preferred language'))
    show_cw_always = BooleanField(
        _l('Always show posts with content warnings'))
    submit = SubmitField(_l('Save'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.language.choices = [
            (code, str(LANGUAGE_LABELS[code])) for code in SUPPORTED_LANGUAGES]


def visible_post_or_404(post_id):
    """The post as the signed-in viewer may see it: an admin sees a hidden
    one, and nobody sees the announcement of an unpublished article."""
    if not 0 < post_id <= MAX_POST_ID:
        abort(404)
    return db.first_or_404(sa.select(Post).where(
        Post.id == post_id,
        *feed_filter(current_user, strict=False, mutes=False)))


def target_language(user):
    """The language Translate turns a post into for `user`: their preferred
    language, else the language of the page when it is one of the five, else
    English."""
    preferred = getattr(user, 'preferred_language', None)
    if preferred in SUPPORTED_LANGUAGES:
        return preferred
    locale = g.get('locale')
    return locale if locale in SUPPORTED_LANGUAGES else 'en'


@bp.app_template_global('warning_hides')
def warning_hides(post, viewer):
    """Whether a card leaves out the text and GIF of `post` until the viewer
    asks for them: the post has a content warning, and the viewer has not
    turned the warnings off."""
    return bool(post.content_warning) \
        and not getattr(viewer, 'show_cw_always', False)


@bp.app_template_global('translate_target')
def translate_target(post, viewer):
    """The language to offer to translate `post` into for `viewer`, or None
    when there is nothing to offer: a visitor, the viewer's own post, a hidden
    one, a post whose language is not known or is already the target."""
    if not getattr(viewer, 'is_authenticated', False) \
            or post.user_id == viewer.id or post.hidden or not post.language:
        return None
    target = target_language(viewer)
    return None if post.language == target else target


def edit_refusal(post):
    """Why the author can no longer edit `post`, or None: the checks
    edit_post makes, so the page can say so before a form is filled in."""
    if post.hidden or post.moderation_status == 'removed':
        return _('This post can no longer be edited.')
    if post.article_id is not None:
        return _('Edit the article instead.')
    if utcnow() > naive_utc(post.timestamp) + EDIT_WINDOW:
        return _('A post can only be edited within 30 minutes.')
    return None


@bp.app_template_global('post_editable')
def post_editable(post, viewer):
    """Whether to offer `viewer` the Edit link of `post`."""
    return getattr(viewer, 'is_authenticated', False) \
        and post.user_id == viewer.id and edit_refusal(post) is None


@bp.app_template_global('post_ext_script')
def post_ext_script():
    """The script tag of the translate and reveal buttons, once per request:
    every card that has one calls this, and a page lists many cards."""
    if request.environ.get(SCRIPT_KEY):
        return ''
    request.environ[SCRIPT_KEY] = True
    return Markup('<script src="%s" defer></script>') % url_for(
        'static', filename='post_ext.js')


@bp.app_template_global('language_settings_form')
def language_settings_form():
    return LanguageSettingsForm(
        formdata=None, language=target_language(current_user),
        show_cw_always=bool(getattr(current_user, 'show_cw_always', False)))


@bp.route('/post/<int:post_id>/translate', methods=['POST'])
@login_required
def translate_post_text(post_id):
    """What Translate on a card calls: JSON in, JSON out. Gemini answers in
    30 to 50 seconds, so the page (static/post_ext.js) waits with a working
    state and gives up after 70."""
    form = TranslateForm()
    if not form.validate_on_submit():
        return {'error': _('Your request could not be completed.')}, 400
    post = visible_post_or_404(post_id)
    lang = form.lang.data
    try:
        translation = translate_for(
            current_user._get_current_object(), post, lang)
    except PostExtError as error:
        return {'error': str(error.message)}, error.status
    return {'text': translation.text, 'cached': translation.cached,
            'lang': lang}


@bp.route('/posts/<int:post_id>/reveal')
@login_required
def reveal_post(post_id):
    """The text and GIF of a post a card left out because of its content
    warning, and the tag links that go under them."""
    post = visible_post_or_404(post_id)
    shown = post_view(post, current_user)
    tags = render_template('post/body/_tags.html', post=post, shown=shown)
    return {'body': str(shown.body), 'gif_url': shown.gif_url,
            'tags_html': tags.strip()}


def change_warning(post_id, text, done):
    """Set the content warning of a post to `text`, or remove it when `text`
    is None, and go back to the page the control was on."""
    form = EmptyForm()
    post = visible_post_or_404(post_id)
    if form.validate_on_submit():
        try:
            set_content_warning(
                current_user._get_current_object(), post, text)
        except PostExtError as error:
            if error.status in (403, 404):
                abort(error.status)
            flash(str(error.message), 'danger')
        else:
            flash(done)
    else:
        flash(_('Your change could not be saved. Please try again.'))
    return redirect(safe_next_url(request.form.get('next'))
                    + '#post{}'.format(post_id))


@bp.route('/post/<int:post_id>/warning', methods=['POST'])
@admin_required
def add_content_warning(post_id):
    text = request.form.get('warning', '')
    if not text.strip():
        flash(_('Write a content warning first.'), 'danger')
        return redirect(safe_next_url(request.form.get('next'))
                        + '#post{}'.format(post_id))
    return change_warning(post_id, text, _('Content warning added.'))


@bp.route('/post/<int:post_id>/warning/remove', methods=['POST'])
@admin_required
def remove_content_warning(post_id):
    return change_warning(post_id, None, _('Content warning removed.'))


def render_edit_page(post, form, error=None, status=200):
    return render_template(
        'post_edit.html', title=_('Edit post'), post=post, form=form,
        error=error), status


@bp.route('/post/<int:post_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_post_page(post_id):
    post = visible_post_or_404(post_id)
    if post.user_id != current_user.id:
        abort(403)
    form = EditPostForm()
    refusal = edit_refusal(post)
    if refusal is not None:
        return render_edit_page(post, None, refusal, 409)
    if form.validate_on_submit():
        try:
            edit_post(current_user._get_current_object(), post,
                      form.body.data, form.content_warning.data)
        except PostExtError as error:
            if error.status in (403, 404):
                abort(error.status)
            if error.status == 409:
                return render_edit_page(post, None, str(error.message), 409)
            return render_edit_page(post, form, str(error.message),
                                    error.status)
        flash(_('Your post was updated.'))
        return redirect(url_for('main.post_permalink', post_id=post_id))
    if request.method == 'GET':
        form.body.data = post.body
        form.content_warning.data = post.content_warning or ''
    return render_edit_page(post, form)


@bp.route('/post/<int:post_id>/history')
@login_required
def post_history_page(post_id):
    """Every version of a post, oldest first. A version with a content
    warning shows its text only to a viewer who turned the warnings off or
    followed the link to show them: the page is not a way around the card's
    gate."""
    post = visible_post_or_404(post_id)
    try:
        ensure_readable(current_user._get_current_object(), post)
        versions = post_history(post)
    except PostExtError as error:
        abort(error.status)
    show_all = request.args.get('show') == '1' \
        or bool(current_user.show_cw_always)
    return render_template(
        'post_history.html', title=_('Post history'), post=post,
        versions=versions, show_all=show_all,
        has_hidden=any(version.content_warning for version in versions)
        and not show_all)


@bp.route('/settings/language', methods=['POST'])
@login_required
def save_language_settings():
    form = LanguageSettingsForm()
    if form.validate_on_submit():
        current_user.preferred_language = form.language.data
        current_user.show_cw_always = form.show_cw_always.data
        db.session.commit()
        flash(_('Your settings are saved.'))
    else:
        flash(_('Your settings could not be saved. Please try again.'))
    return redirect(url_for('main.settings'))
