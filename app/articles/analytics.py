"""Article views, reads and call-to-action clicks.

A visitor is HMAC(key, ip + user agent + day), kept as a hex digest: there are
no cookies, the address itself is never stored, and because the day is in the
message the same person has a different hash tomorrow, so nothing links one
day's visits to the next. The key is not SECRET_KEY itself, which also signs
sessions: it is HMAC(SECRET_KEY, VISITOR_KEY_LABEL), so a stored hash is never
a value keyed with the raw secret.

What counts. Only a published article whose companion post is visible
(feed_filter(None): not hidden, not removed) is counted; for any other
article a recorder does nothing and says so, with False (None for a click).
A HEAD request and a prefetch (Purpose or Sec-Purpose: prefetch) count
nothing. A view or a read by the article's own author does not count either.
A view counts once per visitor, article and day (the primary key of
article_view). A read counts only for a visitor who viewed that article the
same day, and once. A call-to-action click is a row per click, counted only
when the article's link is still on the allow-list (cta_domain). The click
row has no visitor column and the schema is frozen, so clicks cannot be made
unique per visitor: cta_click_rate is clicks / views and can exceed 1, because
a visitor who clicks twice counts twice while their views count once a day.

`request_info` is {'ip': str, 'user_agent': str, 'user_id': int or None,
'method': str, 'prefetch': bool}; request_info_of builds it from a Flask
request. A missing key counts as empty, as no user, as no method and as no
prefetch. The page that calls this module decides who may see the article.

Behind a proxy request.remote_addr is the proxy's address for every visitor,
so unique visitors would shrink to unique user agents. With the config
ARTICLE_TRUST_PROXY on (env ARTICLE_TRUST_PROXY, off by default), the address
is the RIGHTMOST entry of X-Forwarded-For, the one the trusted nginx appended
($proxy_add_x_forwarded_for); a blank or malformed entry, or no header, falls
back to remote_addr. Turn it on only when every request comes through that
proxy: anyone who can reach the app directly could write the header.

The commit rule: nothing here commits or rolls back, the caller commits, so
the counts join the caller's own transaction. Every recorder first flushes
what the caller has staged, which makes a failure of the caller's own rows
the caller's error rather than a "repeat view". A view or a read is one
INSERT ... ON CONFLICT DO NOTHING whose row count says whether it was new, and
the article row is read FOR KEY SHARE (PostgreSQL), so it cannot be deleted
before the caller commits. Nothing in the recorders uses request or
current_user; only request_info_of does. `now` is a naive-UTC datetime that
tests pass to place rows on a day.
"""
from collections import Counter
from datetime import datetime, time, timedelta
import hashlib
import hmac
import ipaddress
from flask import current_app
from flask_login import current_user
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from app import db
from app.articles import ArticleError
from app.articles.service import validate_cta
from app.feed.visibility import feed_filter
from app.models import (
    Article, ArticleCtaClick, ArticleRead, ArticleView, CtaDomain, Post, User)
from app.moderation import utcnow

WEEK_DAYS = 7
TOP_DAYS = 30
TOP_LIMIT = 20
TOP_MAX = 100
VISITOR_KEY_LABEL = b'microblog.article-visitor.v1'
PREFETCH_HEADERS = ('Purpose', 'Sec-Purpose')
CTA_SCHEME = 'https://'


def client_ip(request):
    """The visitor's address: remote_addr, or with ARTICLE_TRUST_PROXY on the
    rightmost entry of X-Forwarded-For when that is an IP address."""
    if current_app.config.get('ARTICLE_TRUST_PROXY'):
        forwarded = request.headers.getlist('X-Forwarded-For')
        entry = forwarded[-1].rsplit(',', 1)[-1].strip() if forwarded else ''
        try:
            return str(ipaddress.ip_address(entry))
        except ValueError:
            pass
    return request.remote_addr or ''


def is_prefetch(request):
    """Whether the browser fetched the page ahead of a click: Purpose or
    Sec-Purpose names prefetch (Sec-Purpose: prefetch;anonymous-client-ip)."""
    for name in PREFETCH_HEADERS:
        for value in request.headers.getlist(name):
            tokens = value.lower().replace(',', ';').split(';')
            if 'prefetch' in (token.strip() for token in tokens):
                return True
    return False


