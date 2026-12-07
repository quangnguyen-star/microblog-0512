from flask import request
from flask_login import current_user
from flask_wtf import FlaskForm
from flask_wtf.file import FileField
from wtforms import HiddenField, StringField, SubmitField, TextAreaField
from wtforms.validators import (
    ValidationError, DataRequired, Length, Optional)
from wtforms.fields import SelectField
import sqlalchemy as sa
from flask_babel import _, lazy_gettext as _l
from app import db
from app.events.posts import event_choices
from app.events.service import linkable_events
from app.gifs import is_giphy_url
from app.messaging.rules import BODY_MAX, PRIVACY_CHOICES
from app.models import Tier, User
from app.moderation.rules import REASON_LABELS, REPORT_REASONS
from app.roles import is_creator


def strip_whitespace(value):
    return value.strip() if isinstance(value, str) else value


def normalize_newlines(value):
    # A browser counts a line break as one character in maxlength but submits
    # it as two, so the note would be over the limit for the service.
    return value.replace('\r\n', '\n') if isinstance(value, str) else value


PRIVACY_LABELS = {
    'follow_back': _l('Everyone I follow back'),
    'nobody': _l('Nobody'),
}


class EditProfileForm(FlaskForm):
    username = StringField(_l('Username'), validators=[DataRequired()],
                           filters=[strip_whitespace])
    about_me = TextAreaField(_l('About me'),
                             validators=[Length(min=0, max=140)])
    country = SelectField(_l('Country'))
    message_privacy = SelectField(
        _l('Who can message me'),
        choices=[(value, PRIVACY_LABELS[value]) for value in PRIVACY_CHOICES])
    submit = SubmitField(_l('Submit'))

    def __init__(self, original_username, *args, countries=None,
                 saved_country=None, saved_privacy=None, **kwargs):
        # A submission without a country or privacy field keeps the saved one.
        kwargs.setdefault('country', saved_country or '')
        kwargs.setdefault('message_privacy',
                          saved_privacy or 'follow_back')
        super().__init__(*args, **kwargs)
        self.original_username = original_username
        if countries is None:
            del self.country
        else:
            choices = [('', '')] + list(countries)
            if saved_country and saved_country not in dict(countries):
                choices.insert(1, (saved_country, saved_country))
            self.country.choices = choices

    def validate_username(self, username):
        if username.data != self.original_username:
            user = db.session.scalar(sa.select(User).where(
                sa.func.lower(User.username) == sa.func.lower(username.data),
                User.username != self.original_username))
            if user is not None:
                raise ValidationError(_('Please use a different username.'))


class EmptyForm(FlaskForm):
    submit = SubmitField('Submit')


def event_choice(value):
    """The id of the chosen event, None for no event. A value that is not a
    whole number is kept as it came, so validate_event_id refuses it with the
    form's own message."""
    if value is None or value == '':
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def tier_choice(value):
    """The id of the chosen tier, None for everyone. It follows the same rule
    as event_choice, so a bad value reaches validate_required_tier_id."""
    return event_choice(value)


def own_tiers(user):
    """The tiers `user` can limit a post to, in their order."""
    return list(db.session.scalars(
        sa.select(Tier).where(Tier.creator_id == user.id).order_by(
            Tier.position, Tier.id)))


def tier_choices(tiers):
    """The options of the post box tier select: everyone first, then each
    tier by name."""
    return [('', _('Everyone'))] + [(tier.id, tier.name) for tier in tiers]


class PostForm(FlaskForm):
    post = TextAreaField(_l('Say something'), validators=[
        DataRequired(), Length(min=1, max=140)])
    content_warning = StringField(
        _l('Content warning (optional)'),
        validators=[Optional(), Length(max=60)], filters=[strip_whitespace])
    gif_url = HiddenField()
    event_id = SelectField(_l('Link an event (optional)'), coerce=event_choice,
                           validate_choice=False)
    required_tier_id = SelectField(
        _l('Who can read it (optional)'), coerce=tier_choice,
        validate_choice=False)
    submit = SubmitField(_l('Submit'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        events = linkable_events(current_user) \
            if current_user.is_authenticated else []
        self.event_id.choices = event_choices(events)
        self.linkable_event_ids = {event.id for event in events}
        tiers = own_tiers(current_user) if is_creator(current_user) else []
        self.required_tier_id.choices = tier_choices(tiers)
        self.own_tier_ids = {tier.id for tier in tiers}

    def validate_gif_url(self, gif_url):
        if gif_url.data and not is_giphy_url(gif_url.data):
            raise ValidationError(
                _('That GIF cannot be used. Choose one from the GIF picker.'))

    def validate_event_id(self, event_id):
        if event_id.data is not None \
                and event_id.data not in self.linkable_event_ids:
            raise ValidationError(
                _('That event cannot be linked. Choose one from the list.'))

    def validate_required_tier_id(self, required_tier_id):
        if required_tier_id.data is not None \
                and required_tier_id.data not in self.own_tier_ids:
            raise ValidationError(
                _('That tier cannot be used. Choose one from the list.'))


class SearchForm(FlaskForm):
    q = StringField(_l('Search'), validators=[DataRequired()])

    def __init__(self, *args, **kwargs):
        if 'formdata' not in kwargs:
            kwargs['formdata'] = request.args
        if 'meta' not in kwargs:
            kwargs['meta'] = {'csrf': False}
        super(SearchForm, self).__init__(*args, **kwargs)


class DirectMessageForm(FlaskForm):
    # Whether the message is empty or too long, and whether the image is a
    # real one, is decided by send_message and process_upload, which answer
    # with the message the page shows, so the form only guards the CSRF token
    # and the GIF URL.
    body = TextAreaField(_l('Message'), filters=[normalize_newlines],
                         render_kw={'maxlength': BODY_MAX, 'rows': 3})
    gif_url = HiddenField()
    image = FileField(_l('Image (JPEG or PNG)'),
                      render_kw={'accept': 'image/jpeg,image/png'})

    def validate_gif_url(self, gif_url):
        if gif_url.data and not is_giphy_url(gif_url.data):
            raise ValidationError(_('Choose a GIF from GIPHY.'))


class ReportForm(FlaskForm):
    # The reason and the note are checked by report_post, which answers with
    # the message the page flashes, so the form only guards the CSRF token.
    reason = SelectField(
        _l('Reason'), validate_choice=False,
        choices=[(reason, REASON_LABELS[reason])
                 for reason in REPORT_REASONS])
    note = TextAreaField(_l('Note (optional)'),
                         filters=[normalize_newlines])
    submit = SubmitField(_l('Send report'))


class AppealForm(FlaskForm):
    note = TextAreaField(_l('Appeal note'), filters=[normalize_newlines])
    submit = SubmitField(_l('Appeal removal'))
