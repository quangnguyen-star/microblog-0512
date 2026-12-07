from flask_babel import lazy_gettext as _l
from flask_wtf import FlaskForm
from wtforms import SelectField, StringField
from wtforms.widgets import DateTimeLocalInput


class RoomForm(FlaskForm):
    # The room service checks every value and answers with the message the
    # page shows, so the fields only carry what was typed (and the CSRF
    # token). The title has no maxlength on purpose: a title that is too long
    # must reach the service, which says how long it can be.
    title = StringField(_l('Title'))
    tags = StringField(_l('Tags (up to 3, separated by commas)'))
    audience = SelectField(
        _l('Who can join'), validate_choice=False,
        choices=[('public', _l('Everyone')),
                 ('followers', _l('My followers only'))])
    starts_at = StringField(_l('Start time (UTC, up to 14 days ahead)'),
                            widget=DateTimeLocalInput())
