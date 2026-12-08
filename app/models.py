from datetime import date, datetime, timezone, timedelta
from hashlib import md5
import json
import secrets
from time import time
from typing import Optional
import sqlalchemy as sa
import sqlalchemy.orm as so
from flask import current_app, url_for
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash
import jwt
import pytz
import redis
import rq
from app import db, login
from app.messaging.rules import BODY_MAX
from app.moderation import utcnow
from app.events.rules import PLACE_MAX, TITLE_MAX
from app.moderation.rules import (
    APPEAL_NOTE_MAX, AUDIT_ACTIONS, NOTICE_KINDS, REPORT_NOTE_MAX)
from app.search import add_to_index, remove_from_index, query_index

# How many rows `flask reindex-posts` writes between two reads of the table.
REINDEX_BATCH = 500


class SearchableMixin:
    @classmethod
    def search(cls, expression, page, per_page, include_hidden=False,
               extra_filter=None):
        ids, total = query_index(cls.__tablename__, expression, page, per_page,
                                 cls.__searchable__, include_hidden,
                                 extra_filter)
        if total == 0:
            return [], 0
        when = []
        for i in range(len(ids)):
            when.append((ids[i], i))
        query = sa.select(cls).where(cls.id.in_(ids)).order_by(
            db.case(*when, value=cls.id))
        if not include_hidden:
            query = query.where(cls.hidden == False)
        return db.session.scalars(query), total

    @classmethod
    def before_commit(cls, session):
        session._changes = {
            'add': list(session.new),
            'update': list(session.dirty),
            'delete': list(session.deleted)
        }

    @classmethod
    def after_commit(cls, session):
        for obj in session._changes['add']:
            if isinstance(obj, SearchableMixin):
                add_to_index(obj.__tablename__, obj)
        for obj in session._changes['update']:
            if isinstance(obj, SearchableMixin):
                add_to_index(obj.__tablename__, obj)
        for obj in session._changes['delete']:
            if isinstance(obj, SearchableMixin):
                remove_from_index(obj.__tablename__, obj)
        session._changes = None

    @classmethod
    def reindex(cls, batch_size=None):
        """Rewrite the search document of every row, `batch_size` rows (by
        default REINDEX_BATCH) at a time in id order. Returns (indexed,
        failures): the number of documents written, and one (first id, last
        id, error name) for each batch that stopped on an error. A failed
        batch is left where it stopped and the next one is done, so a run
        that met an Elasticsearch error is repeated to write what is missing:
        a document is written under the id of its row, so a repeat is safe."""
        batch_size = batch_size or REINDEX_BATCH
        indexed = 0
        failures = []
        last_id = 0
        while True:
            batch = db.session.scalars(
                sa.select(cls).where(cls.id > last_id).order_by(cls.id)
                .limit(batch_size)).all()
            if not batch:
                return indexed, failures
            last_id = batch[-1].id
            first_id = batch[0].id
            try:
                for obj in batch:
                    add_to_index(cls.__tablename__, obj)
                    indexed += 1
            except Exception as error:
                failures.append((first_id, last_id, type(error).__name__))


db.event.listen(db.session, 'before_commit', SearchableMixin.before_commit)
db.event.listen(db.session, 'after_commit', SearchableMixin.after_commit)


class PaginatedAPIMixin(object):
    @staticmethod
    def collection_dict(resources, items, page, per_page, endpoint, **kwargs):
        return {
            'items': items,
            '_meta': {
                'page': page,
                'per_page': per_page,
                'total_pages': resources.pages,
                'total_items': resources.total
            },
            '_links': {
                'self': url_for(endpoint, page=page, per_page=per_page,
                                **kwargs),
                'next': url_for(endpoint, page=page + 1, per_page=per_page,
                                **kwargs) if resources.has_next else None,
                'prev': url_for(endpoint, page=page - 1, per_page=per_page,
                                **kwargs) if resources.has_prev else None
            }
        }

    @staticmethod
    def to_collection_dict(query, page, per_page, endpoint, **kwargs):
        resources = db.paginate(query, page=page, per_page=per_page,
                                error_out=False)
        return PaginatedAPIMixin.collection_dict(
            resources, [item.to_dict() for item in resources.items], page,
            per_page, endpoint, **kwargs)


followers = sa.Table(
    'followers',
    db.metadata,
    sa.Column('follower_id', sa.Integer, sa.ForeignKey('user.id'),
              primary_key=True),
    sa.Column('followed_id', sa.Integer, sa.ForeignKey('user.id'),
              primary_key=True)
)

event_cohost = sa.Table(
    'event_cohost',
    db.metadata,
    sa.Column('event_id', sa.Integer, sa.ForeignKey('event.id'),
              primary_key=True),
    sa.Column('user_id', sa.Integer, sa.ForeignKey('user.id'),
              primary_key=True)
)


