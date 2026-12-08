#!/usr/bin/env python
from datetime import datetime
import importlib
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import urlsplit
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from flask_babel import lazy_gettext as _l
from flask_login import AnonymousUserMixin
from flask_migrate import upgrade, downgrade
from jinja2 import ChoiceLoader, DictLoader
import sqlalchemy as sa
from app import create_app, db
from app.feed import FeedError
from app.feed.serialize import post_dict, post_dicts, post_page
from app.feed.signals import SIGNAL_KINDS
from app.feed.visibility import feed_filter
from app.models import (
    Affinity, Agent, AgentDraft, Article, ArticleRevision, CtaDomain, Digest,
    DigestLink, DigestOpen, MutedTerm, Notice, Post, PostLike, PostTag,
    PracticeRoom, PracticeTurn, Tag, TagFollow, User, UserBlock, UserMute)
from app.moderation.rules import AUDIT_ACTIONS, NOTICE_KINDS
from app.services import ServiceError
from config import Config

MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'migrations')
AI_HEAD = 'f3b8c2e47a19'
FEED_HEAD = 'a5c9e2b73d18'
CREATOR_HEAD = 'b6d1f3a89c24'
NOW_TEXT = '2026-12-07 10:30:15.000000'

NEW_TABLES = (
    'gemini_call', 'usage_counter', 'job_run', 'post_like', 'user_mute',
    'tag', 'post_tag', 'tag_follow', 'muted_term', 'trending_entry',
    'tag_summary', 'affinity', 'for_you_entry', 'for_you_run', 'digest',
    'digest_link', 'digest_open', 'digest_click', 'article', 'article_slug',
    'article_revision', 'article_tag', 'cta_domain', 'content_plan',
    'author_cadence', 'article_view', 'article_read', 'article_cta_click',
    'agent', 'agent_draft', 'post_translation', 'post_edit', 'practice_room',
    'practice_turn', 'practice_report', 'practice_share')
USER_COLUMNS = (
    'timezone', 'preferred_language', 'show_cw_always', 'digest_enabled',
    'digest_day', 'practice_quota', 'is_bot', 'owner_id', 'avatar_gif_url')
POST_COLUMNS = ('content_warning', 'edited_at', 'article_id')
POST_KEYS = {
    'id', 'body', 'timestamp', 'language', 'gif_url', 'content_warning',
    'user_id', 'username', 'tags', 'like_count', 'edited_at', 'article_id',
    'bot', 'sponsored_by'}
NEW_NOTICE_TEXTS = {
    'article_returned_to_draft': 'Your article was returned to draft.',
    'agent_paused': 'One of your agents was paused.',
    'content_warning_added': 'A content warning was added to your post.',
    'content_warning_removed': 'A content warning was removed from your post.',
    'practice_report_ready': 'Your practice interview report is ready.',
}
NEW_AUDIT_ACTIONS = (
    'tag_blocked', 'tag_unblocked', 'cta_domain_added', 'cta_domain_removed',
    'article_published', 'article_unpublished', 'article_returned_draft',
    'agent_created', 'agent_deleted', 'agent_draft_created',
    'agent_draft_approved', 'agent_draft_edited', 'agent_draft_rejected',
    'agent_draft_expired', 'agent_draft_skipped', 'agent_post_published',
    'agent_post_deleted', 'agent_paused', 'agent_resumed', 'agent_cleared',
    'content_warning_added', 'content_warning_removed', 'post_edited',
    'practice_quota_set')
STUB_MODULES = (
    'app.gemini', 'app.usage', 'app.jobs',
    'app.feed.signals', 'app.feed.likes', 'app.feed.tags', 'app.feed.mutes',
    'app.feed.timelines', 'app.feed.trending', 'app.feed.summary',
    'app.feed.ranking', 'app.feed.for_you',
    'app.digest', 'app.digest.service', 'app.digest.tracking',
    'app.digest.metrics', 'app.digest.jobs',
    'app.articles', 'app.articles.service', 'app.articles.slugs',
    'app.articles.seo', 'app.articles.publish', 'app.articles.planner',
    'app.articles.cadence', 'app.articles.analytics',
    'app.agents', 'app.agents.service', 'app.agents.guards',
    'app.agents.audit', 'app.agents.drafting', 'app.agents.checks',
    'app.agents.inbox', 'app.agents.publishing', 'app.agents.activity',
    'app.posts_ext', 'app.posts_ext.translation', 'app.posts_ext.warnings',
    'app.posts_ext.edits',
    'app.practice', 'app.practice.rooms', 'app.practice.interview',
    'app.practice.bank', 'app.practice.plan', 'app.practice.scoring',
    'app.practice.report', 'app.practice.share', 'app.practice.quota',
    'app.practice.summary', 'app.practice.jobs',
    'app.main.tag_routes', 'app.main.feed_routes', 'app.main.digest_routes',
    'app.main.like_routes', 'app.main.article_routes',
    'app.main.article_public_routes', 'app.main.plan_routes',
    'app.main.analytics_routes', 'app.main.agent_routes',
    'app.main.post_routes', 'app.main.practice_routes',
    'app.api.likes', 'app.api.tags', 'app.api.feed', 'app.api.digest',
    'app.api.articles', 'app.api.content_plans', 'app.api.article_stats',
    'app.api.agents', 'app.api.translation', 'app.api.post_edits',
    'app.api.rooms', 'app.api.practice_admin')
PART_ERRORS = (
    ('app.feed', 'FeedError'), ('app.digest', 'DigestError'),
    ('app.articles', 'ArticleError'), ('app.agents', 'AgentError'),
    ('app.posts_ext', 'PostExtError'))
WEB_STUBS = ()
API_STUBS = ()

# post/actions/_like.html belongs to the likes card, post/actions/_translate.html
# and post/body/_warning.html to the translation card: the legacy side includes
# them where the split side does and the comparison still guards the rest.
LEGACY_POST_TEMPLATE = r'''    <table class="table table-hover">
        <tr>
            <td width="70px">
                <a href="{{ url_for('main.user', username=post.author.username) }}" aria-hidden="true" tabindex="-1">
                    <img src="{{ post.author.avatar(70) }}" width="70" height="70" alt="" />
                </a>
            </td>
            <td>
                {% set user_link %}
                    <a class="user_popup" href="{{ url_for('main.user', username=post.author.username) }}">
                        {{ post.author.username }}
                    </a>
                {% endset %}
                {{ _('%(username)s said %(when)s',
                    username=user_link, when=moment(post.timestamp).fromNow()) }}
                <br>
                {% include 'post/body/_warning.html' %}<span id="post{{ post.id }}">{{ post.body }}</span>
                {% if post.gif_url %}
                <div class="mt-2">
                    <img src="{{ post.gif_url }}" alt="GIF" loading="lazy" class="img-fluid rounded" data-testid="post-gif-{{ post.id }}">
                </div>
                {% endif %}
                {% include 'events/_event_card.html' %}
                {% include 'post/actions/_like.html' %}{% include 'post/actions/_translate.html' %}
                {% if current_user.is_admin %}
                <br><br>
                {% if post.hidden %}
                <span class="badge text-bg-secondary">{{ _('Hidden') }}</span>
                {% endif %}
                <form class="d-inline" method="post" action="{{ url_for('main.unhide_post' if post.hidden else 'main.hide_post', post_id=post.id) }}">
                    {{ admin_form.csrf_token(id=False) if admin_form.csrf_token }}
                    <input type="hidden" name="next" value="{{ request.full_path if request.query_string else request.path }}">
                    {% if post.hidden %}
                    <button type="submit" class="btn btn-sm btn-outline-secondary" data-testid="unhide-post-{{ post.id }}">{{ _('Unhide') }}</button>
                    {% else %}
                    <button type="submit" class="btn btn-sm btn-outline-secondary" data-testid="hide-post-{{ post.id }}">{{ _('Hide') }}</button>
                    {% endif %}
                </form>
                {% endif %}
                {% if current_user.is_authenticated and post.user_id != current_user.id and not post.hidden and post.moderation_status in ('visible', 'restored') %}
                <br>
                <a class="small" href="{{ url_for('main.report_post', post_id=post.id) }}" data-testid="report-post-{{ post.id }}">{{ _('Report') }}</a>
                {% endif %}
                {% if moderation is defined and post.id in moderation %}
                {% include '_post_moderation.html' %}
                {% endif %}
            </td>
            {% if bookmarked_ids is defined and (not post.hidden or current_user.is_admin) %}
            {% set is_bookmarked = post.id in bookmarked_ids %}
            {% set bookmark_label = _('Remove bookmark') if is_bookmarked else _('Bookmark post') %}
            <td width="40px" class="text-end">
                <form method="post" action="{{ url_for('main.unbookmark' if is_bookmarked else 'main.bookmark', post_id=post.id) }}">
                    {{ bookmark_form.csrf_token(id=False) if bookmark_form.csrf_token }}
                    <input type="hidden" name="next" value="{{ request.full_path if request.query_string else request.path }}">
                    <button type="submit" class="btn btn-link p-0" data-testid="bookmark-toggle-{{ post.id }}"
                            aria-label="{{ bookmark_label }}" aria-pressed="{{ 'true' if is_bookmarked else 'false' }}"
                            title="{{ bookmark_label }}">
                        <svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 16 16"
                             aria-hidden="true" focusable="false">
                            <path d="M3 1.75h10v13l-5-3.5-5 3.5z" fill="{{ 'currentColor' if is_bookmarked else 'none' }}"
                                  stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/>
                        </svg>
                    </button>
                </form>
            </td>
            {% endif %}
        </tr>
    </table>
'''
LEGACY_USER_TEMPLATE = r'''{% extends "base.html" %}

{% block content %}
    <table class="table table-hover">
        <tr>
            <td width="256px"><img src="{{ user.avatar(256) }}" alt=""></td>
            <td>
                <h1>{{ _('User') }}: {{ user.username }}
                {% if user.country %}
                <small class="fs-5 text-body-secondary" data-testid="profile-country">{{ flag_emoji(user.country) }} {{ country_name(user.country) or user.country }}</small>
                {% endif %}
                </h1>
                {% if user.about_me %}<p>{{ user.about_me }}</p>{% endif %}
                {% if user.last_seen %}
                <p>{{ _('Last seen on') }}: {{ moment(user.last_seen).format('LLL') }}</p>
                {% endif %}
                <p>{{ _('%(count)d followers', count=user.followers_count()) }}, {{ _('%(count)d following', count=user.following_count()) }}</p>{% include 'profile/actions/_mute.html' %}
                {% if user == current_user %}
                <p><a href="{{ url_for('main.edit_profile') }}">{{ _('Edit your profile') }}</a></p>
                {% if not current_user.get_task_in_progress('export_posts') %}
                <p><a href="{{ url_for('main.export_posts') }}">{{ _('Export your posts') }}</a></p>
                {% endif %}
                {% elif not current_user.is_following(user) %}
                <p>
                    <form action="{{ url_for('main.follow', username=user.username) }}" method="post">
                        {{ form.hidden_tag() }}
                        {{ form.submit(value=_('Follow'), class_='btn btn-primary') }}
                    </form>
                </p>
                {% else %}
                <p>
                    <form action="{{ url_for('main.unfollow', username=user.username) }}" method="post">
                        {{ form.hidden_tag() }}
                        {{ form.submit(value=_('Unfollow'), class_='btn btn-primary') }}
                    </form>
                </p>
                {% endif %}
                {% if user != current_user %}
                {% if mutual_follow %}
                <p>
                    <form action="{{ url_for('main.start_conversation', username=user.username) }}" method="post">
                        {{ form.csrf_token(id=False) if form.csrf_token }}
                        <button type="submit" class="btn btn-outline-primary" data-testid="message-user">{{ _('Message') }}</button>
                    </form>
                </p>
                {% endif %}
                {% if viewer_blocks %}
                <p>
                    <form action="{{ url_for('main.unblock_user', username=user.username) }}" method="post">
                        {{ form.csrf_token(id=False) if form.csrf_token }}
                        <button type="submit" class="btn btn-outline-secondary" data-testid="unblock-user">{{ _('Unblock') }}</button>
                    </form>
                </p>
                {% else %}
                <p>
                    <form action="{{ url_for('main.block_user', username=user.username) }}" method="post">
                        {{ form.csrf_token(id=False) if form.csrf_token }}
                        <button type="submit" class="btn btn-outline-danger" data-testid="block-user">{{ _('Block') }}</button>
                    </form>
                </p>
                {% endif %}
                {% endif %}
                {% if current_user.is_admin %}
                {% if user.is_admin %}
                <p><span class="badge text-bg-primary">{{ _('Admin') }}</span></p>
                {% else %}
                <form action="{{ url_for('main.make_admin', username=user.username) }}" method="post">
                    {{ form.hidden_tag() }}
                    <input type="hidden" name="next" value="{{ request.path }}">
                    <button type="submit" class="btn btn-outline-primary">{{ _('Make admin') }}</button>
                </form>
                {% endif %}
                {% endif %}
            </td>
        </tr>
    </table>
    {% for post in posts %}
        {% include '_post.html' %}
    {% endfor %}
    {% include '_pagination.html' %}
    {% if appeal_form %}
    <script src="{{ url_for('static', filename='char_counter.js') }}" defer></script>
    {% endif %}
{% endblock %}
'''
UNPUBLISHED = ('draft', 'scheduled', 'unpublished')
JOB_TICK_KEYS = ('TRENDING_JOB_SECONDS', 'FOR_YOU_JOB_SECONDS',
                 'DIGEST_JOB_SECONDS', 'ARTICLES_JOB_SECONDS',
                 'AGENTS_JOB_SECONDS', 'PRACTICE_JOB_SECONDS')
