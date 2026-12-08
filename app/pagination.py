import math
from flask import current_app, redirect, request, url_for
import sqlalchemy as sa
import sqlalchemy.orm as so
from app import db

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


class CountlessPage:
    """One page of a select, shown without counting the rows behind it.

    db.paginate counts every row the select matches before the page is
    shown, which on a long timeline full of per-post conditions is most of
    the time the request takes. Here one row more than the page is read to
    tell whether an "Older" link is due, and the rows are only counted for a
    page past the end (`past_the_end`), where last_page_redirect needs the
    total to send the reader to the last page. It has the attributes of
    db.paginate's result that a listing route reads."""

    def __init__(self, select, page, per_page):
        self.select = select
        self.page = page
        self.per_page = per_page
        rows = list(db.session.scalars(
            select.limit(per_page + 1).offset((page - 1) * per_page)
        ).unique())
        self.items = rows[:per_page]
        self.has_next = len(rows) > per_page
        self.next_num = page + 1 if self.has_next else None
        self.has_prev = page > 1
        self.prev_num = page - 1 if self.has_prev else None
        self._total = None

    @property
    def past_the_end(self):
        """Whether the page is past the last one (page 1 never is: an empty
        list has the one page)."""
        return self.page > 1 and not self.items

    @property
    def total(self):
        """How many rows the select matches, counted on first use."""
        if self._total is None:
            counted = (self.select.options(so.lazyload('*'))
                       .order_by(None).subquery())
            self._total = db.session.scalar(
                sa.select(sa.func.count()).select_from(counted))
        return self._total
