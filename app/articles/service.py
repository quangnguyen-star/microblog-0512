"""Articles: drafts, moves between statuses and edits.

Every function that writes commits once and raises ArticleError. Nothing here
uses request, current_user or url_for, so it runs the same from a view, the
API, the scheduler thread or a test. Messages use lazy_gettext, because an
eager gettext raises outside a request. The check order is 404, 403, 409,
then 400.

An article is a draft, scheduled, published or unpublished, and MOVES lists
the only moves between them; any other is a 409. The first publish makes the
companion post that carries the article through moderation, the feed and the
tag pages: its body is the title and Post.article_id names the article.
Unpublishing hides that post and remembers it did (Article.companion_held),
and publishing again lifts only that hold.

Deleting an article leaves its companion post in place, because reports and
decisions point at it, and hides it for good: nothing remembers a hold once
the article is gone, so it is a hide an unpublish cannot lift.

A revision is a version that was live. The first publish records revision 1
and every edit of a published article records the next one, so the newest
revision is always the article as it reads now. A draft, a scheduled and an
unpublished article are edited in place.
"""
from datetime import datetime, timezone
import json
import re
import secrets
from urllib.parse import urlsplit
from flask import current_app
from flask_babel import lazy_gettext as _l
from langdetect import detect, LangDetectException
from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from markdown_it.renderer import RendererHTML
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from app import db, search
from app.articles import ArticleError, require_author
from app.articles.slugs import (
    Redirect, find_by_slug, make_slug, public_url, set_slug)
from app.feed.serialize import authors_by_id, iso_z
from app.feed.visibility import viewer_id_of
from app.gifs import is_giphy_url
from app.models import (
    Article, ArticleCtaClick, ArticleRead, ArticleRevision, ArticleSlug,
    ArticleTag, ArticleView, AuditLog, CtaDomain, Post, PostTag, Tag)
from app.moderation import utcnow

TITLE_MAX = 120
BODY_MAX = 20000
TAGS_MAX = 10
TAG_MAX = 30
CTA_LIMITS = {'heading': 80, 'text': 300, 'label': 40, 'url': 512}

STATUSES = ('draft', 'scheduled', 'published', 'unpublished')
MOVES = {
    'draft': ('scheduled', 'published'),
    'scheduled': ('draft', 'published'),
    'published': ('unpublished',),
    'unpublished': ('published',),
}
# The moderation statuses that keep a hidden post hidden when the article
# is published again.
HELD_STATUSES = ('hidden_pending', 'removed')
DELETABLE = ('draft', 'unpublished')

TAG_PATTERN = re.compile(r'\w+')
UNCHANGED = object()

OUTBOUND_REL = 'nofollow ugc noopener'


class ArticleRenderer(RendererHTML):
    """The HTML renderer for article bodies. An image shows only when its
    address is a GIPHY one, as for covers, and any other is replaced by its
    alt text, so an article cannot make a reader's browser fetch from an
    arbitrary host. A link that leaves the site says so to search engines."""

    def image(self, tokens, idx, options, env):
        token = tokens[idx]
        if is_giphy_url(token.attrGet('src')):
            return super().image(tokens, idx, options, env)
        return escapeHtml(
            self.renderInlineAsText(token.children or [], options, env))

    def link_open(self, tokens, idx, options, env):
        token = tokens[idx]
        href = token.attrGet('href') or ''
        if not href.startswith(('/', '#')) or href.startswith('//'):
            token.attrSet('rel', OUTBOUND_REL)
        return self.renderToken(tokens, idx, options, env)


MARKDOWN = MarkdownIt('commonmark', {'html': False},
                      renderer_cls=ArticleRenderer)

__all__ = (
    'ArticleError', 'Redirect', 'set_slug', 'create_article',
    'update_article', 'delete_article', 'schedule_article',
    'unschedule_article', 'publish_article', 'unpublish_article',
    'list_revisions', 'get_public_article', 'article_dict', 'article_dicts',
    'revision_dict', 'validate_cta', 'render_markdown', 'plain_text',
    'reindex_companion')


# Markdown

def render_markdown(body_md):
    """The article body as HTML. Raw HTML in the source is escaped."""
    return MARKDOWN.render(body_md or '')