ROOT = os.path.dirname(os.path.abspath(__file__))
TEXT_COLUMNS = (('job_run', 'last_error'), ('digest', 'error'),
                ('agent', 'paused_reason'))
# Columns the app filters by or deletes through and PostgreSQL does not index
# on its own: a foreign key is not an index there, and none of these leads a
# primary key.
NEW_INDEXES = (
    ('for_you_entry', 'ix_for_you_entry_post_id', ['post_id']),
    ('gemini_call', 'ix_gemini_call_created_at', ['created_at']),
    ('digest_link', 'ix_digest_link_post_id', ['post_id']),
    ('agent_draft', 'ix_agent_draft_post_id', ['post_id']),
    ('user_mute', 'ix_user_mute_muted_user_id', ['muted_user_id']),
    ('tag_follow', 'ix_tag_follow_tag_id', ['tag_id']),
    ('trending_entry', 'ix_trending_entry_tag_id', ['tag_id']),
    ('tag', 'ix_tag_trend_blocked_by_id', ['trend_blocked_by_id']),
    ('cta_domain', 'ix_cta_domain_added_by_id', ['added_by_id']))
BUCKET_LENGTH = 32


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


class ModelCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app_context = self.app.app_context()
        self.app_context.push()
        self.prepare_engine()
        db.create_all()
        self.alice = self.add_user('alice')
        self.bob = self.add_user('bob')
        self.carol = self.add_user('carol')
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.app_context.pop()

    def prepare_engine(self):
        """Runs once the engine exists and before its first connection."""

    def add_user(self, username, **fields):
        user = User(username=username, email=username + '@example.com',
                    **fields)
        user.set_password('cat')
        db.session.add(user)
        return user

    def add_post(self, author, body, **fields):
        post = Post(body=body, author=author, **fields)
        db.session.add(post)
        db.session.commit()
        return post

    def add_tag(self, name, *posts):
        """The tag called `name` on each of `posts`. A post whose body has
        the hashtag is tagged by the session listener already, so the tag and
        the link are only added when they are missing."""
        tag = db.session.scalar(sa.select(Tag).where(Tag.name == name))
        if tag is None:
            tag = Tag(name=name)
            db.session.add(tag)
            db.session.flush()
        linked = set(db.session.scalars(
            sa.select(PostTag.post_id).where(PostTag.tag_id == tag.id)))
        for post in posts:
            if post.id not in linked:
                db.session.add(PostTag(post_id=post.id, tag_id=tag.id))
        db.session.commit()
        return tag