class User(PaginatedAPIMixin, UserMixin, db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    username: so.Mapped[str] = so.mapped_column(sa.String(64), index=True,
                                                unique=True)
    email: so.Mapped[str] = so.mapped_column(sa.String(120), index=True,
                                             unique=True)
    password_hash: so.Mapped[Optional[str]] = so.mapped_column(sa.String(256))
    about_me: so.Mapped[Optional[str]] = so.mapped_column(sa.String(140))
    last_seen: so.Mapped[Optional[datetime]] = so.mapped_column(
        default=lambda: datetime.now(timezone.utc))
    last_message_read_time: so.Mapped[Optional[datetime]]
    token: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(32), index=True, unique=True)
    token_expiration: so.Mapped[Optional[datetime]]
    is_admin: so.Mapped[bool] = so.mapped_column(default=False,
                                                 server_default=sa.false())
    country: so.Mapped[Optional[str]] = so.mapped_column(sa.String(2))
    is_moderator: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    posting_blocked_until: so.Mapped[Optional[datetime]]
    message_privacy: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='follow_back', server_default='follow_back')
    timezone: so.Mapped[str] = so.mapped_column(
        sa.String(64), default='UTC', server_default='UTC')
    preferred_language: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(8))
    show_cw_always: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    digest_enabled: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    digest_day: so.Mapped[int] = so.mapped_column(
        default=1, server_default='1')
    practice_quota: so.Mapped[Optional[int]]
    is_bot: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    owner_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey('user.id', name='fk_user_owner_id_user',
                      ondelete='SET NULL'))
    avatar_gif_url: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(512))
    is_creator: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    creator_terms_at: so.Mapped[Optional[datetime]]
    brand_status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='none', server_default='none')
    brand_name: so.Mapped[Optional[str]] = so.mapped_column(sa.String(80))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    email_insights: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())

    posts: so.WriteOnlyMapped['Post'] = so.relationship(
        back_populates='author')
    following: so.WriteOnlyMapped['User'] = so.relationship(
        secondary=followers, primaryjoin=(followers.c.follower_id == id),
        secondaryjoin=(followers.c.followed_id == id),
        back_populates='followers')
    followers: so.WriteOnlyMapped['User'] = so.relationship(
        secondary=followers, primaryjoin=(followers.c.followed_id == id),
        secondaryjoin=(followers.c.follower_id == id),
        back_populates='following')
    messages_sent: so.WriteOnlyMapped['Message'] = so.relationship(
        foreign_keys='Message.sender_id', back_populates='author')
    messages_received: so.WriteOnlyMapped['Message'] = so.relationship(
        foreign_keys='Message.recipient_id', back_populates='recipient')
    notifications: so.WriteOnlyMapped['Notification'] = so.relationship(
        back_populates='user')
    tasks: so.WriteOnlyMapped['Task'] = so.relationship(back_populates='user')
    bookmarks: so.WriteOnlyMapped['Bookmark'] = so.relationship(
        back_populates='user')

    def __repr__(self):
        return '<User {}>'.format(self.username)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        if not self.password_hash:
            return False
        return check_password_hash(self.password_hash, password)

    def claim_first_admin(self):
        db.session.flush()
        other_user_id = db.session.scalar(
            sa.select(User.id).where(User.id != self.id).limit(1))
        if other_user_id is None:
            self.is_admin = True

    def can_moderate(self):
        return bool(self.is_admin or self.is_moderator)

    def is_posting_blocked(self):
        return (self.posting_blocked_until is not None
                and self.posting_blocked_until > utcnow())

    def unread_notice_count(self):
        query = sa.select(sa.func.count()).select_from(Notice).where(
            Notice.user_id == self.id, Notice.read_at.is_(None))
        return db.session.scalar(query)

    def avatar(self, size):
        if self.avatar_gif_url:
            return self.avatar_gif_url
        digest = md5(self.email.lower().encode('utf-8')).hexdigest()
        return f'https://www.gravatar.com/avatar/{digest}?d=identicon&s={size}'

    def effective_timezone(self):
        """The time zone this user's days are cut in.

        A stored zone other than 'UTC' wins when pytz knows it. 'UTC' is the
        default, so it is read as "never chose one", and so is a stored name
        that is not a zone: the first zone of the profile country applies
        when it has one, else 'UTC'. A user who explicitly picks UTC and has
        a country therefore gets that country's zone.
        """
        if self.timezone and self.timezone != 'UTC' \
                and self.timezone in pytz.all_timezones_set:
            return self.timezone
        zones = pytz.country_timezones.get(self.country) \
            if self.country else None
        return zones[0] if zones else 'UTC'

    def follow(self, user):
        if not self.is_following(user):
            self.following.add(user)
            from app.feed.signals import record_signal
            record_signal(self.id, 'follow_author', author_id=user.id)
            from app.analytics import hooks
            hooks.follow_changed('follow', user, self)

    def unfollow(self, user):
        if self.is_following(user):
            self.following.remove(user)
            from app.analytics import hooks
            hooks.follow_changed('unfollow', user, self)

    def is_following(self, user):
        query = self.following.select().where(User.id == user.id)
        return db.session.scalar(query) is not None

    def followers_count(self):
        query = sa.select(sa.func.count()).select_from(
            self.followers.select().subquery())
        return db.session.scalar(query)

    def following_count(self):
        query = sa.select(sa.func.count()).select_from(
            self.following.select().subquery())
        return db.session.scalar(query)

    def following_posts(self, include_hidden=False):
        Author = so.aliased(User)
        Follower = so.aliased(User)
        query = (
            sa.select(Post)
            .join(Post.author.of_type(Author))
            .join(Author.followers.of_type(Follower), isouter=True)
            .where(sa.or_(
                Follower.id == self.id,
                Author.id == self.id,
            ))
            .group_by(Post)
            .order_by(Post.timestamp.desc())
        )
        if not include_hidden:
            query = query.where(Post.hidden == False)
        return query

    def get_bookmark(self, post_id):
        query = sa.select(Bookmark).where(Bookmark.user_id == self.id,
                                          Bookmark.post_id == post_id)
        return db.session.scalar(query)

    def add_bookmark(self, post):
        bookmark = self.get_bookmark(post.id)
        if bookmark is None:
            bookmark = Bookmark(user=self, post=post)
            db.session.add(bookmark)
            from app.feed.signals import record_signal
            record_signal(self.id, 'bookmark', post=post)
        return bookmark

    def remove_bookmark(self, post):
        bookmark = self.get_bookmark(post.id)
        if bookmark is None:
            return False
        db.session.delete(bookmark)
        return True

    def bookmarked_posts(self, include_hidden=False):
        query = (
            sa.select(Post)
            .join(Bookmark, Bookmark.post_id == Post.id)
            .where(Bookmark.user_id == self.id)
            .order_by(Bookmark.timestamp.desc(), Bookmark.post_id.desc())
        )
        if not include_hidden:
            query = query.where(Post.hidden == False)
        return query

    def bookmarked_post_ids(self, post_ids):
        post_ids = list(post_ids)
        if not post_ids:
            return set()
        query = sa.select(Bookmark.post_id).where(
            Bookmark.user_id == self.id, Bookmark.post_id.in_(post_ids))
        return set(db.session.scalars(query))

    def get_reset_password_token(self, expires_in=600):
        return jwt.encode(
            {'reset_password': self.id, 'exp': time() + expires_in},
            current_app.config['SECRET_KEY'], algorithm='HS256')

    @staticmethod
    def verify_reset_password_token(token):
        try:
            id = jwt.decode(token, current_app.config['SECRET_KEY'],
                            algorithms=['HS256'])['reset_password']
        except Exception:
            return
        return db.session.get(User, id)

    def unread_message_count(self):
        other_id = sa.case(
            (Conversation.user_low_id == self.id, Conversation.user_high_id),
            else_=Conversation.user_low_id)
        blocked_by_me = sa.exists().where(
            UserBlock.blocker_id == self.id,
            UserBlock.blocked_id == other_id).correlate(Conversation)
        query = (
            sa.select(sa.func.count())
            .select_from(DirectMessage)
            .join(Conversation,
                  Conversation.id == DirectMessage.conversation_id)
            .join(ConversationParticipant, sa.and_(
                ConversationParticipant.conversation_id == Conversation.id,
                ConversationParticipant.user_id == self.id))
            .where(
                DirectMessage.sender_id != self.id,
                DirectMessage.seen_at.is_(None),
                DirectMessage.deleted_at.is_(None),
                sa.or_(ConversationParticipant.cleared_at.is_(None),
                       DirectMessage.created_at
                       > ConversationParticipant.cleared_at),
                ~blocked_by_me)
        )
        return db.session.scalar(query)

    def latest_notification_time(self):
        """When this user's newest notification was stored, 0 when they have
        none. A page shows the message count and the task progress itself, so
        its poll asks only for the notifications newer than this."""
        query = sa.select(sa.func.max(Notification.timestamp)).where(
            Notification.user_id == self.id)
        return db.session.scalar(query) or 0.0

    def add_notification(self, name, data):
        db.session.execute(self.notifications.delete().where(
            Notification.name == name))
        n = Notification(name=name, payload_json=json.dumps(data), user=self)
        db.session.add(n)
        return n

    def launch_task(self, name, description, *args, **kwargs):
        rq_job = current_app.task_queue.enqueue(f'app.tasks.{name}', self.id,
                                                *args, **kwargs)
        task = Task(id=rq_job.get_id(), name=name, description=description,
                    user=self)
        db.session.add(task)
        return task

    def get_tasks_in_progress(self):
        query = self.tasks.select().where(Task.complete == False)
        return db.session.scalars(query)

    def get_task_in_progress(self, name):
        query = self.tasks.select().where(Task.name == name,
                                          Task.complete == False)
        return db.session.scalar(query)

    def posts_count(self):
        query = sa.select(sa.func.count()).select_from(
            self.posts.select().subquery())
        return db.session.scalar(query)

    def to_dict(self, include_email=False):
        data = {
            'id': self.id,
            'username': self.username,
            'last_seen': self.last_seen.replace(
                tzinfo=timezone.utc).isoformat(),
            'about_me': self.about_me,
            'country': self.country,
            'post_count': self.posts_count(),
            'follower_count': self.followers_count(),
            'following_count': self.following_count(),
            '_links': {
                'self': url_for('api.get_user', id=self.id),
                'followers': url_for('api.get_followers', id=self.id),
                'following': url_for('api.get_following', id=self.id),
                'avatar': self.avatar(128)
            }
        }
        if include_email:
            data['email'] = self.email
        return data

    def from_dict(self, data, new_user=False):
        for field in ['username', 'email', 'about_me']:
            if field in data:
                setattr(self, field, data[field])
        if new_user and 'password' in data:
            self.set_password(data['password'])

    def get_token(self, expires_in=3600):
        now = datetime.now(timezone.utc)
        if self.token and self.token_expiration.replace(
                tzinfo=timezone.utc) > now + timedelta(seconds=60):
            return self.token
        self.token = secrets.token_hex(16)
        self.token_expiration = now + timedelta(seconds=expires_in)
        db.session.add(self)
        return self.token

    def revoke_token(self):
        self.token_expiration = datetime.now(timezone.utc) - timedelta(
            seconds=1)

    @staticmethod
    def check_token(token):
        user = db.session.scalar(sa.select(User).where(User.token == token))
        if user is None or user.token_expiration.replace(
                tzinfo=timezone.utc) < datetime.now(timezone.utc):
            return None
        return user


@login.user_loader
def load_user(id):
    return db.session.get(User, int(id))


class Post(SearchableMixin, db.Model):
    __searchable__ = ['body']
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    body: so.Mapped[str] = so.mapped_column(sa.String(140))
    timestamp: so.Mapped[datetime] = so.mapped_column(
        index=True, default=lambda: datetime.now(timezone.utc))
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                               index=True)
    language: so.Mapped[Optional[str]] = so.mapped_column(sa.String(5))
    hidden: so.Mapped[bool] = so.mapped_column(default=False,
                                               server_default=sa.false())
    gif_url: so.Mapped[Optional[str]] = so.mapped_column(sa.String(512))
    moderation_status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='visible', server_default='visible')
    removal_decision_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey('decision.id', use_alter=True,
                      name='fk_post_removal_decision_id_decision'))
    event_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey('event.id', name='fk_post_event_id_event',
                      ondelete='SET NULL'))
    content_warning: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(60))
    edited_at: so.Mapped[Optional[datetime]]
    article_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey('article.id', use_alter=True,
                      name='fk_post_article_id_article',
                      ondelete='SET NULL'), index=True)
    required_tier_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey('tier.id', name='fk_post_required_tier_id_tier',
                      ondelete='RESTRICT'), index=True)
    sponsor_offer_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey('offer.id', name='fk_post_sponsor_offer_id_offer',
                      ondelete='RESTRICT'), index=True)

    author: so.Mapped[User] = so.relationship(back_populates='posts')
    removal_decision: so.Mapped[Optional['Decision']] = so.relationship(
        foreign_keys=[removal_decision_id], post_update=True)
    event: so.Mapped[Optional['Event']] = so.relationship()

    @classmethod
    def visible_to(cls, viewer):
        if getattr(viewer, 'is_admin', False):
            return sa.true()
        return cls.hidden == False

    @classmethod
    def search(cls, expression, page, per_page, include_hidden=False,
               viewer=None):
        """The posts of one page of hits, without the ones `viewer` cannot
        read: a subscriber-only post is never matched by its text, and an
        anonymous `viewer` (None) reads only the posts open to everyone. The
        index is always asked to leave those posts out (a document that does
        not say whether its post is locked matches nothing), so `total`
        counts only hits the viewer may read and the page links cannot
        reveal a locked post. Hits are checked again against the database as
        well, and a post that is locked all the same is dropped and taken off
        `total`, which can leave a page shorter than `per_page`."""
        from app.creator import gating
        posts, total = super().search(
            expression, page, per_page, include_hidden,
            gating.search_filter(viewer))
        posts = list(posts)
        readable = [post for post in posts
                    if not gating.locked_for(post, viewer)]
        return readable, max(0, total - (len(posts) - len(readable)))

    def __repr__(self):
        return '<Post {}>'.format(self.body)


class Bookmark(PaginatedAPIMixin, db.Model):
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                               primary_key=True)
    post_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(Post.id),
                                               primary_key=True)
    timestamp: so.Mapped[datetime] = so.mapped_column(
        index=True, default=lambda: datetime.now(timezone.utc))

    user: so.Mapped[User] = so.relationship(back_populates='bookmarks')
    post: so.Mapped[Post] = so.relationship()

    def to_dict(self):
        from app.creator import gating
        from app.post_view import post_json
        locked = gating.locked_for(self.post, self.user)
        return {
            'post_id': self.post_id,
            'bookmarked_at': self.timestamp.replace(
                tzinfo=timezone.utc).isoformat(),
            'post': {**post_json(self.post, self.user),
                     'content_warning': (
                         None if locked else self.post.content_warning)}
        }


class Message(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    sender_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                                 index=True)
    recipient_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                                    index=True)
    body: so.Mapped[str] = so.mapped_column(sa.String(140))
    timestamp: so.Mapped[datetime] = so.mapped_column(
        index=True, default=lambda: datetime.now(timezone.utc))

    author: so.Mapped[User] = so.relationship(
        foreign_keys='Message.sender_id',
        back_populates='messages_sent')
    recipient: so.Mapped[User] = so.relationship(
        foreign_keys='Message.recipient_id',
        back_populates='messages_received')

    def __repr__(self):
        return '<Message {}>'.format(self.body)


