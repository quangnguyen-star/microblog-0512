from flask_babel import lazy_gettext as _l

BODY_MAX = 1000
UNSEND_WINDOW_MINUTES = 10
RATE_MESSAGES = 30
RATE_MESSAGES_WINDOW_SECONDS = 60
RATE_CONVERSATIONS = 10
RATE_CONVERSATIONS_WINDOW_HOURS = 24
IMAGE_MAX_BYTES = 5 * 1024 * 1024
IMAGE_MAX_SIDE = 1600
IMAGE_FORMATS = ('JPEG', 'PNG')
PURGE_AGE_DAYS = 30
PRIVACY_CHOICES = ('follow_back', 'nobody')
MESSAGE_REPORT_REASONS = ('spam', 'harassment', 'other')

# The one refusal for every reason a send is refused (a block, a privacy
# setting), so the sender cannot tell which one applied.
GENERIC_REFUSAL = _l("You can't message this user.")
SLOW_DOWN = _l('Slow down')