class SchemaTests(ModelCase):
    def test_every_new_table_is_a_model(self):
        for name in NEW_TABLES:
            self.assertIn(name, db.metadata.tables)

    def test_new_user_columns_default_to_the_quiet_values(self):
        self.assertEqual(self.alice.timezone, 'UTC')
        self.assertIsNone(self.alice.preferred_language)
        self.assertFalse(self.alice.show_cw_always)
        self.assertFalse(self.alice.digest_enabled)
        self.assertEqual(self.alice.digest_day, 1)
        self.assertIsNone(self.alice.practice_quota)
        self.assertFalse(self.alice.is_bot)
        self.assertIsNone(self.alice.owner_id)
        self.assertIsNone(self.alice.avatar_gif_url)

    def test_new_post_columns_default_to_none(self):
        post = self.add_post(self.alice, 'hello')
        self.assertIsNone(post.content_warning)
        self.assertIsNone(post.edited_at)
        self.assertIsNone(post.article_id)

    def test_a_user_without_a_password_hash_never_checks_out(self):
        user = User(username='nopass', email='nopass@example.com')
        self.assertIsNone(user.password_hash)
        self.assertFalse(user.check_password('anything'))
        self.assertFalse(user.check_password(''))
        self.assertTrue(self.alice.check_password('cat'))
        self.assertFalse(self.alice.check_password('dog'))

    def test_avatar_is_the_gif_when_there_is_one(self):
        self.assertIn('gravatar.com', self.alice.avatar(70))
        self.alice.avatar_gif_url = 'https://media.giphy.com/media/x/g.gif'
        self.assertEqual(self.alice.avatar(70),
                         'https://media.giphy.com/media/x/g.gif')

    def test_a_like_is_kept_once_per_pair(self):
        post = self.add_post(self.alice, 'hello')
        like = sa.insert(PostLike).values(user_id=self.bob.id,
                                          post_id=post.id)
        db.session.execute(like)
        db.session.commit()
        with self.assertRaises(sa.exc.IntegrityError):
            db.session.execute(like)
        db.session.rollback()

    def test_a_mute_is_kept_once_per_pair(self):
        mute = sa.insert(UserMute).values(user_id=self.bob.id,
                                          muted_user_id=self.alice.id)
        db.session.execute(mute)
        db.session.commit()
        with self.assertRaises(sa.exc.IntegrityError):
            db.session.execute(mute)
        db.session.rollback()

    def test_a_tag_name_is_unique(self):
        self.add_tag('python')
        db.session.add(Tag(name='python'))
        with self.assertRaises(sa.exc.IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_every_new_timestamp_has_a_database_default(self):
        for name in NEW_TABLES:
            for column in db.metadata.tables[name].columns:
                if isinstance(column.type, sa.DateTime) \
                        and not column.nullable:
                    self.assertIsNotNone(column.server_default,
                                         (name, column.name))

    def test_a_raw_insert_without_the_timestamps_gets_them(self):
        db.session.execute(sa.text(
            'INSERT INTO digest (user_id, week_key, token) '
            "VALUES (:user_id, '2026-W49', 'tok')"),
            {'user_id': self.alice.id})
        db.session.execute(sa.text(
            'INSERT INTO article (author_id, slug) '
            "VALUES (:user_id, 'a-post')"), {'user_id': self.alice.id})
        db.session.commit()
        digest = db.session.scalar(sa.select(Digest))
        article = db.session.scalar(sa.select(Article))
        self.assertIsInstance(digest.created_at, datetime)
        self.assertIsInstance(article.created_at, datetime)
        self.assertIsInstance(article.updated_at, datetime)

    def test_the_long_messages_have_room_on_postgresql(self):
        for table, column in TEXT_COLUMNS:
            kind = db.metadata.tables[table].columns[column].type
            self.assertIsInstance(kind, sa.Text, (table, column))

    def test_the_post_and_article_links_are_indexed(self):
        post_indexes = {i.name for i in db.metadata.tables['post'].indexes}
        article_indexes = {i.name
                           for i in db.metadata.tables['article'].indexes}
        self.assertIn('ix_post_article_id', post_indexes)
        self.assertIn('ix_article_companion_post_id', article_indexes)

    def test_the_lookups_postgresql_does_not_index_are_indexed(self):
        for table, name, columns in NEW_INDEXES:
            indexes = {i.name: ([c.name for c in i.columns], bool(i.unique))
                       for i in db.metadata.tables[table].indexes}
            self.assertEqual(indexes.get(name), (columns, False),
                             (table, name))
            self.assertLessEqual(len(name), 63, name)

    def test_a_usage_bucket_has_room_for_a_window_prefix(self):
        bucket = db.metadata.tables['usage_counter'].columns['bucket']
        self.assertEqual(bucket.type.length, BUCKET_LENGTH)
        self.assertLessEqual(len('hour:2026-12-07T09'), BUCKET_LENGTH)

    def test_every_new_foreign_key_says_what_a_delete_does(self):
        for name in NEW_TABLES:
            for constraint in db.metadata.tables[name].foreign_key_constraints:
                self.assertIn(constraint.ondelete, ('CASCADE', 'SET NULL'),
                              constraint.name)

    def test_the_new_notice_kinds_and_audit_actions_are_known(self):
        for kind in NEW_NOTICE_TEXTS:
            self.assertIn(kind, NOTICE_KINDS)
        for action in NEW_AUDIT_ACTIONS:
            self.assertIn(action, AUDIT_ACTIONS)
        self.assertEqual(len(set(NOTICE_KINDS)), len(NOTICE_KINDS))
        self.assertEqual(len(set(AUDIT_ACTIONS)), len(AUDIT_ACTIONS))
        self.assertTrue(all(len(kind) <= 32 for kind in NOTICE_KINDS))
        self.assertTrue(all(len(action) <= 32 for action in AUDIT_ACTIONS))


class DeleteTests(ModelCase):
    """A hard DELETE of a post or a user with the foreign keys enforced, as
    PostgreSQL does always and SQLite does with PRAGMA foreign_keys=ON."""

    @staticmethod
    def enforce_foreign_keys(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute('PRAGMA foreign_keys=ON')
        cursor.close()

    def prepare_engine(self):
        # On every new connection, so the test does not depend on the pool
        # handing the same one back (Flask-SQLAlchemy gives sqlite:// a
        # StaticPool, which does).
        sa.event.listen(db.engine, 'connect', self.enforce_foreign_keys)

    def setUp(self):
        super().setUp()
        self.assertEqual(
            db.session.execute(sa.text('PRAGMA foreign_keys')).scalar(), 1)

    def tearDown(self):
        db.session.rollback()
        sa.event.remove(db.engine, 'connect', self.enforce_foreign_keys)
        # drop_all runs with the keys off, as it did before the listener: a
        # connection opened from here on starts with them off, one the pool
        # keeps (StaticPool) is switched off here.
        with db.engine.connect() as connection:
            connection.exec_driver_sql('PRAGMA foreign_keys=OFF')
        super().tearDown()

    def count(self, model):
        return db.session.scalar(
            sa.select(sa.func.count()).select_from(model))

    def delete(self, model, *conditions):
        db.session.execute(sa.delete(model).where(*conditions))
        db.session.commit()

    def test_a_tagged_liked_post_can_be_deleted(self):
        post = self.add_post(self.alice, 'hello #cats')
        tag = self.add_tag('cats', post)
        db.session.add(PostLike(user_id=self.bob.id, post_id=post.id))
        db.session.commit()
        self.delete(Post, Post.id == post.id)
        self.assertEqual(self.count(Post), 0)
        self.assertEqual(self.count(PostTag), 0)
        self.assertEqual(self.count(PostLike), 0)
        self.assertEqual(self.count(Tag), 1)
        self.assertEqual(db.session.get(Tag, tag.id).name, 'cats')

    def test_the_pointers_to_a_deleted_post_are_cleared(self):
        post = self.add_post(self.alice, 'Big news')
        article = Article(author_id=self.alice.id, title='Big news',
                          slug='big-news', companion_post_id=post.id)
        bot = self.add_user('helper', is_bot=True, owner_id=self.alice.id)
        db.session.add(article)
        db.session.flush()
        post.article_id = article.id
        agent = Agent(owner_id=self.alice.id, user_id=bot.id, name='helper')
        digest = Digest(user_id=self.bob.id, week_key='2026-W49', token='tok')
        db.session.add_all([agent, digest])
        db.session.flush()
        db.session.add_all([
            AgentDraft(agent_id=agent.id, slot_key='mon', post_id=post.id),
            DigestLink(digest_id=digest.id, n=1, url='/post', post_id=post.id)])
        db.session.commit()
        self.delete(Post, Post.id == post.id)
        db.session.expire_all()
        self.assertIsNone(db.session.get(Article, article.id)
                          .companion_post_id)
        self.assertIsNone(db.session.scalar(sa.select(AgentDraft.post_id)))
        self.assertIsNone(db.session.scalar(sa.select(DigestLink.post_id)))
        self.assertEqual(self.count(AgentDraft), 1)
        self.assertEqual(self.count(DigestLink), 1)

    def test_a_deleted_article_leaves_its_companion_post(self):
        post = self.add_post(self.alice, 'Big news')
        article = Article(author_id=self.alice.id, title='Big news',
                          slug='big-news', companion_post_id=post.id)
        db.session.add(article)
        db.session.flush()
        post.article_id = article.id
        db.session.add(ArticleRevision(article_id=article.id, number=1))
        db.session.commit()
        self.delete(Article, Article.id == article.id)
        db.session.expire_all()
        self.assertIsNone(db.session.get(Post, post.id).article_id)
        self.assertEqual(self.count(ArticleRevision), 0)

    def test_a_user_with_likes_and_the_rest_can_be_deleted(self):
        post = self.add_post(self.alice, 'hello #cats')
        tag = self.add_tag('cats', post)
        bot = self.add_user('helper', is_bot=True, owner_id=self.bob.id)
        db.session.flush()
        agent = Agent(owner_id=self.bob.id, user_id=bot.id, name='helper')
        digest = Digest(user_id=self.bob.id, week_key='2026-W49', token='tok')
        room = PracticeRoom(user_id=self.bob.id, role='engineer',
                            level='junior', language='en', length='short')
        article = Article(author_id=self.bob.id, title='T', slug='t')
        db.session.add_all([agent, digest, room, article])
        db.session.flush()
        tag.trend_blocked_by_id = self.bob.id
        db.session.add_all([
            PostLike(user_id=self.bob.id, post_id=post.id),
            UserMute(user_id=self.bob.id, muted_user_id=self.carol.id),
            UserMute(user_id=self.carol.id, muted_user_id=self.bob.id),
            TagFollow(user_id=self.bob.id, tag_id=tag.id),
            MutedTerm(user_id=self.bob.id, kind='word', value='spam'),
            Affinity(user_id=self.bob.id, kind='author', ref_id=self.carol.id),
            DigestOpen(digest_id=digest.id),
            AgentDraft(agent_id=agent.id, slot_key='mon'),
            PracticeTurn(room_id=room.id, number=1, speaker='interviewer'),
            ArticleRevision(article_id=article.id, number=1),
            CtaDomain(domain='example.com', added_by_id=self.bob.id)])
        db.session.commit()
        self.delete(User, User.id == self.bob.id)
        db.session.expire_all()
        for model in (PostLike, UserMute, TagFollow, MutedTerm, Affinity,
                      Digest, DigestOpen, Agent, AgentDraft, PracticeRoom,
                      PracticeTurn, Article, ArticleRevision):
            self.assertEqual(self.count(model), 0, model.__name__)
        self.assertIsNone(db.session.get(Tag, tag.id).trend_blocked_by_id)
        self.assertIsNone(db.session.get(User, bot.id).owner_id)
        self.assertIsNone(db.session.scalar(sa.select(CtaDomain.added_by_id)))
        self.assertEqual(self.count(CtaDomain), 1)


class FeedFilterTests(ModelCase):
    def listed(self, viewer, **kwargs):
        query = sa.select(Post.id).where(
            *feed_filter(viewer, **kwargs)).order_by(Post.id)
        return db.session.scalars(query).all()

    def mute(self, user, kind, value):
        db.session.add(MutedTerm(user_id=user.id, kind=kind, value=value))
        db.session.commit()

    def test_strict_leaves_out_hidden_posts_even_for_an_admin(self):
        self.alice.is_admin = True
        shown = self.add_post(self.bob, 'shown')
        hidden = self.add_post(self.bob, 'hidden', hidden=True)
        self.assertEqual(self.listed(self.alice), [shown.id])
        self.assertEqual(self.listed(self.alice, strict=True), [shown.id])
        self.assertEqual(self.listed(self.carol), [shown.id])
        self.assertNotIn(hidden.id, self.listed(self.bob))

    def test_not_strict_keeps_visible_to_so_an_admin_sees_hidden_posts(self):
        self.alice.is_admin = True
        shown = self.add_post(self.bob, 'shown')
        hidden = self.add_post(self.bob, 'hidden', hidden=True)
        self.assertEqual(self.listed(self.alice, strict=False),
                         [shown.id, hidden.id])
        self.assertEqual(self.listed(self.carol, strict=False), [shown.id])

    def test_a_muted_word_hides_a_post_whatever_its_case(self):
        self.mute(self.alice, 'word', 'Python')
        loud = self.add_post(self.bob, 'I LOVE PYTHON so much')
        inside = self.add_post(self.bob, 'monty pythonesque')
        quiet = self.add_post(self.bob, 'I love cats')
        self.assertEqual(self.listed(self.alice), [quiet.id])
        self.assertEqual(self.listed(self.alice, mutes=False),
                         [loud.id, inside.id, quiet.id])

    def test_a_muted_word_is_the_viewers_own(self):
        self.mute(self.alice, 'word', 'python')
        post = self.add_post(self.bob, 'python tips')
        self.assertEqual(self.listed(self.alice), [])
        self.assertEqual(self.listed(self.carol), [post.id])
        self.assertEqual(self.listed(self.bob), [post.id])

    def test_a_percent_or_underscore_in_a_muted_word_is_plain_text(self):
        self.mute(self.alice, 'word', '50%')
        self.mute(self.alice, 'word', 'a_c')
        literal = self.add_post(self.bob, 'half price: 50% off')
        wildcard = self.add_post(self.bob, '500 items')
        spelled = self.add_post(self.bob, 'abc and a_c')
        other = self.add_post(self.bob, 'abc only')
        self.assertEqual(self.listed(self.alice), [wildcard.id, other.id])
        self.assertEqual(self.listed(self.alice, mutes=False),
                         [literal.id, wildcard.id, spelled.id, other.id])

    def test_a_muted_tag_hides_the_posts_that_carry_it(self):
        tagged = self.add_post(self.bob, 'a post about cats')
        untagged = self.add_post(self.bob, 'cats are great')
        elsewhere = self.add_post(self.bob, 'a post about dogs')
        self.add_tag('cats', tagged)
        self.add_tag('dogs', elsewhere)
        self.mute(self.alice, 'tag', 'Cats')
        self.assertEqual(self.listed(self.alice), [untagged.id, elsewhere.id])
        self.assertEqual(self.listed(self.alice, mutes=False),
                         [tagged.id, untagged.id, elsewhere.id])

    def filter_sql(self, viewer, **kwargs):
        return str(sa.select(Post.id).where(*feed_filter(viewer, **kwargs)))

    def test_a_viewer_with_no_muted_terms_gets_no_word_or_tag_subquery(self):
        sql = self.filter_sql(self.alice)
        self.assertNotIn('muted_term', sql)
        self.assertIn('user_mute', sql)

    def test_only_the_kind_of_term_the_viewer_muted_is_filtered(self):
        self.mute(self.alice, 'word', 'python')
        word_only = self.filter_sql(self.alice)
        self.assertIn('muted_term', word_only)
        self.assertNotIn('post_tag', word_only)
        self.mute(self.bob, 'tag', 'cats')
        tag_only = self.filter_sql(self.bob)
        self.assertIn('post_tag', tag_only)
        self.assertNotIn('length(', tag_only)

    def test_a_mute_added_later_is_filtered_by_the_next_listing(self):
        post = self.add_post(self.bob, 'python tips')
        self.assertEqual(self.listed(self.alice), [post.id])
        self.mute(self.alice, 'word', 'python')
        self.assertEqual(self.listed(self.alice), [])

    def test_a_muted_user_hides_their_posts(self):
        db.session.add(UserMute(user_id=self.alice.id,
                                muted_user_id=self.bob.id))
        db.session.commit()
        from_bob = self.add_post(self.bob, 'from bob')
        from_carol = self.add_post(self.carol, 'from carol')
        self.assertEqual(self.listed(self.alice), [from_carol.id])
        self.assertEqual(self.listed(self.alice, mutes=False),
                         [from_bob.id, from_carol.id])
        self.assertEqual(self.listed(self.carol),
                         [from_bob.id, from_carol.id])

    def test_a_block_hides_posts_in_both_directions(self):
        db.session.add(UserBlock(blocker_id=self.alice.id,
                                 blocked_id=self.bob.id))
        db.session.commit()
        from_alice = self.add_post(self.alice, 'from alice')
        from_bob = self.add_post(self.bob, 'from bob')
        from_carol = self.add_post(self.carol, 'from carol')
        everything = [from_alice.id, from_bob.id, from_carol.id]
        self.assertEqual(self.listed(self.alice, blocks=True),
                         [from_alice.id, from_carol.id])
        self.assertEqual(self.listed(self.bob, blocks=True),
                         [from_bob.id, from_carol.id])
        self.assertEqual(self.listed(self.carol, blocks=True), everything)

    def test_blocks_are_left_alone_unless_asked_for(self):
        db.session.add(UserBlock(blocker_id=self.alice.id,
                                 blocked_id=self.bob.id))
        db.session.commit()
        from_bob = self.add_post(self.bob, 'from bob')
        self.assertEqual(self.listed(self.alice), [from_bob.id])
        self.assertEqual(self.listed(self.alice, blocks=False), [from_bob.id])

    def test_the_companion_of_an_unpublished_article_is_left_out(self):
        companion = self.add_post(self.alice, 'Big news')
        other = self.add_post(self.alice, 'Something else')
        article = Article(author_id=self.alice.id, title='Big news',
                          slug='big-news', companion_post_id=companion.id)
        db.session.add(article)
        db.session.commit()
        for status in ('draft', 'scheduled', 'unpublished'):
            article.status = status
            db.session.commit()
            self.assertEqual(self.listed(self.bob), [other.id], status)
            self.assertEqual(self.listed(self.alice, strict=False),
                             [other.id], status)
        article.status = 'published'
        db.session.commit()
        self.assertEqual(self.listed(self.bob), [companion.id, other.id])

    def announce(self, post, slug, status, post_points, article_points):
        """An article of `post`, linked from the post, from the article or
        from both."""
        article = Article(
            author_id=self.alice.id, title=slug, slug=slug, status=status,
            companion_post_id=post.id if article_points else None)
        db.session.add(article)
        db.session.flush()
        if post_points:
            post.article_id = article.id
        db.session.commit()
        return article

    def test_either_link_of_an_unpublished_article_leaves_its_post_out(self):
        kept = self.add_post(self.alice, 'Something else')
        links = (('post', True, False), ('article', False, True),
                 ('both', True, True))
        for status in UNPUBLISHED:
            for name, post_points, article_points in links:
                post = self.add_post(self.alice, f'{name} {status}')
                self.announce(post, f'{name}-{status}', status, post_points,
                              article_points)
        self.assertEqual(self.listed(self.bob), [kept.id])
        self.assertEqual(self.listed(self.alice, strict=False), [kept.id])

    def test_the_post_of_a_published_article_stays_whichever_way_linked(self):
        kept = [self.add_post(self.alice, 'Something else').id]
        for name, post_points, article_points in (
                ('post', True, False), ('article', False, True),
                ('both', True, True)):
            post = self.add_post(self.alice, f'{name} published')
            self.announce(post, f'{name}-published', 'published',
                          post_points, article_points)
            kept.append(post.id)
        self.assertEqual(self.listed(self.bob), kept)
        self.assertEqual(self.listed(self.alice, strict=False), kept)

    def test_a_post_comes_back_when_its_article_is_published(self):
        post = self.add_post(self.alice, 'Big news')
        article = self.announce(post, 'big-news', 'draft', True, False)
        self.assertEqual(self.listed(self.bob), [])
        article.status = 'published'
        db.session.commit()
        self.assertEqual(self.listed(self.bob), [post.id])

    def test_a_muted_word_with_a_non_ascii_letter_ignores_the_case(self):
        # SQLite's lower() folds only the letters A to Z and leaves any other
        # letter as it is; PostgreSQL folds those by the database collation.
        # The word and the posts below spell the non-ASCII letter the same
        # way, so the match is case-insensitive on both and this test proves
        # the ASCII part around the letter, not a fold of the letter itself.
        self.mute(self.alice, 'word', 'Ärger')
        shouted = self.add_post(self.bob, 'ÄRGER im Büro')
        inside = self.add_post(self.bob, 'so viel Ärger heute')
        quiet = self.add_post(self.bob, 'alles ruhig im Büro')
        self.assertEqual(self.listed(self.alice), [quiet.id])
        self.assertEqual(self.listed(self.alice, mutes=False),
                         [shouted.id, inside.id, quiet.id])

    def test_an_anonymous_viewer_gets_no_mutes_or_blocks(self):
        post = self.add_post(self.bob, 'hello')
        self.add_post(self.bob, 'hidden', hidden=True)
        self.mute(self.alice, 'word', 'hello')
        for viewer in (None, AnonymousUserMixin()):
            self.assertEqual(self.listed(viewer, blocks=True), [post.id])


class SerializeTests(ModelCase):
    def test_a_post_has_exactly_the_frozen_keys(self):
        post = self.add_post(self.alice, 'hello')
        self.assertEqual(set(post_dict(post)), POST_KEYS)
        self.assertEqual(set(post_dict(post, self.bob)), POST_KEYS)

    def test_a_plain_post_reads_as_quiet_values(self):
        post = self.add_post(self.alice, 'hello', language='en')
        post.timestamp = datetime(2026, 12, 7, 9, 30, 0)
        db.session.commit()
        self.assertEqual(post_dict(post), {
            'id': post.id, 'body': 'hello', 'timestamp': '2026-12-07T09:30:00Z',
            'language': 'en', 'gif_url': None, 'content_warning': None,
            'user_id': self.alice.id, 'username': 'alice', 'tags': [],
            'like_count': 0, 'edited_at': None, 'article_id': None,
            'bot': None, 'sponsored_by': None})

    def test_tags_likes_warning_and_edit_time_are_filled_in(self):
        post = self.add_post(self.alice, 'hello #python #apps',
                             content_warning='spoilers')
        post.edited_at = datetime(2026, 12, 7, 10, 0, 0)
        self.add_tag('python', post)
        self.add_tag('apps', post)
        db.session.add_all([PostLike(user_id=self.bob.id, post_id=post.id),
                            PostLike(user_id=self.carol.id, post_id=post.id)])
        db.session.commit()
        data = post_dict(post)
        self.assertEqual(data['tags'], ['apps', 'python'])
        self.assertEqual(data['like_count'], 2)
        self.assertEqual(data['content_warning'], 'spoilers')
        self.assertEqual(data['edited_at'], '2026-12-07T10:00:00Z')

    def test_a_bot_names_its_owner(self):
        bot = self.add_user('helper', is_bot=True, owner_id=self.alice.id)
        db.session.commit()
        post = self.add_post(bot, 'beep')
        self.assertEqual(post_dict(post)['bot'], {'owner': 'alice'})

    def test_an_article_companion_names_its_article(self):
        article = Article(author_id=self.alice.id, title='T', slug='t')
        db.session.add(article)
        db.session.commit()
        post = self.add_post(self.alice, 'T', article_id=article.id)
        self.assertEqual(post_dict(post)['article_id'], article.id)

    def test_a_page_reads_its_authors_and_owners_in_one_query_each(self):
        bot = self.add_user('helper', is_bot=True, owner_id=self.alice.id)
        db.session.commit()
        authors = (self.alice, self.bob, self.bob, self.carol, bot, bot)
        for number, author in enumerate(authors):
            self.add_post(author, f'post {number}')
        db.session.expunge_all()
        posts = db.session.scalars(sa.select(Post).order_by(Post.id)).all()
        statements = []

        def record(connection, cursor, statement, *args):
            statements.append(statement)

        sa.event.listen(db.engine, 'before_cursor_execute', record)
        try:
            data = post_dicts(posts)
        finally:
            sa.event.remove(db.engine, 'before_cursor_execute', record)
        # tags, likes, authors and owners: six posts by five distinct
        # authors still cost four queries
        self.assertLessEqual(len(statements), 4)
        self.assertEqual([item['username'] for item in data],
                         ['alice', 'bob', 'bob', 'carol', 'helper', 'helper'])
        self.assertEqual(data[-1]['bot'], {'owner': 'alice'})
        self.assertIsNone(data[0]['bot'])

    def test_post_page_has_the_paginated_shape(self):
        posts = [self.add_post(self.alice, f'post {n}') for n in range(3)]
        query = sa.select(Post).order_by(Post.id)
        with self.app.test_request_context():
            first = post_page(query, 1, 2, 'api.get_users', self.bob)
            second = post_page(query, 2, 2, 'api.get_users', self.bob)
        self.assertEqual(set(first), {'items', '_meta', '_links'})
        self.assertEqual(first['_meta'], {
            'page': 1, 'per_page': 2, 'total_pages': 2, 'total_items': 3})
        self.assertEqual([item['id'] for item in first['items']],
                         [posts[0].id, posts[1].id])
        self.assertEqual(set(first['items'][0]), POST_KEYS)
        self.assertEqual(first['_links']['self'],
                         '/api/users?page=1&per_page=2')
        self.assertEqual(first['_links']['next'],
                         '/api/users?page=2&per_page=2')
        self.assertIsNone(first['_links']['prev'])
        self.assertEqual([item['id'] for item in second['items']],
                         [posts[2].id])
        self.assertIsNone(second['_links']['next'])
        self.assertEqual(second['_links']['prev'],
                         '/api/users?page=1&per_page=2')


class SeamTests(unittest.TestCase):
    def test_the_api_answers_a_service_error_as_its_message(self):
        app = create_app(TestConfig)

        def refuse_in_a_service():
            raise ServiceError(409, _l('That was already done.'))

        def refuse_in_a_part():
            raise FeedError(404, _l('That tag does not exist.'))

        # A test-only route of the api blueprint (its endpoint name carries
        # the blueprint's), so the error goes through the handler that
        # create_app really registered rather than a direct call.
        app.add_url_rule('/api/probe/service-error',
                         endpoint='api.probe_service_error',
                         view_func=refuse_in_a_service)
        app.add_url_rule('/api/probe/part-error',
                         endpoint='api.probe_part_error',
                         view_func=refuse_in_a_part)
        client = app.test_client()
        response = client.get('/api/probe/service-error')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(),
                         {'error': 'That was already done.'})
        response = client.get('/api/probe/part-error')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(),
                         {'error': 'That tag does not exist.'})

    def test_each_part_has_its_own_service_error(self):
        for module, name in PART_ERRORS:
            error = getattr(importlib.import_module(module), name)
            self.assertTrue(issubclass(error, ServiceError), name)
            self.assertEqual(error(404, 'missing').status, 404)

    def test_every_stub_module_imports(self):
        for name in STUB_MODULES:
            importlib.import_module(name)

    def test_the_scheduler_start_is_a_harmless_no_op(self):
        from app import jobs
        self.assertIsNone(jobs.start_job_scheduler(create_app(TestConfig)))

    def test_the_signal_kinds_are_frozen(self):
        self.assertEqual(SIGNAL_KINDS, ('follow_author', 'like', 'bookmark',
                                        'show_less', 'follow_tag'))

    def test_create_app_starts_the_job_scheduler(self):
        with mock.patch('app.jobs.start_job_scheduler') as start:
            app = create_app(TestConfig)
        start.assert_called_once_with(app)

    def test_create_app_attaches_the_tag_listener_in_a_fresh_process(self):
        # A process that has not imported app.feed.tags yet: only create_app
        # can be what attaches the before_flush listener the module defines.
        script = "\n".join([
            'import sys',
            'import sqlalchemy as sa',
            'from app import create_app, db',
            'from config import Config',
            'class FreshConfig(Config):',
            '    TESTING = True',
            "    SQLALCHEMY_DATABASE_URI = 'sqlite://'",
            '    ELASTICSEARCH_URL = None',
            "assert 'app.feed.tags' not in sys.modules, 'imported too early'",
            'create_app(FreshConfig)',
            "tags = sys.modules.get('app.feed.tags')",
            "assert tags is not None, 'create_app did not import it'",
            "assert sa.event.contains(db.session, 'before_flush', "
            "tags.sync_post_tags), 'listener is not attached'"])
        result = subprocess.run([sys.executable, '-c', script], cwd=ROOT,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)

    def load_config(self, **environ):
        """config.py run afresh in a private module, with the job tick keys
        and PUBLIC_BASE_URL cleared and then `environ` set, so what the
        machine running the tests exports and what a .env file holds cannot
        change the answer."""
        spec = importlib.util.spec_from_file_location(
            'config_under_test', os.path.join(ROOT, 'config.py'))
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ), mock.patch('dotenv.load_dotenv'):
            for key in ('PUBLIC_BASE_URL',) + JOB_TICK_KEYS:
                os.environ.pop(key, None)
            os.environ.update(environ)
            spec.loader.exec_module(module)
        return module.Config

    def test_the_config_has_the_job_ticks_and_the_base_url(self):
        config = self.load_config()
        self.assertEqual(
            tuple(getattr(config, key) for key in JOB_TICK_KEYS),
            (300, 600, 60, 60, 60, 60))
        self.assertEqual(config.PUBLIC_BASE_URL, 'http://localhost:5000')

    def test_the_job_ticks_and_the_base_url_come_from_the_environment(self):
        config = self.load_config(
            PUBLIC_BASE_URL='https://blog.example.com',
            TRENDING_JOB_SECONDS='7', PRACTICE_JOB_SECONDS='0')
        self.assertEqual(config.PUBLIC_BASE_URL, 'https://blog.example.com')
        self.assertEqual(config.TRENDING_JOB_SECONDS, 7)
        self.assertEqual(config.PRACTICE_JOB_SECONDS, 0)
        self.assertEqual(config.DIGEST_JOB_SECONDS, 60)


class WebCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        with self.app.app_context():
            db.create_all()
            alice = User(username='alice', email='alice@example.com')
            alice.set_password('cat')
            bob = User(username='bob', email='bob@example.com')
            bob.set_password('cat')
            db.session.add_all([alice, bob])
            db.session.commit()
            self.alice_id = alice.id
            self.bob_id = bob.id
        self.client = self.sign_in('alice')

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def get_html(self, url, client=None):
        response = (client or self.client).get(url)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def count_posts(self):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(Post))


class InboxTests(WebCase):
    def test_every_new_notice_kind_has_its_own_line(self):
        with self.app.app_context():
            alice = db.session.get(User, self.alice_id)
            for kind in NEW_NOTICE_TEXTS:
                Notice.send(alice, kind)
            db.session.commit()
        html = self.get_html('/inbox')
        for text in NEW_NOTICE_TEXTS.values():
            self.assertIn(text, html)
        self.assertNotIn('You have a new notification.', html)


class NotificationPollTests(WebCase):
    def test_a_user_without_notifications_has_cursor_zero(self):
        with self.app.app_context():
            alice = db.session.get(User, self.alice_id)
            self.assertEqual(alice.latest_notification_timestamp(), 0)
        html = self.get_html('/index')
        self.assertIn('let since = 0;', html)
        self.assertIn('const POLL_MS = 10000;', html)
        self.assertNotIn('setInterval(async', html)

    def test_the_first_poll_waits_past_the_time_a_page_takes_to_settle(self):
        html = self.get_html('/index')
        self.assertIn('const FIRST_POLL_MS = 30000;', html)
        self.assertIn('setTimeout(poll, FIRST_POLL_MS);', html)
        self.assertEqual(html.count('setTimeout(poll,'), 2)

    def test_the_page_starts_polling_after_its_newest_notification(self):
        with self.app.app_context():
            alice = db.session.get(User, self.alice_id)
            first = alice.add_notification('unread_message_count', 2)
            first.timestamp = 100.5
            second = alice.add_notification('task_progress', {'progress': 5})
            second.timestamp = 200.25
            db.session.commit()
            self.assertEqual(alice.latest_notification_timestamp(), 200.25)
        self.assertIn('let since = 200.25;', self.get_html('/index'))

    def test_a_post_reserves_room_for_its_avatar_before_it_loads(self):
        with self.app.app_context():
            alice = db.session.get(User, self.alice_id)
            db.session.add(Post(body='hello there', author=alice))
            db.session.commit()
        html = self.get_html('/index')
        self.assertIn('width="70" height="70" alt=""', html)

    def fallback_script(self):
        path = os.path.join(ROOT, 'app', 'static', 'image_fallback.js')
        with open(path, encoding='utf-8') as handle:
            return handle.read()

    def test_an_avatar_still_loading_gets_the_fallback_at_a_deadline(self):
        script = self.fallback_script()
        self.assertIn('const AVATAR_DEADLINE_MS = 5000;', script)
        self.assertIn(
            "isAvatar(image) && image.loading !== 'lazy' && !image.complete",
            script)

    def test_the_deadline_does_not_reach_images_that_are_not_avatars(self):
        script = self.fallback_script()
        deadline = script[script.index('const AVATAR_DEADLINE_MS'):]
        self.assertEqual(deadline.count('swap(image)'), 1)
        self.assertNotIn("if (image.loading !== 'lazy' && !image.complete)",
                         script)

    def test_the_script_recognises_the_address_the_model_gives_an_avatar(self):
        script = self.fallback_script()
        with self.app.app_context():
            address = urlsplit(db.session.get(User, self.alice_id).avatar(70))
        self.assertIn("const AVATAR_HOST = 'gravatar.com';", script)
        self.assertIn("const AVATAR_PATH = '/avatar/';", script)
        self.assertTrue(address.hostname.endswith('gravatar.com'))
        self.assertTrue(address.path.startswith('/avatar/'))

    def test_a_post_image_stays_lazy_so_the_deadline_never_meets_it(self):
        with self.app.app_context():
            alice = db.session.get(User, self.alice_id)
            db.session.add(Post(body='hello there', author=alice,
                                gif_url='https://media.example.com/a.gif'))
            db.session.commit()
        html = self.get_html('/index')
        gif = re.search(r'<img[^>]*data-testid="post-gif-[^>]*>', html)
        self.assertIsNotNone(gif)
        self.assertIn('loading="lazy"', gif.group(0))