class Conversation(db.Model):
    __table_args__ = (
        sa.CheckConstraint('user_low_id < user_high_id',
                           name='ck_conversation_user_low_id_lt_user_high_id'),
        sa.UniqueConstraint('user_low_id', 'user_high_id',
                            name='uq_conversation_user_low_id_user_high_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_low_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_conversation_user_low_id_user'))
    user_high_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_conversation_user_high_id_user'))
    created_by_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_conversation_created_by_id_user'))
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    last_message_at: so.Mapped[Optional[datetime]] = so.mapped_column(
        index=True)

    participants: so.Mapped[list['ConversationParticipant']] = (
        so.relationship(back_populates='conversation',
                        cascade='all, delete-orphan'))
    messages: so.WriteOnlyMapped['DirectMessage'] = so.relationship(
        back_populates='conversation')

    @classmethod
    def pair_ids(cls, a, b):
        if a == b:
            raise ValueError('a conversation needs two different users')
        return (a, b) if a < b else (b, a)

    def other_user(self, viewer):
        if viewer.id == self.user_low_id:
            return db.session.get(User, self.user_high_id)
        if viewer.id == self.user_high_id:
            return db.session.get(User, self.user_low_id)
        raise ValueError('the viewer is not in this conversation')


class ConversationParticipant(db.Model):
    conversation_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(
            Conversation.id,
            name='fk_conversation_participant_conversation_id_conversation'),
        primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id,
                      name='fk_conversation_participant_user_id_user'),
        primary_key=True)
    cleared_at: so.Mapped[Optional[datetime]]

    conversation: so.Mapped[Conversation] = so.relationship(
        back_populates='participants')
    user: so.Mapped[User] = so.relationship()


class DirectMessage(db.Model):
    __table_args__ = (
        sa.Index('ix_direct_message_conversation_id_created_at',
                 'conversation_id', 'created_at'),
        sa.Index('ix_direct_message_sender_id_created_at',
                 'sender_id', 'created_at'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    conversation_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Conversation.id,
                      name='fk_direct_message_conversation_id_conversation'),
        index=True)
    sender_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_direct_message_sender_id_user'))
    body: so.Mapped[str] = so.mapped_column(
        sa.String(BODY_MAX), default='', server_default='')
    gif_url: so.Mapped[Optional[str]] = so.mapped_column(sa.String(512))
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    seen_at: so.Mapped[Optional[datetime]]
    deleted_at: so.Mapped[Optional[datetime]]
    deleted_by_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_direct_message_deleted_by_id_user'))

    sender: so.Mapped[User] = so.relationship(foreign_keys=[sender_id])
    conversation: so.Mapped[Conversation] = so.relationship(
        back_populates='messages')
    image: so.Mapped[Optional['DirectMessageImage']] = so.relationship(
        back_populates='message', uselist=False,
        cascade='all, delete-orphan')


class DirectMessageImage(db.Model):
    message_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(
            DirectMessage.id, ondelete='CASCADE',
            name='fk_direct_message_image_message_id_direct_message'),
        primary_key=True)
    mime: so.Mapped[str] = so.mapped_column(sa.String(32))
    width: so.Mapped[int]
    height: so.Mapped[int]
    data: so.Mapped[bytes] = so.mapped_column(sa.LargeBinary)

    message: so.Mapped[DirectMessage] = so.relationship(
        back_populates='image')


class UserBlock(db.Model):
    blocker_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_user_block_blocker_id_user'),
        primary_key=True)
    blocked_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_user_block_blocked_id_user'),
        primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)

    blocker: so.Mapped[User] = so.relationship(foreign_keys=[blocker_id])
    blocked: so.Mapped[User] = so.relationship(foreign_keys=[blocked_id])


class MessageDecision(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    message_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(DirectMessage.id,
                      name='fk_message_decision_message_id_direct_message'))
    moderator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_message_decision_moderator_id_user'))
    action: so.Mapped[str] = so.mapped_column(sa.String(16))
    reason: so.Mapped[Optional[str]] = so.mapped_column(sa.String(32))
    note: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)

    message: so.Mapped[Optional[DirectMessage]] = so.relationship()
    moderator: so.Mapped[User] = so.relationship()


class MessageReport(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('reporter_id', 'message_id',
                            name='uq_message_report_reporter_id_message_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    message_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(DirectMessage.id,
                      name='fk_message_report_message_id_direct_message'))
    reporter_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_message_report_reporter_id_user'))
    reason: so.Mapped[str] = so.mapped_column(sa.String(32))
    note: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(REPORT_NOTE_MAX))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='open', server_default='open')
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    decided_at: so.Mapped[Optional[datetime]]
    decision_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(MessageDecision.id,
                      name='fk_message_report_decision_id_message_decision'))

    message: so.Mapped[Optional[DirectMessage]] = so.relationship()
    reporter: so.Mapped[User] = so.relationship()
    decision: so.Mapped[Optional[MessageDecision]] = so.relationship()


class Notification(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    name: so.Mapped[str] = so.mapped_column(sa.String(128), index=True)
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                               index=True)
    timestamp: so.Mapped[float] = so.mapped_column(index=True, default=time)
    payload_json: so.Mapped[str] = so.mapped_column(sa.Text)

    user: so.Mapped[User] = so.relationship(back_populates='notifications')

    def get_data(self):
        return json.loads(str(self.payload_json))


class Task(db.Model):
    id: so.Mapped[str] = so.mapped_column(sa.String(36), primary_key=True)
    name: so.Mapped[str] = so.mapped_column(sa.String(128), index=True)
    description: so.Mapped[Optional[str]] = so.mapped_column(sa.String(128))
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id))
    complete: so.Mapped[bool] = so.mapped_column(default=False)

    user: so.Mapped[User] = so.relationship(back_populates='tasks')

    def get_rq_job(self):
        try:
            rq_job = rq.job.Job.fetch(self.id, connection=current_app.redis)
        except (redis.exceptions.RedisError, rq.exceptions.NoSuchJobError):
            return None
        return rq_job

    def get_progress(self):
        job = self.get_rq_job()
        return job.meta.get('progress', 0) if job is not None else 100


class RubricVersion(db.Model):
    # The id is the version number, handed out by current_rubric and
    # publish_rubric: two writers racing for the same number lose on the key.
    id: so.Mapped[int] = so.mapped_column(primary_key=True,
                                          autoincrement=False)
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    created_by_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_rubric_version_created_by_id_user'))
    criteria_json: so.Mapped[str] = so.mapped_column(sa.Text)

    created_by: so.Mapped[Optional[User]] = so.relationship()

    @property
    def criteria(self):
        return json.loads(self.criteria_json)


class RescoreBatch(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    rubric_version_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(
            RubricVersion.id,
            name='fk_rescore_batch_rubric_version_id_rubric_version'))
    requested_limit: so.Mapped[int]
    total: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    skipped: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    status: so.Mapped[str] = so.mapped_column(
        sa.String(12), default='running', server_default='running')
    created_by_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_rescore_batch_created_by_id_user'))
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow)

    rubric_version: so.Mapped[RubricVersion] = so.relationship()
    created_by: so.Mapped[User] = so.relationship()


class ModerationScore(db.Model):
    __table_args__ = (
        sa.UniqueConstraint(
            'post_id', 'rubric_version_id',
            name='uq_moderation_score_post_id_rubric_version_id'),
        sa.Index('ix_moderation_score_status_next_attempt_at', 'status',
                 'next_attempt_at'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_moderation_score_post_id_post'))
    rubric_version_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(
            RubricVersion.id,
            name='fk_moderation_score_rubric_version_id_rubric_version'))
    prompt_version: so.Mapped[str] = so.mapped_column(sa.String(16))
    source: so.Mapped[str] = so.mapped_column(sa.String(8))
    batch_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(RescoreBatch.id,
                      name='fk_moderation_score_batch_id_rescore_batch'))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(12), default='queued', server_default='queued')
    attempts: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    next_attempt_at: so.Mapped[Optional[datetime]]
    lease_until: so.Mapped[Optional[datetime]]
    suggestion: so.Mapped[Optional[str]] = so.mapped_column(sa.String(8))
    max_score: so.Mapped[Optional[int]]
    dropped_count: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')
    criteria_json: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    scored_at: so.Mapped[Optional[datetime]]

    post: so.Mapped[Post] = so.relationship()
    rubric_version: so.Mapped[RubricVersion] = so.relationship()
    batch: so.Mapped[Optional[RescoreBatch]] = so.relationship()

    @property
    def criteria(self):
        return json.loads(self.criteria_json) if self.criteria_json else {}


class AiCallLog(db.Model):
    # One row per Gemini call. It holds counts and codes only: never the post
    # text, the prompt or the reply.
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    kind: so.Mapped[str] = so.mapped_column(sa.String(8))
    score_id: so.Mapped[int]
    post_id: so.Mapped[int]
    rubric_version_id: so.Mapped[int]
    prompt_version: so.Mapped[str] = so.mapped_column(sa.String(16))
    duration_ms: so.Mapped[int]
    prompt_tokens: so.Mapped[Optional[int]]
    output_tokens: so.Mapped[Optional[int]]
    http_status: so.Mapped[Optional[int]]
    outcome: so.Mapped[str] = so.mapped_column(sa.String(24))


class AiUsage(db.Model):
    day: so.Mapped[date] = so.mapped_column(sa.Date, primary_key=True)
    calls: so.Mapped[int] = so.mapped_column(default=0, server_default='0')


class Decision(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    post_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(Post.id))
    moderator_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id))
    action: so.Mapped[str] = so.mapped_column(sa.String(16))
    reason: so.Mapped[Optional[str]] = so.mapped_column(sa.String(32))
    note: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    ai_score_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(ModerationScore.id,
                      name='fk_decision_ai_score_id_moderation_score'))
    ai_suggestion: so.Mapped[Optional[str]] = so.mapped_column(sa.String(8))
    ai_agreed: so.Mapped[Optional[bool]]

    post: so.Mapped[Post] = so.relationship(foreign_keys=[post_id])
    moderator: so.Mapped[User] = so.relationship()
    ai_score: so.Mapped[Optional[ModerationScore]] = so.relationship()


class Report(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('reporter_id', 'post_id',
                            name='uq_report_reporter_id_post_id'),
        sa.Index('ix_report_post_id_status', 'post_id', 'status'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    post_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(Post.id))
    reporter_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id))
    reason: so.Mapped[str] = so.mapped_column(sa.String(32))
    note: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(REPORT_NOTE_MAX))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='open', server_default='open')
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    decided_at: so.Mapped[Optional[datetime]]
    decision_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Decision.id))
    overdue_flagged_at: so.Mapped[Optional[datetime]]
    escalated_at: so.Mapped[Optional[datetime]]

    post: so.Mapped[Post] = so.relationship()
    reporter: so.Mapped[User] = so.relationship()
    decision: so.Mapped[Optional[Decision]] = so.relationship()


