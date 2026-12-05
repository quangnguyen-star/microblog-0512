import math
from flask import current_app, redirect, request, url_for

MAX_PAGE = 1000000


def requested_page():
    page = request.args.get('page', 1, type=int)
    return min(max(page, 1), MAX_PAGE)


def last_page_redirect(endpoint, page, total, **values):
    per_page = current_app.config['POSTS_PER_PAGE']
    last_page = max(math.ceil(total / per_page), 1)
    if page <= last_page or request.method not in ('GET', 'HEAD'):
        return None
    return redirect(url_for(endpoint, **values, page=last_page))