class PostFormTests(WebCase):
    def test_the_home_page_offers_the_content_warning_field(self):
        html = self.get_html('/index')
        self.assertIn('name="content_warning"', html)
        self.assertIn('Content warning (optional)', html)

    def test_only_the_home_page_renders_a_content_warning_input(self):
        self.assertEqual(
            self.get_html('/index').count('name="content_warning"'), 1)
        for url in ('/explore', '/user/bob', '/settings', '/bookmarks',
                    '/inbox'):
            self.assertNotIn('name="content_warning"', self.get_html(url),
                             url)

    def test_no_other_template_builds_a_content_warning_input(self):
        # The warning gate of a post (post/body/_warning.html) shows the text
        # and must not add a second input beside the one in index.html. The
        # only other field of that name is the author's edit form.
        templates = os.path.join(ROOT, 'app', 'templates')
        found = []
        for folder, _, names in os.walk(templates):
            for name in names:
                path = os.path.join(folder, name)
                with open(path, encoding='utf-8') as handle:
                    text = handle.read()
                if 'form.content_warning(' in text \
                        or 'name="content_warning"' in text:
                    found.append(os.path.relpath(path, templates))
        self.assertEqual(sorted(found), ['index.html', 'post_edit.html'])

    def test_a_content_warning_is_stored_trimmed(self):
        response = self.client.post('/index', data={
            'post': 'hello there', 'content_warning': '  spoilers  '})
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            post = db.session.scalar(sa.select(Post))
            self.assertEqual(post.content_warning, 'spoilers')

    def test_a_post_without_a_content_warning_stores_none(self):
        for data in ({'post': 'one'}, {'post': 'two', 'content_warning': ''},
                     {'post': 'three', 'content_warning': '   '}):
            self.assertEqual(self.client.post('/index', data=data)
                             .status_code, 302)
        with self.app.app_context():
            warnings = db.session.scalars(sa.select(Post.content_warning))
            self.assertEqual(list(warnings), [None, None, None])

    def test_a_content_warning_over_sixty_characters_is_refused(self):
        response = self.client.post('/index', data={
            'post': 'hello there', 'content_warning': 'x' * 61})
        self.assertEqual(response.status_code, 200)
        self.assertIn('is-invalid', response.get_data(as_text=True))
        self.assertEqual(self.count_posts(), 0)

    def test_a_content_warning_of_sixty_characters_is_kept(self):
        response = self.client.post('/index', data={
            'post': 'hello there', 'content_warning': 'x' * 60})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count_posts(), 1)

    def test_the_home_feed_still_lists_the_followed_posts(self):
        self.client.post('/index', data={'post': 'my own post'})
        html = self.get_html('/index')
        self.assertIn('my own post', html)