def plain_text(body_md):
    """The text of the body without its markup, blocks joined by spaces and
    a line break inside a block read as a space."""
    parts = []
    for token in MARKDOWN.parse(body_md or ''):
        if token.type == 'inline':
            parts.append(''.join(
                ' ' if child.type in ('softbreak', 'hardbreak')
                else child.content
                for child in token.children
                if child.type in ('text', 'code_inline', 'softbreak',
                                   'hardbreak')))
    return ' '.join(parts)


# Field validation

def refuse_nul(value):
    """A 400 for text the database cannot store: one with a NUL character,
    which PostgreSQL refuses, or with a lone surrogate (category Cs), which
    does not encode to UTF-8, so the driver would fail on it at the commit."""
    if '\x00' in value:
        raise ArticleError(400, _l('The text cannot contain a NUL character.'))
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise ArticleError(400, _l(
            'The text cannot contain a lone surrogate character.')) from None


def clean_title(value):
    if isinstance(value, str):
        refuse_nul(value)
    title = ' '.join(value.split()) if isinstance(value, str) else ''
    if not title:
        raise ArticleError(400, _l('Enter a title.'))
    if len(title) > TITLE_MAX:
        raise ArticleError(400, _l(
            'The title can be at most %(max)d characters.', max=TITLE_MAX))
    return title


def clean_body(value):
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ArticleError(400, _l('The article must be text.'))
    refuse_nul(value)
    if len(value) > BODY_MAX:
        raise ArticleError(400, _l(
            'The article can be at most %(max)d characters.', max=BODY_MAX))
    return value


def clean_cover(value):
    if value is None or value == '':
        return None
    if not is_giphy_url(value):
        raise ArticleError(400, _l('The cover must be a GIF from GIPHY.'))
    return value


def clean_tags(values):
    """The tag names in `values` (a list, or one string of names split on
    commas and spaces) as lowercase words without their #, no repeats."""
    if values is None:
        return []
    if isinstance(values, str):
        values = re.split(r'[,\s]+', values)
    try:
        values = list(values)
    except TypeError:
        raise ArticleError(400, _l('The tags must be a list.')) from None
    names = []
    for value in values:
        if not isinstance(value, str):
            raise ArticleError(400, _l('The tags must be text.'))
        refuse_nul(value)
        name = value.strip().lstrip('#').lower()
        if not name:
            continue
        if len(name) > TAG_MAX or TAG_PATTERN.fullmatch(name) is None:
            raise ArticleError(400, _l(
                'A tag is one word of letters, numbers or underscores, at '
                'most %(max)d characters.', max=TAG_MAX))
        if name not in names:
            names.append(name)
    if len(names) > TAGS_MAX:
        raise ArticleError(400, _l(
            'An article can have at most %(max)d tags.', max=TAGS_MAX))
    return names


def refuse_cta():
    return ArticleError(400, _l(
        'The link must be an https address on one of the allowed domains.'))


def validate_cta(url):
    """The call to action link `url`, trimmed, when it is https and its host
    is a listed domain or a subdomain of one; otherwise a 400.

    The host is read by the URL parser rather than matched as text, and a
    port, user info, a space or a backslash is refused outright, so
    https://good.com@evil.com and https://evil.com/good.com do not pass.
    """
    if not isinstance(url, str):
        raise refuse_cta()
    url = url.strip()
    if (not url or len(url) > CTA_LIMITS['url'] or not url.isascii()
            or not url.isprintable() or ' ' in url or '\\' in url):
        raise refuse_cta()
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise refuse_cta() from None
    if (parts.scheme.lower() != 'https' or not host or port is not None
            or parts.username is not None or parts.password is not None):
        raise refuse_cta()
    for domain in db.session.scalars(sa.select(CtaDomain.domain)):
        domain = domain.strip().strip('.').lower()
        if domain and (host == domain or host.endswith('.' + domain)):
            return url
    raise refuse_cta()