def request_info_of(request):
    """The request_info of a Flask `request`, with the signed-in user's id."""
    return {'ip': client_ip(request),
            'user_agent': request.user_agent.string or '',
            'user_id': (current_user.id if current_user.is_authenticated
                        else None),
            'method': request.method, 'prefetch': is_prefetch(request)}


def visitor_key():
    """The HMAC key of visitor hashes: HMAC-SHA256 of the fixed label under
    SECRET_KEY, so the secret itself never keys a stored value."""
    secret = current_app.config['SECRET_KEY']
    if isinstance(secret, str):
        secret = secret.encode()
    return hmac.new(secret, VISITOR_KEY_LABEL, hashlib.sha256).digest()


def visitor_hash(request_info, day):
    """The hex HMAC-SHA256 of the visitor described by `request_info` on the
    date `day`. The fields are joined with NUL so that two different pairs
    cannot make the same message."""
    message = '\0'.join((
        request_info.get('ip') or '', request_info.get('user_agent') or '',
        day.isoformat())).encode()
    return hmac.new(visitor_key(), message, hashlib.sha256).hexdigest()


def rate(part, whole):
    """`part` / `whole`, and 0.0 when there is no `whole`."""
    return part / whole if whole else 0.0


def is_probe(request_info):
    """A HEAD request or a prefetch: neither is a person reading."""
    return ((request_info.get('method') or '').upper() == 'HEAD'
            or bool(request_info.get('prefetch')))


def is_author(article, request_info):
    user_id = request_info.get('user_id')
    return user_id is not None and user_id == article.author_id


def is_countable(article):
    """Whether `article` is published right now and its companion post is
    visible. Reads the database, not the instance, which may be stale, after
    flushing the caller's staged changes. The article row is read FOR KEY
    SHARE, so a delete waits for the caller's commit and cannot fall between
    this check and the insert; SQLite has no row locks and ignores it."""
    db.session.flush()
    row = db.session.execute(
        sa.select(Article.status, Article.companion_post_id)
        .where(Article.id == article.id)
        .with_for_update(read=True, key_share=True)).one_or_none()
    if row is None or row.status != 'published' or \
            row.companion_post_id is None:
        return False
    return db.session.scalar(sa.select(Post.id).where(
        Post.id == row.companion_post_id, *feed_filter(None))) is not None


def insert_once(model, **values):
    """Insert one row of `model` unless its primary key exists, and say
    whether it was new. It is INSERT ... ON CONFLICT DO NOTHING, chosen by
    dialect name as app.usage does, and the row count tells: 1 for a new row,
    0 for the idempotent no-op, also when a concurrent request wrote it first.
    The caller's staged changes are flushed first, so a failure of theirs is
    raised as itself and never read as a repeat. Nothing is committed or
    rolled back."""
    db.session.flush()
    insert = (postgresql.insert
              if db.session.get_bind().dialect.name == 'postgresql'
              else sqlite.insert)
    table = model.__table__
    result = db.session.execute(
        insert(table).values(**values).on_conflict_do_nothing(
            index_elements=[column.name for column in table.primary_key]))
    return result.rowcount == 1


def record_view(article, request_info, *, now=None):
    """Count a view of `article` by this visitor today, and return whether it
    was counted: False for a repeat view the same day, for an article that
    is not published with a visible companion post, for its author, and for a
    HEAD request or a prefetch. The caller commits."""
    if is_probe(request_info) or is_author(article, request_info) \
            or not is_countable(article):
        return False
    day = (now or utcnow()).date()
    return insert_once(
        ArticleView, article_id=article.id, day=day,
        visitor_hash=visitor_hash(request_info, day))


def record_read(article, request_info, *, now=None):
    """Count a read of `article` by this visitor today, and return whether it
    was counted. A read needs a view by the same visitor the same day and is
    counted once, so a read with no view, or a second one, is False; so is one
    that record_view would not count. The caller commits."""
    if is_probe(request_info) or is_author(article, request_info) \
            or not is_countable(article):
        return False
    day = (now or utcnow()).date()
    hashed = visitor_hash(request_info, day)
    if db.session.get(ArticleView, (article.id, day, hashed)) is None:
        return False
    return insert_once(
        ArticleRead, article_id=article.id, day=day, visitor_hash=hashed)


