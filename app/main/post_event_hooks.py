"""Hooks the post card relies on: the events of a page of posts are loaded
before the page renders, and effective_status is available to templates.

The page routes build their posts in several places, so the events are loaded
here, once, for whichever page hands the template a list of posts.
"""
from flask import before_render_template
from app.events import effective_status
from app.events.posts import load_post_events
from app.main import bp


@before_render_template.connect
def load_events_of_listed_posts(sender, template, context, **extra):
    posts = context.get('posts')
    if isinstance(posts, (list, tuple)):
        load_post_events(posts)


@bp.app_context_processor
def inject_event_helpers():
    return {'effective_status': effective_status}