def clean_cta(value):
    """The cleaned call to action {heading, text, label, url}, or None for
    none. The label and the link are required."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ArticleError(400, _l('The call to action must be an object.'))
    cleaned = {}
    for key, limit in CTA_LIMITS.items():
        field = value.get(key)
        if field is not None and not isinstance(field, str):
            raise ArticleError(400, _l('The call to action must be text.'))
        refuse_nul(field or '')
        field = (field or '').strip()
        if len(field) > limit:
            raise ArticleError(400, _l(
                'The call to action %(field)s can be at most %(max)d '
                'characters.', field=key, max=limit))
        cleaned[key] = field or None
    if cleaned['label'] is None:
        raise ArticleError(400, _l('Enter a label for the button.'))
    cleaned['url'] = validate_cta(cleaned['url'])
    return cleaned


def clean_publish_at(value):
    """A naive-UTC datetime from `value`, which must be a datetime in the
    future. An aware one is converted; a naive one is read as UTC."""
    if not isinstance(value, datetime):
        raise ArticleError(400, _l('Pick a date and time.'))
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    if value <= utcnow():
        raise ArticleError(400, _l('Pick a time in the future.'))
    return value


def ensure_complete(article):
    """What an article needs to go out: a body, and a link that is still on
    the allow-list of domains."""
    if not article.body_md.strip():
        raise ArticleError(400, _l('Write the article before it goes out.'))
    if article.cta_url:
        validate_cta(article.cta_url)


# Tags

def get_or_create_tags(names):
    tags = []
    for name in names:
        tag = db.session.scalar(
            sa.select(Tag).where(sa.func.lower(Tag.name) == name))
        if tag is None:
            try:
                with db.session.begin_nested():
                    tag = Tag(name=name)
                    db.session.add(tag)
            except IntegrityError:
                tag = db.session.scalar(
                    sa.select(Tag).where(sa.func.lower(Tag.name) == name))
        tags.append(tag)
    return tags


def tag_names_of(article):
    return list(db.session.scalars(
        sa.select(Tag.name)
        .join(ArticleTag, ArticleTag.tag_id == Tag.id)
        .where(ArticleTag.article_id == article.id)
        .order_by(Tag.name)))


def set_article_tags(article, names):
    db.session.execute(
        sa.delete(ArticleTag).where(ArticleTag.article_id == article.id))
    for tag in get_or_create_tags(names):
        db.session.add(ArticleTag(article_id=article.id, tag_id=tag.id))
    db.session.flush()


def sync_companion_tags(article, companion):
    """Make the tags of the companion post exactly the article's."""
    wanted = set(db.session.scalars(
        sa.select(ArticleTag.tag_id).where(
            ArticleTag.article_id == article.id)))
    current = set(db.session.scalars(
        sa.select(PostTag.tag_id).where(PostTag.post_id == companion.id)))
    if current - wanted:
        db.session.execute(sa.delete(PostTag).where(
            PostTag.post_id == companion.id,
            PostTag.tag_id.in_(list(current - wanted))))
    for tag_id in wanted - current:
        db.session.add(PostTag(post_id=companion.id, tag_id=tag_id))


# The call to action

def current_cta(article):
    if not article.cta_url:
        return None
    return {'heading': article.cta_heading, 'text': article.cta_text,
            'label': article.cta_label, 'url': article.cta_url}


def apply_cta(article, cta):
    """Store `cta` (cleaned, or None to remove it). The click token is made
    once and kept while there is a call to action."""
    if cta is None:
        article.cta_heading = article.cta_text = article.cta_label = None
        article.cta_url = article.cta_token = None
        return
    article.cta_heading = cta['heading']
    article.cta_text = cta['text']
    article.cta_label = cta['label']
    article.cta_url = cta['url']
    if article.cta_token is None:
        article.cta_token = secrets.token_urlsafe(24)


# Revisions

def revision_content(article):
    cta = current_cta(article)
    return {'title': article.title, 'body_md': article.body_md,
            'cover_gif_url': article.cover_gif_url,
            'cta_json': json.dumps(cta, sort_keys=True) if cta else None}


def newest_revision(article):
    return db.session.scalar(
        sa.select(ArticleRevision)
        .where(ArticleRevision.article_id == article.id)
        .order_by(ArticleRevision.number.desc()).limit(1))


def snapshot(article):
    """Record the article as it reads now as its next revision, unless the
    newest revision already holds exactly this. Every caller has just written
    the article row, which holds off a second writer until the commit, so the
    number is rarely contested; one that is, because a revision from another
    transaction took it, is read again once before it is an error."""
    content = revision_content(article)
    for attempt in range(2):
        newest = newest_revision(article)
        if newest is not None and all(
                getattr(newest, key) == value
                for key, value in content.items()):
            return
        number = newest.number + 1 if newest is not None else 1
        try:
            with db.session.begin_nested():
                db.session.add(ArticleRevision(
                    article_id=article.id, number=number, **content))
        except IntegrityError:
            if attempt:
                raise
            continue
        return