class Warning(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id))
    decision_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Decision.id))
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)

    user: so.Mapped[User] = so.relationship()
    decision: so.Mapped[Optional[Decision]] = so.relationship()


class Appeal(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('post_id', name='uq_appeal_post_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    post_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(Post.id))
    author_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id))
    removal_decision_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Decision.id))
    note: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(APPEAL_NOTE_MAX))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='open', server_default='open')
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    decided_at: so.Mapped[Optional[datetime]]
    decided_by_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id))

    post: so.Mapped[Post] = so.relationship()
    author: so.Mapped[User] = so.relationship(foreign_keys=[author_id])
    removal_decision: so.Mapped[Optional[Decision]] = so.relationship()
    decided_by: so.Mapped[Optional[User]] = so.relationship(
        foreign_keys=[decided_by_id])


class Notice(PaginatedAPIMixin, db.Model):
    __table_args__ = (
        sa.Index('ix_notice_user_id_read_at', 'user_id', 'read_at'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id))
    kind: so.Mapped[str] = so.mapped_column(sa.String(32))
    post_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Post.id))
    data_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='{}', server_default='{}')
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    read_at: so.Mapped[Optional[datetime]]

    user: so.Mapped[User] = so.relationship()
    post: so.Mapped[Optional[Post]] = so.relationship()

    @classmethod
    def send(cls, user, kind, post=None, **data):
        if kind not in NOTICE_KINDS:
            raise ValueError(f'unknown notice kind: {kind!r}')
        notice = cls(user=user, kind=kind, post=post,
                     data_json=json.dumps(data))
        db.session.add(notice)
        return notice

    def to_dict(self):
        return {
            'id': self.id,
            'kind': self.kind,
            'post_id': self.post_id,
            'data': json.loads(self.data_json),
            'created_at': self.created_at.replace(
                tzinfo=timezone.utc).isoformat(),
            'read': self.read_at is not None
        }


class AuditLog(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(
        index=True, default=utcnow)
    actor_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id))
    action: so.Mapped[str] = so.mapped_column(sa.String(32))
    post_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Post.id))
    target_type: so.Mapped[Optional[str]] = so.mapped_column(sa.String(32))
    target_id: so.Mapped[Optional[int]]
    detail_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='{}', server_default='{}')

    actor: so.Mapped[Optional[User]] = so.relationship()
    post: so.Mapped[Optional[Post]] = so.relationship()

    @classmethod
    def record(cls, actor, action, post=None, target=None, **detail):
        if action not in AUDIT_ACTIONS:
            raise ValueError(f'unknown audit action: {action!r}')
        entry = cls(actor=actor, action=action, post=post,
                    detail_json=json.dumps(detail))
        if target is not None:
            if target.id is None:
                db.session.add(target)
                db.session.flush()
            entry.target_type = type(target).__name__.lower()
            entry.target_id = target.id
        db.session.add(entry)
        return entry


class Event(db.Model):
    __table_args__ = (
        sa.Index('ix_event_status_starts_at', 'status', 'starts_at'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    creator_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id),
                                                  index=True)
    title: so.Mapped[str] = so.mapped_column(sa.String(TITLE_MAX))
    description: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    place: so.Mapped[str] = so.mapped_column(sa.String(PLACE_MAX))
    country: so.Mapped[Optional[str]] = so.mapped_column(sa.String(2))
    starts_at: so.Mapped[datetime] = so.mapped_column(index=True)
    ends_at: so.Mapped[datetime]
    end_explicit: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    capacity: so.Mapped[Optional[int]]
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='draft', server_default='draft')
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow)
    cancelled_at: so.Mapped[Optional[datetime]]

    creator: so.Mapped[User] = so.relationship()
    cohosts: so.Mapped[list[User]] = so.relationship(secondary=event_cohost)
    rsvps: so.Mapped[list['EventRsvp']] = so.relationship(
        back_populates='event')

    def __repr__(self):
        return '<Event {}>'.format(self.title)


class EventRsvp(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('event_id', 'user_id',
                            name='uq_event_rsvp_event_id_user_id'),
        sa.Index('ix_event_rsvp_event_id_status', 'event_id', 'status'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    event_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(Event.id))
    user_id: so.Mapped[int] = so.mapped_column(sa.ForeignKey(User.id))
    status: so.Mapped[str] = so.mapped_column(sa.String(10))
    queued_at: so.Mapped[Optional[datetime]]
    reminded_at: so.Mapped[Optional[datetime]]
    created_at: so.Mapped[datetime] = so.mapped_column(default=utcnow)
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow)

    event: so.Mapped[Event] = so.relationship(back_populates='rsvps')
    user: so.Mapped[User] = so.relationship()


class GeminiCall(db.Model):
    # One row per Gemini call of the feed and creator features. It holds
    # counts and codes only: never the prompt or the reply.
    __table_args__ = (
        sa.Index('ix_gemini_call_created_at', 'created_at'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    feature: so.Mapped[str] = so.mapped_column(sa.String(32))
    user_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_gemini_call_user_id_user',
                      ondelete='SET NULL'))
    prompt_version: so.Mapped[Optional[str]] = so.mapped_column(sa.String(16))
    duration_ms: so.Mapped[int]
    prompt_tokens: so.Mapped[Optional[int]]
    output_tokens: so.Mapped[Optional[int]]
    http_status: so.Mapped[Optional[int]]
    outcome: so.Mapped[str] = so.mapped_column(sa.String(24))


class UsageCounter(db.Model):
    scope: so.Mapped[str] = so.mapped_column(sa.String(32), primary_key=True)
    subject_id: so.Mapped[int] = so.mapped_column(primary_key=True,
                                                  autoincrement=False)
    bucket: so.Mapped[str] = so.mapped_column(sa.String(32),
                                              primary_key=True)
    count: so.Mapped[int] = so.mapped_column(default=0, server_default='0')


class JobRun(db.Model):
    name: so.Mapped[str] = so.mapped_column(sa.String(32), primary_key=True)
    locked_until: so.Mapped[Optional[datetime]]
    last_started_at: so.Mapped[Optional[datetime]]
    last_finished_at: so.Mapped[Optional[datetime]]
    last_error: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)


class PostLike(db.Model):
    __table_args__ = (
        sa.Index('ix_post_like_post_id', 'post_id'),
    )
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_post_like_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_post_like_post_id_post',
                      ondelete='CASCADE'),
        primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class UserMute(db.Model):
    __table_args__ = (
        sa.Index('ix_user_mute_muted_user_id', 'muted_user_id'),
    )
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_user_mute_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    muted_user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_user_mute_muted_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class Tag(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('name', name='uq_tag_name'),
        sa.Index('ix_tag_trend_blocked_by_id', 'trend_blocked_by_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    name: so.Mapped[str] = so.mapped_column(sa.String(30))
    trend_blocked_at: so.Mapped[Optional[datetime]]
    trend_blocked_by_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_tag_trend_blocked_by_id_user',
                      ondelete='SET NULL'))


class PostTag(db.Model):
    __table_args__ = (
        sa.Index('ix_post_tag_tag_id', 'tag_id'),
    )
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_post_tag_post_id_post',
                      ondelete='CASCADE'),
        primary_key=True)
    tag_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Tag.id, name='fk_post_tag_tag_id_tag',
                      ondelete='CASCADE'),
        primary_key=True)


class TagFollow(db.Model):
    __table_args__ = (
        sa.Index('ix_tag_follow_tag_id', 'tag_id'),
    )
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_tag_follow_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    tag_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Tag.id, name='fk_tag_follow_tag_id_tag',
                      ondelete='CASCADE'),
        primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class MutedTerm(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('user_id', 'kind', 'value',
                            name='uq_muted_term_user_id_kind_value'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_muted_term_user_id_user',
                      ondelete='CASCADE'))
    kind: so.Mapped[str] = so.mapped_column(sa.String(8))
    value: so.Mapped[str] = so.mapped_column(sa.String(50))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class TrendingEntry(db.Model):
    __table_args__ = (
        sa.Index('ix_trending_entry_tag_id', 'tag_id'),
    )
    rank: so.Mapped[int] = so.mapped_column(primary_key=True,
                                            autoincrement=False)
    tag_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Tag.id, name='fk_trending_entry_tag_id_tag',
                      ondelete='CASCADE'))
    score: so.Mapped[float]
    post_count: so.Mapped[int]
    computed_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class TagSummary(db.Model):
    tag_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Tag.id, name='fk_tag_summary_tag_id_tag',
                      ondelete='CASCADE'),
        primary_key=True)
    text: so.Mapped[str] = so.mapped_column(sa.Text)
    generated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class Affinity(db.Model):
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_affinity_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    kind: so.Mapped[str] = so.mapped_column(sa.String(8), primary_key=True)
    ref_id: so.Mapped[int] = so.mapped_column(primary_key=True,
                                              autoincrement=False)
    score: so.Mapped[float] = so.mapped_column(default=0.0,
                                               server_default='0')
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class ForYouEntry(db.Model):
    __table_args__ = (
        sa.Index('ix_for_you_entry_post_id', 'post_id'),
    )
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_for_you_entry_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    rank: so.Mapped[int] = so.mapped_column(primary_key=True,
                                            autoincrement=False)
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_for_you_entry_post_id_post',
                      ondelete='CASCADE'))
    score: so.Mapped[float]
    factor: so.Mapped[str] = so.mapped_column(sa.String(8))
    factor_ref: so.Mapped[Optional[int]]


class ForYouRun(db.Model):
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_for_you_run_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    computed_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class Digest(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('user_id', 'week_key',
                            name='uq_digest_user_id_week_key'),
        sa.UniqueConstraint('token', name='uq_digest_token'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_digest_user_id_user',
                      ondelete='CASCADE'))
    week_key: so.Mapped[str] = so.mapped_column(sa.String(8))
    token: so.Mapped[str] = so.mapped_column(sa.String(64))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(10), default='sending', server_default='sending')
    summary_status: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(16))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    sent_at: so.Mapped[Optional[datetime]]
    unsubscribed_at: so.Mapped[Optional[datetime]]
    error: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)


class DigestLink(db.Model):
    __table_args__ = (
        sa.Index('ix_digest_link_post_id', 'post_id'),
    )
    digest_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Digest.id, name='fk_digest_link_digest_id_digest',
                      ondelete='CASCADE'),
        primary_key=True)
    n: so.Mapped[int] = so.mapped_column(primary_key=True,
                                         autoincrement=False)
    url: so.Mapped[str] = so.mapped_column(sa.String(1024))
    post_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_digest_link_post_id_post',
                      ondelete='SET NULL'))


