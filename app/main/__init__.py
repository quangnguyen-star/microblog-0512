from flask import Blueprint

bp = Blueprint('main', __name__)

from app.main import (
    routes, ai_routes, gif_routes, report_routes, moderation_routes,
    notice_routes, admin_routes, transparency_routes, event_routes,
    event_page_routes, post_event_hooks, message_routes, block_routes,
    message_report_routes, message_image_routes, ai_rubric_routes,
    ai_calibration_routes, settings_routes, tag_routes, feed_routes,
    digest_routes, like_routes, article_routes, article_public_routes,
    plan_routes, analytics_routes, agent_routes, post_routes, practice_routes,
    permalink_routes, creator_hooks, room_routes, creator_routes,
    sponsor_routes, creator_analytics_routes, list_routes, list_report_routes,
    collection_routes, out_routes, sponsor_hooks, sponsor_campaign_routes,
    sponsor_offer_routes, sponsor_market_routes, analytics_export_routes,
    insights_routes, subscription_routes, tip_routes, earnings_routes,
    csrf_routes)
from app.agents import guards, service