class PageStructureTests(WebCase):
    def add_bob_post(self, **fields):
        with self.app.app_context():
            post = Post(body='bob says hello', user_id=self.bob_id, **fields)
            db.session.add(post)
            db.session.commit()
            return post.id

    def test_a_post_still_renders_its_body_gif_and_report_link(self):
        post_id = self.add_bob_post(
            gif_url='https://media.giphy.com/media/x/giphy.gif')
        html = self.get_html('/explore')
        self.assertIn('<span id="post%d">bob says hello</span>' % post_id,
                      html)
        self.assertIn('data-testid="post-gif-%d"' % post_id, html)
        self.assertIn('data-testid="report-post-%d"' % post_id, html)
        self.assertIn('data-testid="bookmark-toggle-%d"' % post_id, html)

    def test_the_slot_fragments_exist(self):
        templates = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 'app', 'templates')
        for name in (
                'post/_body.html', 'post/_badges.html', 'post/_actions.html',
                'post/_why.html', 'post/actions/_like.html',
                'post/actions/_translate.html', 'post/body/_tags.html',
                'post/body/_warning.html', 'post/badges/_article.html',
                'post/badges/_bot.html', 'profile/_badges.html',
                'profile/_actions.html', 'profile/actions/_mute.html',
                '_feed_tabs.html', 'settings.html', 'settings/_mute.html',
                'settings/_digest.html', 'settings/_language.html'):
            self.assertTrue(os.path.exists(os.path.join(templates, name)),
                            name)

    def test_a_profile_still_renders(self):
        html = self.get_html('/user/bob')
        self.assertIn('bob', html)
        self.assertIn('Follow', html)

    def test_the_nav_links_come_once_after_events(self):
        html = self.get_html('/explore')
        order = [html.index('data-testid="%s"' % name) for name in (
            'nav-events', 'nav-trending', 'nav-articles', 'nav-agents',
            'nav-practice', 'nav-transparency')]
        self.assertEqual(order, sorted(order))
        for name in ('nav-trending', 'nav-articles', 'nav-agents',
                     'nav-practice', 'nav-settings'):
            self.assertEqual(html.count('data-testid="%s"' % name), 1, name)
        for href in ('/trending', '/articles', '/agents', '/practice',
                     '/settings'):
            self.assertIn('href="%s"' % href, html)

    def test_a_signed_out_visitor_sees_none_of_the_new_links(self):
        html = self.app.test_client().get('/auth/login').get_data(
            as_text=True)
        for name in ('nav-trending', 'nav-articles', 'nav-agents',
                     'nav-practice', 'nav-settings'):
            self.assertNotIn(name, html)


class PostRenderTests(WebCase):
    PAGES = (('alice', '/explore'), ('alice', '/user/bob'),
             ('root', '/explore'))

    def setUp(self):
        super().setUp()
        with self.app.app_context():
            root = User(username='root', email='root@example.com',
                        is_admin=True)
            root.set_password('cat')
            db.session.add(root)
            db.session.add_all([
                Post(body='bob says hello', user_id=self.bob_id,
                     language='es',
                     gif_url='https://media.giphy.com/media/x/giphy.gif'),
                Post(body='bob hides this', user_id=self.bob_id,
                     language='en', hidden=True)])
            db.session.commit()
        # Only the original _post.html and user.html are swapped in, and only
        # while the legacy side renders: the split side reads the real files of
        # the repo. index.html is not compared: it deliberately gains the
        # content_warning field (PostFormTests), so it cannot match main.
        self.overrides = {}
        self.app.jinja_loader = ChoiceLoader([
            DictLoader(self.overrides), self.app.jinja_loader])
        self.clients = {'alice': self.client, 'root': self.sign_in('root')}

    def render(self, name, url):
        self.app.jinja_env.cache.clear()
        return self.get_html(url, self.clients[name])

    def test_a_post_renders_byte_for_byte_as_before_the_split(self):
        for name, url in self.PAGES:
            split = self.render(name, url)
            self.overrides['_post.html'] = LEGACY_POST_TEMPLATE
            self.overrides['user.html'] = LEGACY_USER_TEMPLATE
            legacy = self.render(name, url)
            self.overrides.clear()
            self.assertEqual(split, legacy, (name, url))
            self.assertIn('bob says hello', split)

    def test_the_comparison_really_swaps_the_templates(self):
        """Without this, a swap that silently stopped working would make both
        sides of the byte comparison render the real files and still pass."""
        for template, name, url in (('_post.html', 'alice', '/explore'),
                                    ('user.html', 'alice', '/user/bob')):
            marker = 'SENTINEL-' + template
            real = self.render(name, url)
            self.assertNotIn(marker, real, template)
            self.overrides[template] = marker
            swapped = self.render(name, url)
            self.overrides.clear()
            self.assertIn(marker, swapped, template)
            self.assertNotEqual(real, swapped, template)
            self.assertEqual(self.render(name, url), real, template)
        self.overrides['_post.html'] = LEGACY_POST_TEMPLATE
        self.assertIn('bob says hello', self.render('alice', '/explore'))
        self.overrides.clear()

    def test_the_comparison_covers_the_gif_translate_and_admin_branches(self):
        with mock.patch('app.gemini.gemini_enabled', return_value=True):
            html = self.render('alice', '/explore')
        self.assertIn('data-testid="post-gif-', html)
        self.assertIn('data-testid="translate-post-', html)
        self.assertIn('data-testid="report-post-', html)
        self.assertNotIn('bob hides this', html)
        html = self.render('root', '/explore')
        self.assertIn('data-testid="unhide-post-', html)
        self.assertIn('data-testid="hide-post-', html)


class SettingsTests(WebCase):
    def test_a_signed_out_visitor_is_sent_to_login(self):
        response = self.app.test_client().get('/settings')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_with_every_section_empty_the_page_says_so(self):
        self.app.jinja_loader = ChoiceLoader([
            DictLoader({'settings/_mute.html': '',
                        'settings/_digest.html': '',
                        'settings/_sponsored.html': ''}),
            self.app.jinja_loader])
        html = self.get_html('/settings')
        self.assertIn('<h1>Settings</h1>', html)
        self.assertIn('data-testid="settings-empty"', html)
        for key in ('mute', 'digest', 'language', 'sponsored'):
            self.assertNotIn('data-testid="settings-%s"' % key, html)

    def test_a_section_with_content_gets_its_own_block(self):
        self.app.jinja_loader = ChoiceLoader([
            DictLoader({'settings/_mute.html': '<h2>Muted things</h2>',
                        'settings/_digest.html': ''}),
            self.app.jinja_loader])
        html = self.get_html('/settings')
        self.assertIn('data-testid="settings-mute"', html)
        self.assertIn('<h2>Muted things</h2>', html)
        self.assertNotIn('data-testid="settings-empty"', html)
        self.assertNotIn('data-testid="settings-digest"', html)