def record_cta_click(article, token, request_info=None, *, now=None):
    """Count a click on the call to action of `article` and return the URL to
    send the visitor to, or None, counting nothing, when the token is not the
    article's (a token that cannot be encoded never is), the article has no
    call to action, is not published with a visible companion post or is gone,
    its link is no longer on an allowed domain (the list can lose a domain
    after the link was saved), or `request_info` is a HEAD request or a
    prefetch. Every click is a row, the author's own too. The caller
    commits."""
    if is_probe(request_info or {}):
        return None
    stored = article.cta_token
    if not article.cta_url or not stored or not isinstance(token, str):
        return None
    try:
        given = token.encode()
    except UnicodeEncodeError:
        return None
    if not hmac.compare_digest(stored.encode(), given):
        return None
    if not is_countable(article):
        return None
    try:
        url = validate_cta(article.cta_url)
    except ArticleError:
        return None
    db.session.add(ArticleCtaClick(
        article_id=article.id, at=now or utcnow()))
    db.session.flush()
    return url


def counts_of(article_id):
    """(views, reads, clicks) stored for the article."""
    def count(model):
        return sa.select(sa.func.count()).select_from(model).where(
            model.article_id == article_id).scalar_subquery()

    return tuple(db.session.execute(sa.select(
        count(ArticleView), count(ArticleRead), count(ArticleCtaClick)
    )).one())


def figures(views, reads, clicks):
    return {'views': views, 'reads': reads, 'cta_clicks': clicks,
            'read_rate': rate(reads, views),
            'cta_click_rate': rate(clicks, views)}


def article_stats(article):
    """{views, reads, cta_clicks, read_rate, cta_click_rate} for `article`.
    The counts are the stored rows; read_rate is reads / views and
    cta_click_rate is clicks / views, both 0.0 for an article with no views.
    A click is a row per click while a view is one per visitor and day, so
    cta_click_rate can exceed 1."""
    return figures(*counts_of(article.id))


def window_start(now, days):
    """The first date of a window of `days` calendar days ending at `now`."""
    return now.date() - timedelta(days=days - 1)


def activity(start, end, *where, limit=None):
    """One row per published article that had a view, a read or a click from
    the date `start` to the datetime `end` (both included), matching `where`,
    busiest first: most views, then reads, then clicks, then the oldest
    article. The articles are picked with one IN over the three tables and
    only those are counted, each by a lookup on its own id. Each table is
    first narrowed to the articles `where` lets through, so an author's page
    reads that author's rows by the article_id the keys start with, not every
    visit the site had in the window."""
    first = datetime.combine(start, time.min)
    in_views = sa.and_(ArticleView.day >= start, ArticleView.day <= end.date())
    in_reads = sa.and_(ArticleRead.day >= start, ArticleRead.day <= end.date())
    in_clicks = sa.and_(ArticleCtaClick.at >= first, ArticleCtaClick.at <= end)
    candidates = (sa.select(Article.id)
                  .where(Article.status == 'published', *where)
                  .correlate(None))

    def count(model, in_window):
        return (sa.select(sa.func.count()).select_from(model)
                .where(model.article_id == Article.id, in_window)
                .correlate(Article).scalar_subquery())

    active = sa.union(
        sa.select(ArticleView.article_id).where(
            in_views, ArticleView.article_id.in_(candidates)),
        sa.select(ArticleRead.article_id).where(
            in_reads, ArticleRead.article_id.in_(candidates)),
        sa.select(ArticleCtaClick.article_id).where(
            in_clicks, ArticleCtaClick.article_id.in_(candidates)))
    views = count(ArticleView, in_views).label('views')
    reads = count(ArticleRead, in_reads).label('reads')
    clicks = count(ArticleCtaClick, in_clicks).label('clicks')
    query = (
        sa.select(Article.id, Article.title, Article.slug, Article.author_id,
                  User.username, views, reads, clicks)
        .select_from(Article)
        .join(User, User.id == Article.author_id)
        .where(Article.status == 'published', Article.id.in_(active), *where)
        .order_by(views.desc(), reads.desc(), clicks.desc(), Article.id))
    if limit is not None:
        query = query.limit(limit)
    return [{'article_id': row.id, 'title': row.title, 'slug': row.slug,
             'author_id': row.author_id, 'author': row.username,
             **figures(row.views, row.reads, row.clicks)}
            for row in db.session.execute(query)]


