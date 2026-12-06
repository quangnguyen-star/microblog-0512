from flask import Blueprint

bp = Blueprint('main', __name__)

from app.main import (
    routes, ai_routes, gif_routes, report_routes, moderation_routes,
    notice_routes, admin_routes, transparency_routes, event_routes,
    event_page_routes, post_event_hooks, message_routes, block_routes,
    message_report_routes, message_image_routes, ai_rubric_routes,
    ai_calibration_routes)