class StubRouteTests(WebCase):
    def test_every_web_stub_answers_501(self):
        for method, url in WEB_STUBS:
            response = getattr(self.client, method)(url)
            self.assertEqual(response.status_code, 501, url)

    def test_every_api_stub_answers_a_json_501(self):
        client = self.app.test_client()
        for method, url in API_STUBS:
            response = getattr(client, method)(url)
            self.assertEqual(response.status_code, 501, url)
            self.assertEqual(response.get_json(),
                             {'error': 'Not Implemented'}, url)

    def test_an_oversize_id_is_a_404_before_the_stub_answers(self):
        client = self.app.test_client()
        for method, url in API_STUBS:
            if '/1/' not in url:
                continue
            for too_big in (2 ** 63, 0):
                response = getattr(client, method)(
                    url.replace('/1/', '/%d/' % too_big))
                self.assertEqual(response.status_code, 404, url)
            largest = getattr(client, method)(
                url.replace('/1/', '/%d/' % (2 ** 63 - 1)))
            self.assertEqual(largest.status_code, 501, url)


class CliTests(WebCase):
    def setUp(self):
        super().setUp()
        self.runner = self.app.test_cli_runner()

    def test_jobs_list_prints_what_the_registry_returns(self):
        with mock.patch('app.jobs.list_jobs',
                        return_value=['digest', 'trending']):
            result = self.runner.invoke(args=['jobs', 'list'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.splitlines(), ['digest', 'trending'])

    def test_jobs_run_runs_the_named_job_and_prints_its_counts(self):
        with mock.patch('app.jobs.list_jobs',
                        return_value=['digest', 'trending']), \
                mock.patch('app.jobs.run_job',
                           return_value={'sent': 2, 'failed': 0}) as run:
            result = self.runner.invoke(args=['jobs', 'run', 'digest'])
        self.assertEqual(result.exit_code, 0, result.output)
        run.assert_called_once_with('digest')
        self.assertEqual(result.output.splitlines(),
                         ['sent: 2', 'failed: 0'])

    def test_jobs_run_says_so_when_there_is_no_result(self):
        with mock.patch('app.jobs.list_jobs', return_value=['digest']), \
                mock.patch('app.jobs.run_job', return_value=None):
            result = self.runner.invoke(args=['jobs', 'run', 'digest'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('digest: no result', result.output)

    def test_jobs_run_refuses_a_name_that_is_not_listed(self):
        with mock.patch('app.jobs.list_jobs', return_value=['digest']), \
                mock.patch('app.jobs.run_job') as run:
            result = self.runner.invoke(args=['jobs', 'run', 'nope'])
        self.assertEqual(result.exit_code, 2)
        self.assertIn('there is no job named nope', result.output)
        run.assert_not_called()

    def test_a_key_error_inside_a_job_is_not_a_missing_job(self):
        with mock.patch('app.jobs.list_jobs', return_value=['digest']), \
                mock.patch('app.jobs.run_job',
                           side_effect=KeyError('week_key')):
            result = self.runner.invoke(args=['jobs', 'run', 'digest'])
        self.assertIsInstance(result.exception, KeyError)
        self.assertNotEqual(result.exit_code, 0)
        self.assertNotIn('there is no job named', result.output)

    def test_backfill_tags_prints_the_counts(self):
        with mock.patch('app.feed.tags.backfill_tags',
                        return_value={'tagged': 4}):
            result = self.runner.invoke(args=['backfill-tags'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.output.splitlines(), ['tagged: 4'])


class MigrationCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        uri = 'sqlite:///' + os.path.join(self.directory.name, 'migration.db')

        class MigrationConfig(TestConfig):
            SQLALCHEMY_DATABASE_URI = uri

        self.app = create_app(MigrationConfig)

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        self.directory.cleanup()

    def migrate_to(self, revision):
        with self.app.app_context():
            db.engine.dispose()
            upgrade(directory=MIGRATIONS, revision=revision)

    def migrate_down_to(self, revision):
        with self.app.app_context():
            db.engine.dispose()
            downgrade(directory=MIGRATIONS, revision=revision)

    def run_sql(self, *statements):
        with self.app.app_context():
            db.engine.dispose()
            with db.engine.begin() as conn:
                for statement in statements:
                    params = {'now': NOW_TEXT} if ':now' in statement else {}
                    conn.execute(sa.text(statement), params)

    def select_row(self, statement):
        with self.app.app_context():
            db.engine.dispose()
            with db.engine.begin() as conn:
                return tuple(conn.execute(sa.text(statement)).one())

    def inspect(self):
        with self.app.app_context():
            db.engine.dispose()
            inspector = sa.inspect(db.engine)
            tables = set(inspector.get_table_names())
            columns = {name: {c['name']: c
                              for c in inspector.get_columns(name)}
                       for name in tables}
            indexes = {name: {i['name']: i['column_names']
                              for i in inspector.get_indexes(name)}
                       for name in tables}
            uniques = {name: {u['name']: u['column_names']
                              for u in inspector.get_unique_constraints(name)}
                       for name in tables}
            foreign_keys = {
                name: {f['name']: (f['constrained_columns'],
                                   f['referred_table'])
                       for f in inspector.get_foreign_keys(name)}
                for name in tables}
            return tables, columns, indexes, uniques, foreign_keys

    def test_there_is_a_single_head_on_top_of_the_ai_revision(self):
        config = AlembicConfig()
        config.set_main_option('script_location', MIGRATIONS)
        script = ScriptDirectory.from_config(config)
        self.assertEqual(script.get_heads(), [CREATOR_HEAD])
        self.assertEqual(script.get_revision(CREATOR_HEAD).down_revision,
                         FEED_HEAD)
        self.assertEqual(script.get_revision(FEED_HEAD).down_revision,
                         AI_HEAD)

    def test_upgrade_creates_every_table_and_column(self):
        self.migrate_to(AI_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertNotIn(name, tables)
        self.migrate_to(FEED_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertIn(name, tables)
            self.assertEqual(set(columns[name]),
                             set(db.metadata.tables[name].columns.keys()),
                             name)
        for name in USER_COLUMNS:
            self.assertIn(name, columns['user'])
        for name in POST_COLUMNS:
            self.assertIn(name, columns['post'])

    def test_the_constraints_indexes_and_foreign_keys_are_named(self):
        self.migrate_to(FEED_HEAD)
        _, _, indexes, uniques, foreign_keys = self.inspect()
        self.assertEqual(uniques['tag'], {'uq_tag_name': ['name']})
        self.assertEqual(uniques['digest'], {
            'uq_digest_token': ['token'],
            'uq_digest_user_id_week_key': ['user_id', 'week_key']})
        self.assertEqual(uniques['agent_draft'], {
            'uq_agent_draft_agent_id_slot_key': ['agent_id', 'slot_key']})
        self.assertEqual(uniques['muted_term'], {
            'uq_muted_term_user_id_kind_value':
                ['user_id', 'kind', 'value']})
        self.assertEqual(indexes['post_tag'],
                         {'ix_post_tag_tag_id': ['tag_id']})
        self.assertEqual(indexes['post_like'],
                         {'ix_post_like_post_id': ['post_id']})
        self.assertEqual(indexes['post']['ix_post_article_id'],
                         ['article_id'])
        self.assertEqual(indexes['article']['ix_article_companion_post_id'],
                         ['companion_post_id'])
        self.assertEqual(foreign_keys['post']['fk_post_article_id_article'],
                         (['article_id'], 'article'))
        self.assertEqual(foreign_keys['user']['fk_user_owner_id_user'],
                         (['owner_id'], 'user'))
        self.assertEqual(
            foreign_keys['article']['fk_article_companion_post_id_post'],
            (['companion_post_id'], 'post'))
        self.assertEqual(
            foreign_keys['practice_turn'],
            {'fk_practice_turn_room_id_practice_room':
                 (['room_id'], 'practice_room')})

    def test_the_server_defaults_match_the_model(self):
        self.migrate_to(FEED_HEAD)
        self.run_sql(
            'INSERT INTO "user" (id, username, email) '
            'VALUES (1, \'alice\', \'alice@example.com\')',
            'INSERT INTO post (id, body, timestamp, user_id) '
            'VALUES (1, \'hello\', :now, 1)',
            'INSERT INTO usage_counter (scope, subject_id, bucket) '
            'VALUES (\'translate\', 1, \'2026-12-07T10\')',
            'INSERT INTO digest (user_id, week_key, token) '
            'VALUES (1, \'2026-W49\', \'tok\')',
            'INSERT INTO article (author_id, slug) '
            'VALUES (1, \'a-post\')',
            'INSERT INTO agent (owner_id, user_id, name) '
            'VALUES (1, 1, \'helper\')',
            'INSERT INTO practice_room (user_id, role, level, language, '
            'length) VALUES '
            '(1, \'engineer\', \'junior\', \'en\', \'short\')',
            'INSERT INTO practice_report (room_id) VALUES (1)',
            'INSERT INTO post_like (user_id, post_id) VALUES (1, 1)',
            'INSERT INTO tag (id, name) VALUES (1, \'cats\')',
            'INSERT INTO tag_follow (user_id, tag_id) VALUES (1, 1)',
            'INSERT INTO muted_term (user_id, kind, value) '
            'VALUES (1, \'word\', \'spam\')',
            'INSERT INTO article_cta_click (article_id) VALUES (1)',
            'INSERT INTO article_revision (article_id, number) VALUES (1, 1)',
            'INSERT INTO post_edit (post_id, version, body) '
            'VALUES (1, 1, \'hello\')',
            'INSERT INTO post_translation (post_id, lang, text) '
            'VALUES (1, \'es\', \'hola\')',
            'INSERT INTO digest_open (digest_id) VALUES (1)',
            'INSERT INTO digest_click (digest_id, link_n) VALUES (1, 1)',
            'INSERT INTO cta_domain (domain) VALUES (\'example.com\')',
            'INSERT INTO content_plan (user_id, brief, status) '
            'VALUES (1, \'a brief\', \'ready\')',
            'INSERT INTO for_you_run (user_id) VALUES (1)',
            'INSERT INTO affinity (user_id, kind, ref_id) '
            'VALUES (1, \'author\', 1)',
            'INSERT INTO tag_summary (tag_id, text) VALUES (1, \'cats\')',
            'INSERT INTO user_mute (user_id, muted_user_id) VALUES (1, 1)',
            'INSERT INTO practice_share (room_id, token) '
            'VALUES (1, \'share\')',
            'INSERT INTO trending_entry (rank, tag_id, score, post_count) '
            'VALUES (1, 1, 1.0, 1)',
            'INSERT INTO gemini_call (feature, duration_ms, outcome) '
            'VALUES (\'translate\', 10, \'ok\')')
        for table in ('digest', 'article', 'agent', 'practice_room',
                      'practice_report', 'post_like', 'tag_follow',
                      'muted_term', 'article_cta_click', 'article_revision',
                      'post_edit', 'post_translation', 'digest_open',
                      'digest_click', 'cta_domain', 'content_plan', 'for_you_run', 'affinity',
                      'tag_summary', 'user_mute', 'practice_share',
                      'trending_entry', 'gemini_call'):
            for column in self.timestamp_columns(table):
                self.assertRegex(
                    self.select_row(
                        'SELECT "%s" FROM %s' % (column, table))[0],
                    r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d', (table, column))
        self.assertEqual(self.select_row(
            'SELECT timezone, show_cw_always, digest_enabled, digest_day, '
            'is_bot, practice_quota, owner_id, preferred_language, '
            'avatar_gif_url FROM "user"'),
            ('UTC', 0, 0, 1, 0, None, None, None, None))
        self.assertEqual(self.select_row(
            'SELECT content_warning, edited_at, article_id FROM post'),
            (None, None, None))
        self.assertEqual(self.select_row('SELECT count FROM usage_counter'),
                         (0,))
        self.assertEqual(self.select_row('SELECT status FROM digest'),
                         ('sending',))
        self.assertEqual(self.select_row(
            'SELECT title, body_md, status, companion_held FROM article'),
            ('', '', 'draft', 0))
        self.assertEqual(self.select_row(
            'SELECT persona, avoid_json, hashtags_json, schedule_json, '
            'mode, status, approved_count FROM agent'),
            ('', '[]', '[]', '{}', 'human', 'active', 0))
        self.assertEqual(self.select_row(
            'SELECT status, source, skills_json FROM practice_room'),
            ('open', 'ai', '[]'))
        self.assertEqual(self.select_row(
            'SELECT status, attempts, skills_json FROM practice_report'),
            ('pending', 0, '[]'))

    def timestamp_columns(self, table):
        """The NOT NULL timestamp columns of `table` that the model gives a
        database default."""
        return [column.name for column in db.metadata.tables[table].columns
                if isinstance(column.type, sa.DateTime)
                and not column.nullable]

    def test_every_not_null_timestamp_has_a_server_default(self):
        self.migrate_to(FEED_HEAD)
        _, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            for column in columns[name].values():
                if isinstance(column['type'], sa.DateTime) \
                        and not column['nullable']:
                    self.assertIsNotNone(column['default'],
                                         (name, column['name']))

    def test_the_long_messages_are_text_columns(self):
        self.migrate_to(FEED_HEAD)
        _, columns, _, _, _ = self.inspect()
        for table, column in TEXT_COLUMNS:
            self.assertIsInstance(columns[table][column]['type'], sa.Text,
                                  (table, column))

    def test_the_migrated_schema_indexes_the_lookups_postgresql_skips(self):
        self.migrate_to(FEED_HEAD)
        with self.app.app_context():
            db.engine.dispose()
            inspector = sa.inspect(db.engine)
            reflected = {
                table: {i['name']: (i['column_names'], bool(i['unique']))
                        for i in inspector.get_indexes(table)}
                for table, _, _ in NEW_INDEXES}
            for_you_uniques = inspector.get_unique_constraints('for_you_entry')
            for_you_key = inspector.get_pk_constraint('for_you_entry')
        for table, name, columns in NEW_INDEXES:
            self.assertEqual(reflected[table].get(name), (columns, False),
                             (table, name))
            self.assertLessEqual(len(name), 63, name)
        self.assertEqual(reflected['for_you_entry'],
                         {'ix_for_you_entry_post_id': (['post_id'], False)})
        self.assertEqual(for_you_uniques, [])
        self.assertEqual(for_you_key['constrained_columns'],
                         ['user_id', 'rank'])

    def test_the_migrated_usage_bucket_has_room_for_a_window_prefix(self):
        self.migrate_to(FEED_HEAD)
        _, columns, _, _, _ = self.inspect()
        bucket = columns['usage_counter']['bucket']
        self.assertEqual(bucket['type'].length, BUCKET_LENGTH)
        self.assertFalse(bucket['nullable'])

    def test_every_foreign_key_acts_on_delete_as_the_model_does(self):
        self.migrate_to(FEED_HEAD)
        with self.app.app_context():
            db.engine.dispose()
            inspector = sa.inspect(db.engine)
            reflected = {name: {f['name']: f['options'].get('ondelete')
                                for f in inspector.get_foreign_keys(name)}
                         for name in NEW_TABLES + ('user', 'post')}
        added = {'user': ('fk_user_owner_id_user',),
                 'post': ('fk_post_article_id_article',)}
        for name in NEW_TABLES + ('user', 'post'):
            for constraint in db.metadata.tables[name].foreign_key_constraints:
                if name in added and constraint.name not in added[name]:
                    continue
                self.assertIn(constraint.name, reflected[name], name)
                self.assertEqual(reflected[name][constraint.name],
                                 constraint.ondelete,
                                 (name, constraint.name))
        for name in NEW_TABLES:
            for fk_name, action in reflected[name].items():
                self.assertIn(action, ('CASCADE', 'SET NULL'),
                              (name, fk_name))
        self.assertEqual(reflected['user']['fk_user_owner_id_user'],
                         'SET NULL')
        self.assertEqual(reflected['post']['fk_post_article_id_article'],
                         'SET NULL')

    def delete_with_foreign_keys_on(self, *statements):
        with self.app.app_context():
            db.engine.dispose()
            with db.engine.connect() as connection:
                connection.exec_driver_sql('PRAGMA foreign_keys=ON')
                for statement in statements:
                    params = {'now': NOW_TEXT} if ':now' in statement else {}
                    connection.execute(sa.text(statement), params)
                connection.commit()

    def seed_rows(self):
        self.run_sql(
            'INSERT INTO "user" (id, username, email) VALUES '
            '(1, \'alice\', \'alice@example.com\'), '
            '(2, \'bob\', \'bob@example.com\')',
            'INSERT INTO post (id, body, timestamp, user_id) '
            'VALUES (1, \'hello\', :now, 1)',
            'INSERT INTO tag (id, name, trend_blocked_by_id) '
            'VALUES (1, \'cats\', 2)',
            'INSERT INTO post_tag (post_id, tag_id) VALUES (1, 1)',
            'INSERT INTO post_like (user_id, post_id) VALUES (2, 1)',
            'INSERT INTO tag_follow (user_id, tag_id) VALUES (2, 1)',
            'INSERT INTO article (id, author_id, slug, companion_post_id) '
            'VALUES (1, 2, \'big-news\', 1)',
            'UPDATE post SET article_id = 1 WHERE id = 1',
            'INSERT INTO cta_domain (domain, added_by_id) '
            'VALUES (\'example.com\', 2)')

    def test_a_post_can_be_deleted_from_the_migrated_schema(self):
        self.migrate_to(FEED_HEAD)
        self.seed_rows()
        self.delete_with_foreign_keys_on('DELETE FROM post WHERE id = 1')
        self.assertEqual(self.select_row(
            'SELECT (SELECT count(*) FROM post_tag), '
            '(SELECT count(*) FROM post_like), '
            '(SELECT companion_post_id FROM article WHERE id = 1), '
            '(SELECT count(*) FROM tag)'), (0, 0, None, 1))

    def test_an_article_can_be_deleted_from_the_migrated_schema(self):
        self.migrate_to(FEED_HEAD)
        self.seed_rows()
        self.delete_with_foreign_keys_on('DELETE FROM article WHERE id = 1')
        self.assertEqual(self.select_row(
            'SELECT article_id FROM post WHERE id = 1'), (None,))

    def test_a_user_can_be_deleted_from_the_migrated_schema(self):
        self.migrate_to(FEED_HEAD)
        self.seed_rows()
        self.delete_with_foreign_keys_on('DELETE FROM "user" WHERE id = 2')
        self.assertEqual(self.select_row(
            'SELECT (SELECT count(*) FROM post_like), '
            '(SELECT count(*) FROM tag_follow), '
            '(SELECT count(*) FROM article), '
            '(SELECT trend_blocked_by_id FROM tag WHERE id = 1), '
            '(SELECT added_by_id FROM cta_domain), '
            '(SELECT count(*) FROM post)'), (0, 0, 0, None, None, 1))

    def test_downgrade_drops_what_it_added_and_keeps_the_rows(self):
        self.migrate_to(AI_HEAD)
        self.run_sql(
            'INSERT INTO "user" (id, username, email) '
            'VALUES (1, \'alice\', \'alice@example.com\')',
            'INSERT INTO post (id, body, timestamp, user_id) '
            'VALUES (1, \'hello\', :now, 1)')
        self.migrate_to(FEED_HEAD)
        self.migrate_down_to(AI_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertNotIn(name, tables)
        for name in USER_COLUMNS:
            self.assertNotIn(name, columns['user'])
        for name in POST_COLUMNS:
            self.assertNotIn(name, columns['post'])
        names = ', '.join("'%s'" % name for _, name, _ in NEW_INDEXES)
        self.assertEqual(self.select_row(
            "SELECT count(*) FROM sqlite_master WHERE type = 'index' "
            'AND name IN (%s)' % names), (0,))
        self.assertEqual(self.select_row('SELECT username FROM "user"'),
                         ('alice',))
        self.assertEqual(self.select_row('SELECT body FROM post'),
                         ('hello',))

    def test_upgrade_after_a_downgrade_works_again(self):
        self.migrate_to(FEED_HEAD)
        self.migrate_down_to(AI_HEAD)
        self.migrate_to(FEED_HEAD)
        tables, columns, _, _, _ = self.inspect()
        for name in NEW_TABLES:
            self.assertIn(name, tables)
        for name in USER_COLUMNS:
            self.assertIn(name, columns['user'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