def list_revisions(author, article):
    """The revisions of `article`, newest first."""
    require_author(author, article)
    return list(db.session.scalars(
        sa.select(ArticleRevision)
        .where(ArticleRevision.article_id == article.id)
        .order_by(ArticleRevision.number.desc())))


def revision_dict(revision):
    return {
        'number': revision.number,
        'title': revision.title,
        'body_md': revision.body_md,
        'cover_gif_url': revision.cover_gif_url,
        'cta': (json.loads(revision.cta_json)
                if revision.cta_json else None),
        'created_at': iso_z(revision.created_at),
    }


# The companion post

def companion_of(article):
    if article.companion_post_id is None:
        return None
    return db.session.get(Post, article.companion_post_id)


def reindex_companion(companion):
    """Send the companion post to the search index as the database now has
    it. Call it after the commit. The search hook of app.models indexes what
    is still pending when the session commits, and the companion has been
    flushed by then, so without this a new post is never indexed, an edited
    title keeps its old text and a post hidden or shown again keeps its old
    hidden flag. The change is already saved, so a search outage, or a
    database error loading the post, is logged and not raised."""
    if companion is None:
        return
    post_id = None
    try:
        # The commit expired the instance, so this first read loads it; a
        # database error there is logged like a search outage, and the log
        # line does not read the instance again.
        post_id = companion.id
        search.add_to_index(companion.__tablename__, companion)
    except Exception as error:
        current_app.logger.warning(
            'Search index update for post %s failed: %s', post_id,
            type(error).__name__)


def detect_language(text):
    try:
        return detect(text)
    except LangDetectException:
        return ''


def restore_companion(article, companion):
    """Lift the hold unpublishing put on the companion post. A post that
    stayed hidden for another reason is left as it is: an admin who hid it
    had already hidden it, so there was no hold to lift, and a post that
    moderation has hidden or removed since stays so."""
    if article.companion_held:
        if companion.moderation_status not in HELD_STATUSES:
            companion.hidden = False
        article.companion_held = False


def finish_publish(article, actor, **detail):
    """Everything a publish does once the article's status is published:
    the companion post (made on the first publish, brought back after that),
    its tags, the revision and the audit row. The caller commits, and sends
    the companion this returns to reindex_companion afterwards: it is read
    here, before the commit, so a database error after the publish was saved
    cannot fail the publish."""
    companion = companion_of(article)
    if companion is None:
        companion = Post(body=article.title, user_id=article.author_id,
                         article_id=article.id,
                         language=detect_language(article.title))
        db.session.add(companion)
        db.session.flush()
        article.companion_post_id = companion.id
    else:
        restore_companion(article, companion)
        companion.body = article.title
        db.session.flush()
    sync_companion_tags(article, companion)
    snapshot(article)
    AuditLog.record(actor, 'article_published', post=companion,
                    target=article, slug=article.slug, **detail)
    return companion


# Moves

def check_move(article, status):
    if status not in MOVES.get(article.status, ()):
        raise ArticleError(409, _l(
            'An article that is %(status)s cannot be made %(target)s.',
            status=article.status, target=status))


def hold_status(article, **values):
    """Write `values` and a new updated_at to the article with a conditional
    UPDATE that only matches while the status is the one it was read with.
    Of two requests that change the status, or a status change and an edit,
    only one goes through; the other gets a 409 and nothing of it is kept.
    The UPDATE also locks the row until the commit."""
    result = db.session.execute(
        sa.update(Article)
        .where(Article.id == article.id, Article.status == article.status)
        .values(updated_at=utcnow(), **values)
        .execution_options(synchronize_session=False))
    if result.rowcount == 0:
        db.session.rollback()
        raise ArticleError(409, _l(
            'The article was changed by someone else. Reload it.'))


def move_to(article, status, **values):
    """Change the status with a conditional UPDATE, so that of two requests
    for the same move only one goes through; the other gets a 409."""
    check_move(article, status)
    hold_status(article, status=status, **values)
    db.session.refresh(article)


