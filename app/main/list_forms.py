"""The forms of the list and collection pages. The services check every value
and answer with the message the page shows, so the fields only carry what was
typed (and the CSRF token). The cover GIF of a collection is gif_url, the name
the GIF picker looks for."""
from flask_babel import lazy_gettext as _l
from flask_wtf import FlaskForm
from flask_wtf.file import FileField
from wtforms import BooleanField, HiddenField, SelectField, StringField, \
    TextAreaField
from app.main.forms import normalize_newlines


class ListForm(FlaskForm):
    name = StringField(_l('Name'))
    description = TextAreaField(_l('Description (optional)'),
                                filters=[normalize_newlines])
    is_public = BooleanField(_l('Public'))


class CollectionForm(ListForm):
    gif_url = HiddenField()


class AddMemberForm(FlaskForm):
    username = StringField(_l('Handle'))


class ImportForm(FlaskForm):
    file = FileField(_l('CSV file'))
    csv = TextAreaField(_l('Or paste the handles, one per line'))


class AddPostForm(FlaskForm):
    # The choices are the user's saved posts, set by the page; the service
    # refuses a post that is not one of them.
    post_id = SelectField(_l('Saved post'), validate_choice=False)