class DigestOpen(db.Model):
    digest_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Digest.id, name='fk_digest_open_digest_id_digest',
                      ondelete='CASCADE'),
        primary_key=True)
    opened_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class DigestClick(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    digest_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Digest.id, name='fk_digest_click_digest_id_digest',
                      ondelete='CASCADE'),
        index=True)
    link_n: so.Mapped[int]
    at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    counted: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())


class Article(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('slug', name='uq_article_slug'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    author_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_article_author_id_user',
                      ondelete='CASCADE'), index=True)
    # The companion post's body is the title, and a post body holds at most
    # Post.body characters, so the article service caps a title at 120 (T8);
    # the column keeps room for 200 so a longer stored title never errors.
    title: so.Mapped[str] = so.mapped_column(
        sa.String(200), default='', server_default='')
    slug: so.Mapped[str] = so.mapped_column(sa.String(120))
    body_md: so.Mapped[str] = so.mapped_column(
        sa.Text, default='', server_default='')
    cover_gif_url: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(512))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(12), default='draft', server_default='draft')
    scheduled_for: so.Mapped[Optional[datetime]]
    published_at: so.Mapped[Optional[datetime]]
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())
    cta_heading: so.Mapped[Optional[str]] = so.mapped_column(sa.String(80))
    cta_text: so.Mapped[Optional[str]] = so.mapped_column(sa.String(300))
    cta_label: so.Mapped[Optional[str]] = so.mapped_column(sa.String(40))
    cta_url: so.Mapped[Optional[str]] = so.mapped_column(sa.String(512))
    cta_token: so.Mapped[Optional[str]] = so.mapped_column(sa.String(64))
    companion_post_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_article_companion_post_id_post',
                      ondelete='SET NULL'), index=True)
    companion_held: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())


class ArticleSlug(db.Model):
    slug: so.Mapped[str] = so.mapped_column(sa.String(120),
                                            primary_key=True)
    article_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Article.id, name='fk_article_slug_article_id_article',
                      ondelete='CASCADE'),
        index=True)


class ArticleRevision(db.Model):
    article_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Article.id,
                      name='fk_article_revision_article_id_article',
                      ondelete='CASCADE'),
        primary_key=True)
    number: so.Mapped[int] = so.mapped_column(primary_key=True,
                                              autoincrement=False)
    title: so.Mapped[str] = so.mapped_column(
        sa.String(200), default='', server_default='')
    body_md: so.Mapped[str] = so.mapped_column(
        sa.Text, default='', server_default='')
    cover_gif_url: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(512))
    cta_json: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class ArticleTag(db.Model):
    __table_args__ = (
        sa.Index('ix_article_tag_tag_id', 'tag_id'),
    )
    article_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Article.id, name='fk_article_tag_article_id_article',
                      ondelete='CASCADE'),
        primary_key=True)
    tag_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Tag.id, name='fk_article_tag_tag_id_tag',
                      ondelete='CASCADE'),
        primary_key=True)


class CtaDomain(db.Model):
    __table_args__ = (
        sa.Index('ix_cta_domain_added_by_id', 'added_by_id'),
    )
    domain: so.Mapped[str] = so.mapped_column(sa.String(255),
                                              primary_key=True)
    added_by_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_cta_domain_added_by_id_user',
                      ondelete='SET NULL'))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class ContentPlan(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_content_plan_user_id_user',
                      ondelete='CASCADE'),
        index=True)
    brief: so.Mapped[str] = so.mapped_column(sa.Text)
    status: so.Mapped[str] = so.mapped_column(sa.String(16))
    ideas_json: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    prompt_version: so.Mapped[Optional[str]] = so.mapped_column(sa.String(16))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class AuthorCadence(db.Model):
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_author_cadence_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    per_week: so.Mapped[int]
    weekdays_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')


class ArticleView(db.Model):
    article_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Article.id, name='fk_article_view_article_id_article',
                      ondelete='CASCADE'),
        primary_key=True)
    day: so.Mapped[date] = so.mapped_column(sa.Date, primary_key=True)
    visitor_hash: so.Mapped[str] = so.mapped_column(sa.String(64),
                                                    primary_key=True)


class ArticleRead(db.Model):
    article_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Article.id, name='fk_article_read_article_id_article',
                      ondelete='CASCADE'),
        primary_key=True)
    day: so.Mapped[date] = so.mapped_column(sa.Date, primary_key=True)
    visitor_hash: so.Mapped[str] = so.mapped_column(sa.String(64),
                                                    primary_key=True)


class ArticleCtaClick(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    article_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Article.id,
                      name='fk_article_cta_click_article_id_article',
                      ondelete='CASCADE'),
        index=True)
    at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class Agent(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('user_id', name='uq_agent_user_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    owner_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_agent_owner_id_user',
                      ondelete='CASCADE'), index=True)
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_agent_user_id_user',
                      ondelete='CASCADE'))
    name: so.Mapped[str] = so.mapped_column(sa.String(64))
    persona: so.Mapped[str] = so.mapped_column(
        sa.String(500), default='', server_default='')
    avoid_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    hashtags_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    schedule_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='{}', server_default='{}')
    mode: so.Mapped[str] = so.mapped_column(
        sa.String(8), default='human', server_default='human')
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='active', server_default='active')
    paused_reason: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    cleared_at: so.Mapped[Optional[datetime]]
    approved_count: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class AgentDraft(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('agent_id', 'slot_key',
                            name='uq_agent_draft_agent_id_slot_key'),
        sa.Index('ix_agent_draft_post_id', 'post_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    agent_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Agent.id, name='fk_agent_draft_agent_id_agent',
                      ondelete='CASCADE'))
    slot_key: so.Mapped[str] = so.mapped_column(sa.String(32))
    text: so.Mapped[str] = so.mapped_column(
        sa.Text, default='', server_default='')
    tags_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    based_on_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    mode_at_draft: so.Mapped[str] = so.mapped_column(
        sa.String(8), default='human', server_default='human')
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='drafting', server_default='drafting')
    edited: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    post_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_agent_draft_post_id_post',
                      ondelete='SET NULL'))
    failures_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    expires_at: so.Mapped[Optional[datetime]]
    decided_at: so.Mapped[Optional[datetime]]
    deleted_at: so.Mapped[Optional[datetime]]


class PostTranslation(db.Model):
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_post_translation_post_id_post',
                      ondelete='CASCADE'),
        primary_key=True)
    lang: so.Mapped[str] = so.mapped_column(sa.String(8), primary_key=True)
    text: so.Mapped[str] = so.mapped_column(sa.Text)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class PostEdit(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('post_id', 'version',
                            name='uq_post_edit_post_id_version'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_post_edit_post_id_post',
                      ondelete='CASCADE'))
    version: so.Mapped[int]
    body: so.Mapped[str] = so.mapped_column(sa.Text)
    content_warning: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(60))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class PracticeRoom(db.Model):
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_practice_room_user_id_user',
                      ondelete='CASCADE'),
        index=True)
    role: so.Mapped[str] = so.mapped_column(sa.String(64))
    level: so.Mapped[str] = so.mapped_column(sa.String(16))
    skills_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    language: so.Mapped[str] = so.mapped_column(sa.String(8))
    length: so.Mapped[str] = so.mapped_column(sa.String(8))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(12), default='open', server_default='open')
    plan_json: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    plan_version: so.Mapped[Optional[str]] = so.mapped_column(sa.String(16))
    prompt_version: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(16))
    source: so.Mapped[str] = so.mapped_column(
        sa.String(4), default='ai', server_default='ai')
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    last_activity_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    completed_at: so.Mapped[Optional[datetime]]


class PracticeTurn(db.Model):
    room_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(PracticeRoom.id,
                      name='fk_practice_turn_room_id_practice_room',
                      ondelete='CASCADE'),
        primary_key=True)
    number: so.Mapped[int] = so.mapped_column(primary_key=True,
                                              autoincrement=False)
    speaker: so.Mapped[str] = so.mapped_column(sa.String(12))
    text: so.Mapped[str] = so.mapped_column(
        sa.Text, default='', server_default='')
    skill: so.Mapped[Optional[str]] = so.mapped_column(sa.String(32))
    question_index: so.Mapped[Optional[int]]
    follow_up: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    quick: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    asked_at: so.Mapped[Optional[datetime]] = so.mapped_column(
        default=utcnow)