def create_article(author, *, title, body_md, tags=(), cover_gif_url=None,
                   cta=None):
    """Save a new draft written by `author`. Its slug comes from the title
    and stays when the title changes."""
    title = clean_title(title)
    body_md = clean_body(body_md)
    cover = clean_cover(cover_gif_url)
    names = clean_tags(tags)
    cta = clean_cta(cta)
    article = Article(author_id=author.id, title=title, body_md=body_md,
                      cover_gif_url=cover, status='draft')
    apply_cta(article, cta)
    for attempt in range(3):
        article.slug = make_slug(title)
        try:
            with db.session.begin_nested():
                db.session.add(article)
        except IntegrityError:
            if attempt == 2:
                raise
            continue
        break
    set_article_tags(article, names)
    db.session.commit()
    return article


def update_article(author, article, *, title=UNCHANGED, body_md=UNCHANGED,
                   tags=UNCHANGED, cover_gif_url=UNCHANGED, cta=UNCHANGED):
    """Change the fields given; `cta=None` removes the call to action. A
    published article gets a new revision, and its companion post follows the
    title and the tags. Nothing is written when nothing differs.

    The edit only goes through while the article still has the status it was
    read with: a scheduled article that the job published meanwhile is a 409,
    not an edit that leaves its post and its revision behind.
    """
    require_author(author, article)
    values = {}
    if title is not UNCHANGED:
        values['title'] = clean_title(title)
    if body_md is not UNCHANGED:
        values['body_md'] = clean_body(body_md)
    if cover_gif_url is not UNCHANGED:
        values['cover_gif_url'] = clean_cover(cover_gif_url)
    new_cta = UNCHANGED if cta is UNCHANGED else clean_cta(cta)
    new_tags = UNCHANGED if tags is UNCHANGED else clean_tags(tags)
    if (article.status in ('scheduled', 'published')
            and 'body_md' in values and not values['body_md'].strip()):
        raise ArticleError(400, _l('Write the article before it goes out.'))

    values = {field: value for field, value in values.items()
              if getattr(article, field) != value}
    cta_changed = new_cta is not UNCHANGED and new_cta != current_cta(article)
    tags_changed = new_tags is not UNCHANGED and set(new_tags) != set(
        tag_names_of(article))
    if not (values or cta_changed or tags_changed):
        return article

    hold_status(article)
    for field, value in values.items():
        setattr(article, field, value)
    if cta_changed:
        apply_cta(article, new_cta)
    if tags_changed:
        set_article_tags(article, new_tags)
    article.updated_at = utcnow()
    companion = None
    if article.status == 'published':
        companion = companion_of(article)
        if companion is not None:
            companion.body = article.title
            db.session.flush()
            sync_companion_tags(article, companion)
        snapshot(article)
    db.session.commit()
    if 'title' in values:
        reindex_companion(companion)
    return article


def delete_article(author, article):
    """Delete a draft or an unpublished article with its slugs, revisions,
    tags and counts. A scheduled or published one is a 409: take it back to
    draft or unpublish it first. The DELETE only matches while the article is
    still a draft or unpublished, so one that was published in the meantime
    is a 409 too, and nothing of it is kept.

    The companion post stays, because reports and decisions point at it, and
    it is hidden: the hold unpublish puts on it, which nothing lifts, since
    the article it would be published again with is gone. A post that
    moderators hold, hidden after reports or removed, is a 409 instead:
    dismissing the reports or winning an appeal would show it again as a
    plain post whose body is the old title, so the article stays until the
    hold is lifted (a removal that stands keeps it for good). A post that was
    showing, or that an admin hid, is hidden here and stays so.
    """
    require_author(author, article)
    if article.status not in DELETABLE:
        raise ArticleError(409, _l(
            'A %(status)s article cannot be deleted. Take it back to a '
            'draft or unpublish it first.', status=article.status))
    companion = companion_of(article)
    if companion is not None:
        if companion.moderation_status in HELD_STATUSES:
            raise ArticleError(409, _l(
                'Moderators are holding the post of this article, so the '
                'article cannot be deleted.'))
        companion.hidden = True
    db.session.execute(sa.update(Post).where(
        Post.article_id == article.id).values(article_id=None))
    for model in (ArticleSlug, ArticleRevision, ArticleTag, ArticleView,
                  ArticleRead, ArticleCtaClick):
        db.session.execute(
            sa.delete(model).where(model.article_id == article.id))
    result = db.session.execute(
        sa.delete(Article)
        .where(Article.id == article.id, Article.status.in_(DELETABLE))
        .execution_options(synchronize_session=False))
    if result.rowcount == 0:
        db.session.rollback()
        raise ArticleError(409, _l(
            'The article was changed by someone else. Reload it.'))
    db.session.expunge(article)
    db.session.commit()
    reindex_companion(companion)


