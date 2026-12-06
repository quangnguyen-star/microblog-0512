from flask import Blueprint

bp = Blueprint('api', __name__)

from app.api import (
    users, errors, tokens, bookmarks, posts, moderation, reports, notices,
    events, conversations, admin_ai, admin_calibration)