class PracticeReport(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('room_id', name='uq_practice_report_room_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    room_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(PracticeRoom.id,
                      name='fk_practice_report_room_id_practice_room',
                      ondelete='CASCADE'))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(12), default='pending', server_default='pending')
    attempts: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    overall: so.Mapped[Optional[int]]
    skills_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    strengths_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    improvements_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    prompt_version: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(16))
    plan_version: so.Mapped[Optional[str]] = so.mapped_column(sa.String(16))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class PracticeShare(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('token', name='uq_practice_share_token'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    room_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(PracticeRoom.id,
                      name='fk_practice_share_room_id_practice_room',
                      ondelete='CASCADE'),
        index=True)
    token: so.Mapped[str] = so.mapped_column(sa.String(64))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    revoked_at: so.Mapped[Optional[datetime]]


def refuse_audit_log_change(mapper, connection, target):
    raise ValueError('the audit log is append-only')


db.event.listen(AuditLog, 'before_update', refuse_audit_log_change)
db.event.listen(AuditLog, 'before_delete', refuse_audit_log_change)


class StoredFile(db.Model):
    # Bytes the app keeps for a user, such as a finished export. The bytes
    # live here as a LargeBinary, like DirectMessageImage.
    __table_args__ = (
        sa.Index('ix_stored_file_owner_id', 'owner_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    kind: so.Mapped[str] = so.mapped_column(sa.String(32))
    owner_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_stored_file_owner_id_user',
                      ondelete='CASCADE'))
    filename: so.Mapped[str] = so.mapped_column(sa.String(255))
    content_type: so.Mapped[str] = so.mapped_column(sa.String(100))
    size: so.Mapped[int]
    data: so.Mapped[bytes] = so.mapped_column(sa.LargeBinary)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class LedgerEntry(db.Model):
    # One side of a money event, in integer cents (64-bit: the platform and
    # external accounts add up every movement). The rows of one group_key sum
    # to zero across accounts (user:<id>, campaign:<id>, platform, external).
    # A row is never edited or deleted, and the ORM refuses to; Core and raw
    # SQL are not stopped, as with AuditLog. The (account, created_at) index
    # serves the 7-day window of the available balance.
    __table_args__ = (
        sa.UniqueConstraint('idem_key', name='uq_ledger_entry_idem_key'),
        sa.Index('ix_ledger_entry_account_id', 'account', 'id'),
        sa.Index('ix_ledger_entry_account_created_at', 'account',
                 'created_at'),
        sa.Index('ix_ledger_entry_group_key', 'group_key'),
        sa.Index('ix_ledger_entry_user_id', 'user_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    group_key: so.Mapped[str] = so.mapped_column(sa.String(96))
    account: so.Mapped[str] = so.mapped_column(sa.String(40))
    user_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_ledger_entry_user_id_user',
                      ondelete='SET NULL'))
    type: so.Mapped[str] = so.mapped_column(sa.String(24))
    amount_cents: so.Mapped[int] = so.mapped_column(sa.BigInteger)
    balance_after: so.Mapped[int] = so.mapped_column(sa.BigInteger)
    idem_key: so.Mapped[str] = so.mapped_column(sa.String(96))
    provider_ref: so.Mapped[Optional[str]] = so.mapped_column(sa.String(64))
    related_id: so.Mapped[Optional[int]]
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


def refuse_ledger_change(mapper, connection, target):
    raise ValueError('the ledger is append-only')


db.event.listen(LedgerEntry, 'before_update', refuse_ledger_change)
db.event.listen(LedgerEntry, 'before_delete', refuse_ledger_change)


class LedgerAccount(db.Model):
    # The running balance of one ledger account (user:<id>, campaign:<id>,
    # platform, external). A money event inserts the row if it is missing and
    # takes SELECT ... FOR UPDATE on the rows it moves, in sorted account
    # order, so balances are serialised per account even for the platform and
    # external accounts that no other table has a row for.
    account: so.Mapped[str] = so.mapped_column(sa.String(40),
                                               primary_key=True)
    balance_cents: so.Mapped[int] = so.mapped_column(
        sa.BigInteger, default=0, server_default='0')
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())


class PaymentMethod(db.Model):
    # A card as the payment provider knows it: its token and the last four
    # digits. The number, expiry and CVC are never stored.
    __table_args__ = (
        sa.Index('ix_payment_method_user_id', 'user_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_payment_method_user_id_user',
                      ondelete='CASCADE'))
    token: so.Mapped[str] = so.mapped_column(sa.String(64))
    last4: so.Mapped[str] = so.mapped_column(sa.String(4))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    deleted_at: so.Mapped[Optional[datetime]]


class Payment(db.Model):
    # One attempt to move money through the provider. kind is initial,
    # renewal, change, tip, topup or payout; status is pending, succeeded,
    # declined, failed or refunded. idem_key makes a repeat a no-op.
    __table_args__ = (
        sa.UniqueConstraint('idem_key', name='uq_payment_idem_key'),
        sa.Index('ix_payment_user_id', 'user_id'),
        sa.Index('ix_payment_payment_method_id', 'payment_method_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    user_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_payment_user_id_user',
                      ondelete='SET NULL'))
    kind: so.Mapped[str] = so.mapped_column(sa.String(16))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='pending', server_default='pending')
    amount_cents: so.Mapped[int] = so.mapped_column(sa.BigInteger)
    refunded_cents: so.Mapped[int] = so.mapped_column(
        sa.BigInteger, default=0, server_default='0')
    idem_key: so.Mapped[str] = so.mapped_column(sa.String(96))
    provider_ref: so.Mapped[Optional[str]] = so.mapped_column(sa.String(64))
    payment_method_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(PaymentMethod.id,
                      name='fk_payment_payment_method_id_payment_method',
                      ondelete='SET NULL'))
    error: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())


class AnalyticsEvent(db.Model):
    # A raw event about a creator: kind is post_view, profile_visit, follow,
    # unfollow, like, reply, repost, link_click, tip or subscriber_new.
    # occurred_at is when it happened and recorded_at when it was stored, so
    # a late event is found by recorded_at. A non-null dedupe_key is unique.
    __table_args__ = (
        sa.UniqueConstraint('dedupe_key',
                            name='uq_analytics_event_dedupe_key'),
        sa.Index('ix_analytics_event_creator_id_occurred_at', 'creator_id',
                 'occurred_at'),
        sa.Index('ix_analytics_event_occurred_at', 'occurred_at'),
        sa.Index('ix_analytics_event_recorded_at', 'recorded_at'),
        sa.Index('ix_analytics_event_post_id', 'post_id'),
        sa.Index('ix_analytics_event_actor_id', 'actor_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    kind: so.Mapped[str] = so.mapped_column(sa.String(24))
    creator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_analytics_event_creator_id_user',
                      ondelete='CASCADE'))
    post_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_analytics_event_post_id_post',
                      ondelete='SET NULL'))
    actor_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_analytics_event_actor_id_user',
                      ondelete='SET NULL'))
    occurred_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    recorded_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    dedupe_key: so.Mapped[Optional[str]] = so.mapped_column(sa.String(96))


class UserTopic(db.Model):
    # A topic from the fixed list in app/sponsor/rules.py that a user follows.
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_user_topic_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    topic: so.Mapped[str] = so.mapped_column(sa.String(32), primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class AudioRoom(db.Model):
    # audience is public or followers; status is scheduled, live, ended or
    # cancelled. starts_at is business time with no database default: a
    # service that forgets it fails. last_staff_seen_at is refreshed by any
    # host or co-host state poll or join, and followers_notified_at makes
    # start-now notify once.
    __table_args__ = (
        sa.Index('ix_audio_room_host_id', 'host_id'),
        sa.Index('ix_audio_room_status_starts_at', 'status', 'starts_at'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    host_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_audio_room_host_id_user',
                      ondelete='CASCADE'))
    title: so.Mapped[str] = so.mapped_column(sa.String(80))
    tags_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    audience: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='public', server_default='public')
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='scheduled', server_default='scheduled')
    starts_at: so.Mapped[datetime]
    started_at: so.Mapped[Optional[datetime]]
    ended_at: so.Mapped[Optional[datetime]]
    cancelled_at: so.Mapped[Optional[datetime]]
    end_reason: so.Mapped[Optional[str]] = so.mapped_column(sa.String(24))
    last_staff_seen_at: so.Mapped[Optional[datetime]]
    followers_notified_at: so.Mapped[Optional[datetime]]
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())


class AudioRoomMember(db.Model):
    # role is host, cohost, speaker or listener.
    __table_args__ = (
        sa.UniqueConstraint('room_id', 'user_id',
                            name='uq_audio_room_member_room_id_user_id'),
        sa.Index('ix_audio_room_member_user_id', 'user_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    room_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(AudioRoom.id,
                      name='fk_audio_room_member_room_id_audio_room',
                      ondelete='CASCADE'))
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_audio_room_member_user_id_user',
                      ondelete='CASCADE'))
    role: so.Mapped[str] = so.mapped_column(
        sa.String(12), default='listener', server_default='listener')
    muted: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    hand_raised_at: so.Mapped[Optional[datetime]]
    joined_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    left_at: so.Mapped[Optional[datetime]]
    removed_at: so.Mapped[Optional[datetime]]
    last_seen_at: so.Mapped[Optional[datetime]]


class AudioRoomChat(db.Model):
    __table_args__ = (
        sa.Index('ix_audio_room_chat_room_id_id', 'room_id', 'id'),
        sa.Index('ix_audio_room_chat_user_id_created_at', 'user_id',
                 'created_at'),
        sa.Index('ix_audio_room_chat_created_at', 'created_at'),
        sa.Index('ix_audio_room_chat_deleted_by_id', 'deleted_by_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    room_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(AudioRoom.id,
                      name='fk_audio_room_chat_room_id_audio_room',
                      ondelete='CASCADE'))
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_audio_room_chat_user_id_user',
                      ondelete='CASCADE'))
    body: so.Mapped[str] = so.mapped_column(sa.String(280))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    deleted_at: so.Mapped[Optional[datetime]]
    deleted_by_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_audio_room_chat_deleted_by_id_user',
                      ondelete='SET NULL'))


class AudioRoomInterest(db.Model):
    # A user who asked to be told about a scheduled room.
    __table_args__ = (
        sa.Index('ix_audio_room_interest_user_id', 'user_id'),
    )
    room_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(AudioRoom.id,
                      name='fk_audio_room_interest_room_id_audio_room',
                      ondelete='CASCADE'),
        primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_audio_room_interest_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    notified_at: so.Mapped[Optional[datetime]]


class AudioRoomSignal(db.Model):
    # One WebRTC signalling message (offer, answer or ice) the server relays
    # between two members; a null to_user_id is for everyone in the room.
    # Clients poll by id (`since`).
    __table_args__ = (
        sa.Index('ix_audio_room_signal_room_id_id', 'room_id', 'id'),
        sa.Index('ix_audio_room_signal_from_user_id', 'from_user_id'),
        sa.Index('ix_audio_room_signal_to_user_id', 'to_user_id'),
        sa.Index('ix_audio_room_signal_created_at', 'created_at'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    room_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(AudioRoom.id,
                      name='fk_audio_room_signal_room_id_audio_room',
                      ondelete='CASCADE'))
    from_user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_audio_room_signal_from_user_id_user',
                      ondelete='CASCADE'))
    to_user_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_audio_room_signal_to_user_id_user',
                      ondelete='CASCADE'))
    kind: so.Mapped[str] = so.mapped_column(sa.String(16))
    payload: so.Mapped[str] = so.mapped_column(sa.Text)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class AudioRoomToken(db.Model):
    # The join token of one user in one room (the value or its digest, at
    # most 64 characters). It stops working once the room ends.
    __table_args__ = (
        sa.UniqueConstraint('room_id', 'user_id',
                            name='uq_audio_room_token_room_id_user_id'),
        sa.UniqueConstraint('token', name='uq_audio_room_token_token'),
        sa.Index('ix_audio_room_token_user_id', 'user_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    room_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(AudioRoom.id,
                      name='fk_audio_room_token_room_id_audio_room',
                      ondelete='CASCADE'))
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_audio_room_token_user_id_user',
                      ondelete='CASCADE'))
    token: so.Mapped[str] = so.mapped_column(sa.String(64))
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    revoked_at: so.Mapped[Optional[datetime]]