def author_weekly(author, *, now=None):
    """The last seven days (today included) of `author`'s published articles:
    {days, since, views, reads, cta_clicks, read_rate, cta_click_rate,
    articles}, where the totals add up the per-article rows and `articles`
    holds each article that had any activity, busiest first. An author whose
    articles had none gets zeros and an empty list."""
    now = now or utcnow()
    start = window_start(now, WEEK_DAYS)
    rows = activity(start, now, Article.author_id == author.id)
    return {'days': WEEK_DAYS, 'since': start.isoformat(),
            **figures(*(sum(row[key] for row in rows)
                        for key in ('views', 'reads', 'cta_clicks'))),
            'articles': rows}


def listed_domain(host, domains):
    """The longest of `domains` that `host` is or is a subdomain of, else the
    host itself (a domain that was taken off the list since the click)."""
    matches = [domain for domain in domains
               if host == domain or host.endswith('.' + domain)]
    return max(matches, key=len) if matches else host


def host_of(url):
    """SQL for the lower-case host of the https link in column `url`: what
    follows the scheme up to the first '/', '?' or '#'. validate_cta stores
    only https links, with no user info and no port. strpos and instr are the
    one thing PostgreSQL and SQLite call differently."""
    find = (sa.func.strpos
            if db.session.get_bind().dialect.name == 'postgresql'
            else sa.func.instr)
    host = sa.func.lower(
        sa.func.substr(url, len(CTA_SCHEME) + 1, type_=sa.String),
        type_=sa.String)
    for mark in '/?#':
        host = sa.func.substr(
            host, 1, find(host.concat(mark), mark) - 1, type_=sa.String)
    return host


def top_cta_domains(start, end, limit):
    """[{domain, clicks}] for the call-to-action clicks of published articles
    from the date `start` to the datetime `end`, most clicks first. A click
    row does not keep the link it followed, so each is placed by the
    article's current link, and a click on an article whose call to action
    has since been removed is left out. The database groups the clicks by
    host, so what reaches Python is a row per host, not a row per link."""
    hosts = (
        sa.select(host_of(Article.cta_url).label('host'))
        .select_from(ArticleCtaClick)
        .join(Article, Article.id == ArticleCtaClick.article_id)
        .where(ArticleCtaClick.at >= datetime.combine(start, time.min),
               ArticleCtaClick.at <= end, Article.status == 'published',
               sa.func.lower(Article.cta_url).like(CTA_SCHEME + '%'))
        .subquery())
    rows = db.session.execute(
        sa.select(hosts.c.host, sa.func.count()).group_by(hosts.c.host))
    domains = {domain.strip().strip('.').lower() for domain in
               db.session.scalars(sa.select(CtaDomain.domain))} - {''}
    totals = Counter()
    for host, clicks in rows:
        if host:
            totals[listed_domain(host, domains)] += clicks
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
    return [{'domain': domain, 'clicks': clicks}
            for domain, clicks in ranked[:limit]]


def clamp_limit(limit):
    """`limit` as a whole number from 1 to TOP_MAX; TOP_LIMIT when it is not
    a number (None, text that is not one)."""
    try:
        limit = int(limit)
    except (TypeError, ValueError, OverflowError):
        return TOP_LIMIT
    return min(max(limit, 1), TOP_MAX)


def admin_top(limit=TOP_LIMIT, *, now=None):
    """The last thirty days (today included) across all published articles:
    {days, since, articles, cta_domains}, with at most `limit` busiest
    articles (the same rows as author_weekly's) and the `limit` call-to-action
    domains that drew the most clicks. `limit` is clamped by clamp_limit."""
    limit = clamp_limit(limit)
    now = now or utcnow()
    start = window_start(now, TOP_DAYS)
    return {'days': TOP_DAYS, 'since': start.isoformat(),
            'articles': activity(start, now, limit=limit),
            'cta_domains': top_cta_domains(start, now, limit)}
