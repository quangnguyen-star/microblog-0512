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
from wtforms import BooleanField, HiddenField, SelectField, StringField, \
    SubmitField, TextAreaField
from wtforms.validators import Optional
from app import db, gemini
from app.api.bookmarks import MAX_POST_ID
from app.api.translation import translate_for
from app.creator import gating
from app.feed.visibility import feed_filter
from app.main import bp
from app.main.forms import EmptyForm, normalize_newlines, strip_whitespace
from app.main.routes import admin_required, safe_next_url
from app.models import Post
from app.moderation import utcnow
from app.post_view import post_view
from app.posts_ext import PostExtError
from app.posts_ext.edits import EDIT_WINDOW, KEEP_WARNING, admin_set_warning, \
    edit_post, naive_utc, post_history
from app.posts_ext.translation import SUPPORTED_LANGUAGES
from app.posts_ext.warnings import set_content_warning

SCRIPT_KEY = 'post_ext.script_sent'
LINE_BREAKS = str.maketrans('', '', '\r\n')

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
    form only guards CSRF. `shown_warning` is the warning the form was
    rendered with, so the save can tell a field the author left alone from
    one they changed."""
    body = TextAreaField(_l('Your post'), filters=[normalize_newlines])
    content_warning = StringField(
        _l('Content warning (optional)'), filters=[strip_whitespace])
    shown_warning = HiddenField(filters=[strip_whitespace])
    submit = SubmitField(_l('Save changes'))


class LanguageSettingsForm(FlaskForm):
    """The empty choice is no preference: Translate then follows the language
    of the page. It is also what a person who never chose one is shown, so
    saving the switch alone does not pin a language for good. A request with
    no language at all is a save of the switch alone (Optional)."""
    language = SelectField(_l('Preferred language'), validators=[Optional()])
    show_cw_always = BooleanField(
        _l('Always show posts with content warnings'))
    submit = SubmitField(_l('Save'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.language.choices = [('', _('Same as the page language'))] + [
            (code, str(LANGUAGE_LABELS.get(code, code)))
            for code in SUPPORTED_LANGUAGES]


def visible_post(post_id):
    """The post as the signed-in viewer may see it, or None: an admin sees a
    hidden one, and nobody sees the announcement of an unpublished article."""
    if not 0 < post_id <= MAX_POST_ID:
        return None
    return db.session.scalar(sa.select(Post).where(
        Post.id == post_id,
        *feed_filter(current_user, strict=False, mutes=False)))


def visible_post_or_404(post_id):
    post = visible_post(post_id)
    if post is None:
        abort(404)
    return post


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
    one, a subscriber-only one the viewer cannot read, a post whose language
    is not known or is already the target, or no Gemini key to translate
    with (every click would be spent on a 503)."""
    if not getattr(viewer, 'is_authenticated', False) \
            or post.user_id == viewer.id or post.hidden or not post.language \
            or gating.locked_for(post, viewer) or not gemini.gemini_enabled():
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
    if post.sponsor_offer_id is not None:
        return _('A sponsored post cannot be edited.')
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
        formdata=None,
        language=getattr(current_user, 'preferred_language', None) or '',
        show_cw_always=bool(getattr(current_user, 'show_cw_always', False)))