class AudioRoomRecap(db.Model):
    # status is pending, ready, unavailable (no Gemini key, too little chat or
    # the day's quota spent) or failed. post_id is the recap post the host
    # chose to publish, if any. topics_json is a list of topic texts that
    # stays when the summary is dropped.
    __table_args__ = (
        sa.UniqueConstraint('room_id', name='uq_audio_room_recap_room_id'),
        sa.Index('ix_audio_room_recap_post_id', 'post_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    room_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(AudioRoom.id,
                      name='fk_audio_room_recap_room_id_audio_room',
                      ondelete='CASCADE'))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='pending', server_default='pending')
    summary: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    topics_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    post_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_audio_room_recap_post_id_post',
                      ondelete='SET NULL'))
    attempts: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    error: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    generated_at: so.Mapped[Optional[datetime]]


class Tier(db.Model):
    # A creator's subscription tier. Prices are whole dollars held as cents;
    # pending_price_cents applies from pending_from, the next renewal.
    # perks_json is a list of
    # perk keys (subscriber-only posts, a badge, DMs open).
    __table_args__ = (
        sa.Index('ix_tier_creator_id', 'creator_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    creator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_tier_creator_id_user',
                      ondelete='CASCADE'))
    position: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    name: so.Mapped[str] = so.mapped_column(sa.String(30))
    description: so.Mapped[Optional[str]] = so.mapped_column(sa.String(500))
    price_cents: so.Mapped[int]
    pending_price_cents: so.Mapped[Optional[int]]
    pending_from: so.Mapped[Optional[datetime]]
    perks_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())


class Subscription(db.Model):
    # status is active, past_due or cancelled. cancel_at_period_end is a flag
    # of its own, so a subscription can be past due and ending at the same
    # time. A user has at most one live (not cancelled) subscription per
    # creator. pending_tier_id is a downgrade that applies at the next
    # renewal. tier_id is RESTRICT: deleting a tier must not silently delete
    # live subscriptions and their periods. The period columns are business
    # time with no database default.
    __table_args__ = (
        sa.Index('uq_subscription_subscriber_id_creator_id_live',
                 'subscriber_id', 'creator_id', unique=True,
                 sqlite_where=sa.text("status != 'cancelled'"),
                 postgresql_where=sa.text("status != 'cancelled'")),
        sa.Index('ix_subscription_subscriber_id', 'subscriber_id'),
        sa.Index('ix_subscription_creator_id', 'creator_id'),
        sa.Index('ix_subscription_tier_id', 'tier_id'),
        sa.Index('ix_subscription_pending_tier_id', 'pending_tier_id'),
        sa.Index('ix_subscription_payment_method_id', 'payment_method_id'),
        sa.Index('ix_subscription_status_current_period_end', 'status',
                 'current_period_end'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    subscriber_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_subscription_subscriber_id_user',
                      ondelete='CASCADE'))
    creator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_subscription_creator_id_user',
                      ondelete='CASCADE'))
    tier_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Tier.id, name='fk_subscription_tier_id_tier',
                      ondelete='RESTRICT'))
    pending_tier_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Tier.id, name='fk_subscription_pending_tier_id_tier',
                      ondelete='SET NULL'))
    payment_method_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(PaymentMethod.id,
                      name='fk_subscription_payment_method_id_payment_method',
                      ondelete='SET NULL'))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(24), default='active', server_default='active')
    cancel_at_period_end: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    price_cents: so.Mapped[int]
    current_period_start: so.Mapped[datetime]
    current_period_end: so.Mapped[datetime]
    grace_until: so.Mapped[Optional[datetime]]
    cancelled_at: so.Mapped[Optional[datetime]]
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())


class SubscriptionPeriod(db.Model):
    # One billed period. The unique (subscription, period_start) pair is the
    # once-only guard of the renewal job. status is unpaid or paid. The two
    # period columns are business time with no database default.
    __table_args__ = (
        sa.UniqueConstraint(
            'subscription_id', 'period_start',
            name='uq_subscription_period_subscription_id_period_start'),
        sa.Index('ix_subscription_period_payment_id', 'payment_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    subscription_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(
            Subscription.id,
            name='fk_subscription_period_subscription_id_subscription',
            ondelete='CASCADE'))
    period_start: so.Mapped[datetime]
    period_end: so.Mapped[datetime]
    amount_cents: so.Mapped[int]
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='unpaid', server_default='unpaid')
    payment_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Payment.id,
                      name='fk_subscription_period_payment_id_payment',
                      ondelete='SET NULL'))
    attempts: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    last_attempt_at: so.Mapped[Optional[datetime]]
    paid_at: so.Mapped[Optional[datetime]]
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class Tip(db.Model):
    # A tip on a post. status is paid or refunded; a post shows only how many
    # tips it has, never the amounts. post_id is cleared when the post is
    # deleted: the ledger keeps the money, so the tip row survives its post.
    __table_args__ = (
        sa.Index('ix_tip_post_id', 'post_id'),
        sa.Index('ix_tip_creator_id', 'creator_id'),
        sa.Index('ix_tip_tipper_id_created_at', 'tipper_id', 'created_at'),
        sa.Index('ix_tip_payment_id', 'payment_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    post_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_tip_post_id_post',
                      ondelete='SET NULL'))
    tipper_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_tip_tipper_id_user',
                      ondelete='CASCADE'))
    creator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_tip_creator_id_user',
                      ondelete='CASCADE'))
    amount_cents: so.Mapped[int]
    note: so.Mapped[Optional[str]] = so.mapped_column(sa.String(140))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='paid', server_default='paid')
    payment_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Payment.id, name='fk_tip_payment_id_payment',
                      ondelete='SET NULL'))
    refunded_at: so.Mapped[Optional[datetime]]
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class MarketplaceProfile(db.Model):
    # A creator's opt-in to sponsored posts: a rate per post in cents and up
    # to 5 topics (topics_json) from the fixed list.
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_marketplace_profile_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    enabled: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    rate_cents: so.Mapped[Optional[int]]
    topics_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())


class Campaign(db.Model):
    # status is draft, running, paused, cancelled or completed. reserved_cents
    # is what launch took from the brand, spent_cents the promoted-view spend,
    # settled_cents what creators were paid and returned_cents what went back
    # to the brand (the four totals are 64-bit, like the ledger).
    # required_words_json lists words a post must contain.
    __table_args__ = (
        sa.Index('ix_campaign_brand_id', 'brand_id'),
        sa.Index('ix_campaign_status_ends_on', 'status', 'ends_on'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    brand_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_campaign_brand_id_user',
                      ondelete='CASCADE'))
    name: so.Mapped[str] = so.mapped_column(sa.String(80))
    brief: so.Mapped[str] = so.mapped_column(sa.Text)
    topics_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    required_words_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='draft', server_default='draft')
    budget_cents: so.Mapped[int]
    daily_cap_cents: so.Mapped[int]
    starts_on: so.Mapped[date]
    ends_on: so.Mapped[date]
    reserved_cents: so.Mapped[int] = so.mapped_column(
        sa.BigInteger, default=0, server_default='0')
    spent_cents: so.Mapped[int] = so.mapped_column(
        sa.BigInteger, default=0, server_default='0')
    settled_cents: so.Mapped[int] = so.mapped_column(
        sa.BigInteger, default=0, server_default='0')
    returned_cents: so.Mapped[int] = so.mapped_column(
        sa.BigInteger, default=0, server_default='0')
    launched_at: so.Mapped[Optional[datetime]]
    paused_at: so.Mapped[Optional[datetime]]
    cancelled_at: so.Mapped[Optional[datetime]]
    completed_at: so.Mapped[Optional[datetime]]
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())


# The offer statuses that count as open, and the same as the condition of the
# partial unique index on (campaign_id, creator_id). The migration spells it
# out.
OPEN_OFFER_STATES = ('sent', 'accepted', 'submitted', 'in_review',
                     'changes_requested')
OPEN_OFFER_STATUSES = 'status IN (%s)' % ', '.join(
    "'%s'" % state for state in OPEN_OFFER_STATES)


class Offer(db.Model):
    # A brand's offer to a creator at the creator's rate. status is sent,
    # accepted, declined, expired, submitted, in_review, changes_requested,
    # approved, posted or cancelled. A sent offer expires after 72 hours
    # (expires_at has no database default). The creator's draft is
    # submitted_body and submitted_gif_url; the post is created (post_id)
    # only when the brand approves. A campaign has at most one open offer
    # (sent, accepted, submitted, in_review or changes_requested) per
    # creator, which the partial unique index keeps true under concurrency.
    __table_args__ = (
        sa.Index('uq_offer_campaign_id_creator_id_open', 'campaign_id',
                 'creator_id', unique=True,
                 sqlite_where=sa.text(OPEN_OFFER_STATUSES),
                 postgresql_where=sa.text(OPEN_OFFER_STATUSES)),
        sa.Index('ix_offer_campaign_id', 'campaign_id'),
        sa.Index('ix_offer_brand_id', 'brand_id'),
        sa.Index('ix_offer_creator_id_status', 'creator_id', 'status'),
        sa.Index('ix_offer_status_expires_at', 'status', 'expires_at'),
        sa.Index('ix_offer_post_id', 'post_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    campaign_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Campaign.id, name='fk_offer_campaign_id_campaign',
                      ondelete='CASCADE'))
    brand_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_offer_brand_id_user',
                      ondelete='CASCADE'))
    creator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_offer_creator_id_user',
                      ondelete='CASCADE'))
    rate_cents: so.Mapped[int]
    status: so.Mapped[str] = so.mapped_column(
        sa.String(24), default='sent', server_default='sent')
    expires_at: so.Mapped[datetime]
    responded_at: so.Mapped[Optional[datetime]]
    submitted_body: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(140))
    submitted_gif_url: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(512))
    change_rounds: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')
    change_note: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    post_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(Post.id, use_alter=True, name='fk_offer_post_id_post',
                      ondelete='SET NULL'))
    settled_at: so.Mapped[Optional[datetime]]
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())

    brand: so.Mapped[User] = so.relationship(foreign_keys=[brand_id])


class SponsorReview(db.Model):
    # One admin review of a submitted sponsored post. status is pending,
    # passed, rejected or void (its offer ended before an admin decided it);
    # check_json is the safety check's verdict (risky, fits_brief, a short
    # reason) or null when it could not run.
    __table_args__ = (
        sa.Index('ix_sponsor_review_offer_id', 'offer_id'),
        sa.Index('ix_sponsor_review_status_id', 'status', 'id'),
        sa.Index('ix_sponsor_review_reviewer_id', 'reviewer_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    offer_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Offer.id, name='fk_sponsor_review_offer_id_offer',
                      ondelete='CASCADE'))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='pending', server_default='pending')
    check_json: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    reviewer_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_sponsor_review_reviewer_id_user',
                      ondelete='SET NULL'))
    note: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    decided_at: so.Mapped[Optional[datetime]]


