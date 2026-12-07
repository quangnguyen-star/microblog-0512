from flask_babel import lazy_gettext as _l
from flask_wtf import FlaskForm
from wtforms import HiddenField, StringField, TextAreaField
from app.main.forms import normalize_newlines


class ArticleForm(FlaskForm):
    # The article service checks every value and answers with the message the
    # page shows, so the fields only carry what was typed (and the CSRF
    # token). The cover GIF is gif_url, the name the GIF picker looks for.
    title = StringField(_l('Title'))
    body_md = TextAreaField(_l('Article (Markdown)'),
                            filters=[normalize_newlines])
    tags = StringField(_l('Tags (optional)'))
    gif_url = HiddenField()
    cta_heading = StringField(_l('Call to action heading (optional)'))
    cta_text = TextAreaField(_l('Call to action text (optional)'),
                             filters=[normalize_newlines])
    cta_label = StringField(_l('Call to action button label'))
    cta_url = StringField(_l('Call to action button link'))
    slug = StringField(_l('Address'))

    def __init__(self, *args, with_slug=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not with_slug:
            del self.slug


class CtaDomainForm(FlaskForm):
    domain = StringField(_l('Domain'))