def schedule_article(author, article, publish_at):
    """Queue a draft to be published at `publish_at`, a datetime in the
    future (naive means UTC)."""
    require_author(author, article)
    check_move(article, 'scheduled')
    when = clean_publish_at(publish_at)
    ensure_complete(article)
    move_to(article, 'scheduled', scheduled_for=when)
    db.session.commit()
    return article


def unschedule_article(author, article):
    """Take a scheduled article back to a draft."""
    require_author(author, article)
    move_to(article, 'draft', scheduled_for=None)
    db.session.commit()
    return article


def publish_article(author, article):
    """Publish a draft, a scheduled or an unpublished article now."""
    require_author(author, article)
    if author.is_posting_blocked():
        raise ArticleError(403, _l(
            'You cannot publish until %(until)s UTC.',
            until=author.posting_blocked_until.strftime('%Y-%m-%d %H:%M')))
    check_move(article, 'published')
    ensure_complete(article)
    move_to(article, 'published', scheduled_for=None,
            published_at=article.published_at or utcnow())
    companion = finish_publish(article, author)
    db.session.commit()
    reindex_companion(companion)
    return article


def unpublish_article(author, article):
    """Take a published article down. Its companion post is hidden, if it
    was showing, and remembered for when the article is published again."""
    require_author(author, article)
    move_to(article, 'unpublished')
    companion = companion_of(article)
    article.companion_held = companion is not None and not companion.hidden
    if article.companion_held:
        companion.hidden = True
    AuditLog.record(author, 'article_unpublished', post=companion,
                    target=article, slug=article.slug)
    db.session.commit()
    reindex_companion(companion)
    return article


# Reading

def get_public_article(slug, viewer):
    """What `viewer` finds at the public address `slug`: the Article, a
    Redirect to the slug it has now, or None.

    Only a published article whose companion post is not hidden or removed is
    found by anyone but its author. The author finds it in any status. An old
    slug follows the same rule, so it does not say that a hidden article
    exists.
    """
    article, redirected = find_by_slug(slug)
    if article is None:
        return None
    if article.author_id != viewer_id_of(viewer):
        if article.status != 'published':
            return None
        companion = companion_of(article)
        if companion is not None and companion.hidden:
            return None
    return Redirect(article.slug) if redirected else article


def article_dicts(articles):
    """article_dict for each of `articles`, with the tags and authors read
    in one query each."""
    articles = list(articles)
    if not articles:
        return []
    ids = [article.id for article in articles]
    tags = {}
    rows = db.session.execute(
        sa.select(ArticleTag.article_id, Tag.name)
        .join(Tag, Tag.id == ArticleTag.tag_id)
        .where(ArticleTag.article_id.in_(ids)).order_by(Tag.name))
    for article_id, name in rows:
        tags.setdefault(article_id, []).append(name)
    authors = authors_by_id({article.author_id for article in articles})
    return [{
        'id': article.id,
        'title': article.title,
        'slug': article.slug,
        'url': public_url(article.slug),
        'status': article.status,
        'body_md': article.body_md,
        'body_html': render_markdown(article.body_md),
        'cover_gif_url': article.cover_gif_url,
        'tags': tags.get(article.id, []),
        'cta': current_cta(article),
        'author_id': article.author_id,
        'username': authors[article.author_id].username,
        'scheduled_for': iso_z(article.scheduled_for),
        'published_at': iso_z(article.published_at),
        'created_at': iso_z(article.created_at),
        'updated_at': iso_z(article.updated_at),
        'companion_post_id': article.companion_post_id,
    } for article in articles]


def article_dict(article):
    """The article as the API shows it. The call to action's click token is
    not part of it."""
    return article_dicts([article])[0]