class PacingSlot(db.Model):
    # The spend allowed in one hour of one day for a campaign. Serving takes
    # from it with one conditional UPDATE.
    __table_args__ = (
        sa.UniqueConstraint('campaign_id', 'day', 'hour',
                            name='uq_pacing_slot_campaign_id_day_hour'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    campaign_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Campaign.id, name='fk_pacing_slot_campaign_id_campaign',
                      ondelete='CASCADE'))
    day: so.Mapped[date]
    hour: so.Mapped[int]
    allowance_cents: so.Mapped[int]
    spent_cents: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')


class PromotedView(db.Model):
    # A promoted post shown to a user on a day; the unique triple keeps the
    # charge to once.
    __table_args__ = (
        sa.UniqueConstraint('post_id', 'user_id', 'day',
                            name='uq_promoted_view_post_id_user_id_day'),
        sa.Index('ix_promoted_view_campaign_id_day', 'campaign_id', 'day'),
        sa.Index('ix_promoted_view_user_id', 'user_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_promoted_view_post_id_post',
                      ondelete='CASCADE'))
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_promoted_view_user_id_user',
                      ondelete='CASCADE'))
    campaign_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Campaign.id,
                      name='fk_promoted_view_campaign_id_campaign',
                      ondelete='CASCADE'))
    day: so.Mapped[date]
    cost_cents: so.Mapped[int]
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class RollupDay(db.Model):
    # A creator's totals for one day in the creator's time zone, recomputed
    # from the raw events of that day and never incremented.
    creator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_rollup_day_creator_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    day: so.Mapped[date] = so.mapped_column(primary_key=True)
    followers_gained: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')
    followers_lost: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')
    post_views: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')
    profile_visits: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')
    likes: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    replies: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    reposts: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    link_clicks: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')
    tips: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    new_subscribers: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')
    earnings_cents: so.Mapped[int] = so.mapped_column(
        sa.BigInteger, default=0, server_default='0')
    computed_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class RollupPostDay(db.Model):
    # One post's totals for one day; creator_id is kept for per-creator reads.
    __table_args__ = (
        sa.Index('ix_rollup_post_day_creator_id_day', 'creator_id', 'day'),
    )
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_rollup_post_day_post_id_post',
                      ondelete='CASCADE'),
        primary_key=True)
    day: so.Mapped[date] = so.mapped_column(primary_key=True)
    creator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_rollup_post_day_creator_id_user',
                      ondelete='CASCADE'))
    views: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    likes: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    replies: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    reposts: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    link_clicks: so.Mapped[int] = so.mapped_column(
        default=0, server_default='0')
    tips: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    computed_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class RollupDirty(db.Model):
    # A (creator, day) whose rollup is stale. record_event upserts the row in
    # the transaction of the event; the rollup job recomputes the day and
    # deletes the row only if marked_at is unchanged, so a late event marks
    # its day dirty again.
    creator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_rollup_dirty_creator_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    day: so.Mapped[date] = so.mapped_column(primary_key=True)
    marked_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class AnalyticsExport(db.Model):
    # kind is daily or posts, format csv or json, status queued, running,
    # ready, expired or failed. The file is a StoredFile; the download link is
    # signed when the export becomes ready.
    __table_args__ = (
        sa.Index('ix_analytics_export_creator_id_created_at', 'creator_id',
                 'created_at'),
        sa.Index('ix_analytics_export_status', 'status'),
        sa.Index('ix_analytics_export_file_id', 'file_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    creator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_analytics_export_creator_id_user',
                      ondelete='CASCADE'))
    kind: so.Mapped[str] = so.mapped_column(sa.String(16))
    format: so.Mapped[str] = so.mapped_column(sa.String(8))
    range_start: so.Mapped[date]
    range_end: so.Mapped[date]
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='queued', server_default='queued')
    file_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(StoredFile.id,
                      name='fk_analytics_export_file_id_stored_file',
                      ondelete='SET NULL'))
    error: so.Mapped[Optional[str]] = so.mapped_column(sa.Text)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    started_at: so.Mapped[Optional[datetime]]
    ready_at: so.Mapped[Optional[datetime]]
    expires_at: so.Mapped[Optional[datetime]]
    emailed_at: so.Mapped[Optional[datetime]]


class InsightWeek(db.Model):
    # The weekly insights of one creator for one ISO week such as 2026-W50.
    # status is ready or unavailable; insights_json is a list of short texts.
    __table_args__ = (
        sa.UniqueConstraint('creator_id', 'iso_week',
                            name='uq_insight_week_creator_id_iso_week'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    creator_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_insight_week_creator_id_user',
                      ondelete='CASCADE'))
    iso_week: so.Mapped[str] = so.mapped_column(sa.String(10))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='ready', server_default='ready')
    insights_json: so.Mapped[str] = so.mapped_column(
        sa.Text, default='[]', server_default='[]')
    emailed_at: so.Mapped[Optional[datetime]]
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class UserList(db.Model):
    # moderation_status is visible or removed; a removed list is 404. slug is
    # the public address /l/<slug>, set at creation and not changed when the
    # list is renamed.
    __table_args__ = (
        sa.UniqueConstraint('slug', name='uq_user_list_slug'),
        sa.Index('ix_user_list_owner_id', 'owner_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    owner_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_user_list_owner_id_user',
                      ondelete='CASCADE'))
    slug: so.Mapped[str] = so.mapped_column(sa.String(64))
    name: so.Mapped[str] = so.mapped_column(sa.String(40))
    description: so.Mapped[Optional[str]] = so.mapped_column(sa.String(200))
    is_public: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    moderation_status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='visible', server_default='visible')
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())


class ListMember(db.Model):
    # A row stays after the member is removed or leaves, as a tombstone: a
    # user who left by themselves cannot be added again, and notified_at keeps
    # an added user from being told twice.
    __table_args__ = (
        sa.Index('ix_list_member_user_id', 'user_id'),
    )
    list_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(UserList.id, name='fk_list_member_list_id_user_list',
                      ondelete='CASCADE'),
        primary_key=True)
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_list_member_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    added_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    removed_at: so.Mapped[Optional[datetime]]
    left_by_self_at: so.Mapped[Optional[datetime]]
    notified_at: so.Mapped[Optional[datetime]]


class ListFollow(db.Model):
    __table_args__ = (
        sa.Index('ix_list_follow_list_id', 'list_id'),
    )
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_list_follow_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    list_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(UserList.id, name='fk_list_follow_list_id_user_list',
                      ondelete='CASCADE'),
        primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class Collection(db.Model):
    # A manually ordered set of saved posts. moderation_status is visible or
    # removed; cover_gif_url must pass gifs.is_giphy_url. slug is the public
    # address /c/<slug>, set at creation and not changed on rename.
    __table_args__ = (
        sa.UniqueConstraint('slug', name='uq_collection_slug'),
        sa.Index('ix_collection_owner_id', 'owner_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    owner_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_collection_owner_id_user',
                      ondelete='CASCADE'))
    slug: so.Mapped[str] = so.mapped_column(sa.String(64))
    name: so.Mapped[str] = so.mapped_column(sa.String(60))
    description: so.Mapped[Optional[str]] = so.mapped_column(sa.String(200))
    cover_gif_url: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(512))
    is_public: so.Mapped[bool] = so.mapped_column(
        default=False, server_default=sa.false())
    moderation_status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='visible', server_default='visible')
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    updated_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, onupdate=utcnow,
        server_default=sa.func.current_timestamp())


class CollectionItem(db.Model):
    __table_args__ = (
        sa.UniqueConstraint('collection_id', 'post_id',
                            name='uq_collection_item_collection_id_post_id'),
        sa.Index('ix_collection_item_collection_id_position',
                 'collection_id', 'position'),
        sa.Index('ix_collection_item_post_id', 'post_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    collection_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Collection.id,
                      name='fk_collection_item_collection_id_collection',
                      ondelete='CASCADE'))
    post_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Post.id, name='fk_collection_item_post_id_post',
                      ondelete='CASCADE'))
    position: so.Mapped[int] = so.mapped_column(default=0, server_default='0')
    added_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class CollectionFollow(db.Model):
    __table_args__ = (
        sa.Index('ix_collection_follow_collection_id', 'collection_id'),
    )
    user_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_collection_follow_user_id_user',
                      ondelete='CASCADE'),
        primary_key=True)
    collection_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(Collection.id,
                      name='fk_collection_follow_collection_id_collection',
                      ondelete='CASCADE'),
        primary_key=True)
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())


class ContentReport(db.Model):
    # A report of a list or a collection, like Report is for a post. The
    # target is one of two tables, so target_id has no foreign key.
    # target_type is list or collection. status is open, actioned or
    # dismissed.
    __table_args__ = (
        sa.UniqueConstraint(
            'reporter_id', 'target_type', 'target_id',
            name='uq_content_report_reporter_id_target_type_target_id'),
        sa.Index('ix_content_report_target_type_target_id', 'target_type',
                 'target_id'),
        sa.Index('ix_content_report_status', 'status'),
        sa.Index('ix_content_report_decided_by_id', 'decided_by_id'),
    )
    id: so.Mapped[int] = so.mapped_column(primary_key=True)
    reporter_id: so.Mapped[int] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_content_report_reporter_id_user',
                      ondelete='CASCADE'))
    target_type: so.Mapped[str] = so.mapped_column(sa.String(16))
    target_id: so.Mapped[int]
    reason: so.Mapped[str] = so.mapped_column(sa.String(32))
    note: so.Mapped[Optional[str]] = so.mapped_column(
        sa.String(REPORT_NOTE_MAX))
    status: so.Mapped[str] = so.mapped_column(
        sa.String(16), default='open', server_default='open')
    created_at: so.Mapped[datetime] = so.mapped_column(
        default=utcnow, server_default=sa.func.current_timestamp())
    decided_at: so.Mapped[Optional[datetime]]
    decided_by_id: so.Mapped[Optional[int]] = so.mapped_column(
        sa.ForeignKey(User.id, name='fk_content_report_decided_by_id_user',
                      ondelete='SET NULL'))
