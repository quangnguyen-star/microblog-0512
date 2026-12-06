from flask_babel import lazy_gettext as _l
from flask_wtf import FlaskForm
from wtforms import SelectField, StringField, TextAreaField
from wtforms.widgets import DateInput, NumberInput, TimeInput
from app.main.forms import normalize_newlines


class EventForm(FlaskForm):
    # The event service checks every value and answers with the message the
    # page shows, so the fields only carry what was typed (and the CSRF token).
    title = StringField(_l('Title'))
    description = TextAreaField(_l('Description'),
                                filters=[normalize_newlines])
    date = StringField(_l('Date'), widget=DateInput())
    start_time = StringField(_l('Start time'), widget=TimeInput())
    end_time = StringField(_l('End time (optional)'), widget=TimeInput())
    place = StringField(_l('Place'))
    country = SelectField(_l('Country'), validate_choice=False)
    capacity = StringField(_l('Capacity (optional)'),
                           widget=NumberInput(min=1))
    cohosts = StringField(_l('Co-hosts (optional)'))

    def __init__(self, *args, countries=None, saved_country=None,
                 show_cohosts=True, **kwargs):
        data = dict(kwargs.pop('data', None) or {})
        data.setdefault('country', '')
        super().__init__(*args, data=data, **kwargs)
        if countries is None:
            del self.country
        else:
            choices = [('', _l('Choose a country'))] + list(countries)
            if saved_country and saved_country not in dict(countries):
                choices.insert(1, (saved_country, saved_country))
            self.country.choices = choices
        if not show_cohosts:
            del self.cohosts