@bp.route('/post/<int:post_id>/translate', methods=['POST'])
@login_required
def translate_post_text(post_id):
    """What Translate on a card calls: JSON in, JSON out. Gemini answers in
    30 to 50 seconds, so the page (static/post_ext.js) waits with a working
    state and gives up after 70."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not all(
            isinstance(data.get(key, ''), str)
            for key in ('lang', 'csrf_token')):
        return {'error': _('Your request could not be completed.')}, 400
    form = TranslateForm()
    if not form.validate_on_submit():
        if form.errors.get('csrf_token'):
            return {'error': _('Reload the page and try again.'),
                    'reload': True}, 400
        return {'error': _('Your request could not be completed.')}, 400
    post = visible_post(post_id)
    if post is None:
        return {'error': _('Post not found.')}, 404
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
    warning, and the event card and tag links that go under them. A
    subscriber-only post the viewer cannot read is a 404 here: the card shows
    nothing of it, so there is nothing to reveal."""
    post = visible_post_or_404(post_id)
    if gating.locked_for(post, current_user._get_current_object()):
        abort(404)
    shown = post_view(post, current_user)
    event = render_template('events/_event_card.html', post=post)
    tags = render_template('post/body/_tags.html', post=post, shown=shown)
    return {'body': str(shown.body), 'gif_url': shown.gif_url,
            'event_html': event.strip(), 'tags_html': tags.strip()}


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


def warning_locked(post):
    """Whether the warning on `post` is one an admin put there, which the
    author cannot change from the edit page."""
    return bool(post.content_warning) and admin_set_warning(post)


def warning_to_save(post, form):
    """The content warning to hand edit_post, decided here from the post as it
    stands now, not from what the form claims. A warning an admin put there is
    never the author's to change from this page: KEEP_WARNING, which edit_post
    leaves alone, whatever the form holds (a forged request included, and a
    blank field on a form opened before the admin added it). For a warning the
    author wrote, or none, a field that still holds the warning the form was
    rendered with (`shown_warning`) is not an edit: the warning as it stands,
    which edit_post does not check again, or None when there is none. A
    changed field is an explicit edit, a blank one removing the warning, and
    so is a form with no `shown_warning` to compare with. A browser drops the
    line breaks of a warning from a text input and keeps them in a hidden
    field, so a legacy warning of two lines comes back as `twolines` beside
    `shown_warning` `two\\r\\nlines`: that is still an untouched field."""
    if warning_locked(post):
        return KEEP_WARNING
    submitted = form.content_warning.data
    shown = form.shown_warning.data
    if 'shown_warning' not in request.form \
            or submitted not in (shown, shown.translate(LINE_BREAKS)):
        return submitted
    return post.content_warning


def render_edit_page(post, form, error=None, status=200):
    locked = form is not None and warning_locked(post)
    if locked:
        form.content_warning.data = form.shown_warning.data = \
            post.content_warning
    return render_template(
        'post_edit.html', title=_('Edit post'), post=post, form=form,
        error=error, locked_warning=locked), status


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
                      form.body.data, warning_to_save(post, form))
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
        form.content_warning.data = form.shown_warning.data = \
            post.content_warning or ''
    return render_edit_page(post, form)


@bp.route('/post/<int:post_id>/history')
@login_required
def post_history_page(post_id):
    """Every version of a post, oldest first. When the post has a content
    warning, or had one in any version, no version shows its text until the
    viewer turned the warnings off or followed the link to show them: the
    page is not a way around the card's gate, and a version stored before a
    warning was added is the text the warning hides. A subscriber-only post
    the viewer cannot read has no history to show: a 404, as post_history
    answers."""
    post = visible_post_or_404(post_id)
    try:
        versions = post_history(post, current_user._get_current_object())
    except PostExtError as error:
        abort(error.status)
    show_all = request.args.get('show') == '1' \
        or bool(current_user.show_cw_always)
    return render_template(
        'post_history.html', title=_('Post history'), post=post,
        versions=versions,
        gated=any(version.content_warning for version in versions)
        and not show_all)


@bp.route('/settings/language', methods=['POST'])
@login_required
def save_language_settings():
    form = LanguageSettingsForm()
    if form.validate_on_submit():
        if 'language' in request.form:
            current_user.preferred_language = \
                (form.language.data or '').strip() or None
        current_user.show_cw_always = form.show_cw_always.data
        db.session.commit()
        flash(_('Your settings are saved.'))
    else:
        flash(_('Your settings could not be saved. Please try again.'))
    return redirect(url_for('main.settings'))
