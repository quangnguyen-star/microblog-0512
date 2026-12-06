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
import redis
import rq
from app import db, login
from app.messaging.rules import BODY_MAX
from app.moderation import utcnow
from app.events.rules import PLACE_MAX, TITLE_MAX
from app.moderation.rules import (
    APPEAL_NOTE_MAX, AUDIT_ACTIONS, NOTICE_KINDS, REPORT_NOTE_MAX)
from app.search import add_to_index, remove_from_index, query_index


class SearchableMixin:
    @classmethod
    def search(cls, expression, page, per_page, include_hidden=False):
        ids, total = query_index(cls.__tablename__, expression, page, per_page,
                                 cls.__searchable__, include_hidden)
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
    def reindex(cls):
        for obj in db.session.scalars(sa.select(cls)):
            add_to_index(cls.__tablename__, obj)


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

    def follow(self, user):
        if not self.is_following(user):
            self.following.add(user)

    def unfollow(self, user):
        if self.is_following(user):
            self.following.remove(user)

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

    author: so.Mapped[User] = so.relationship(back_populates='posts')
    removal_decision: so.Mapped[Optional['Decision']] = so.relationship(
        foreign_keys=[removal_decision_id], post_update=True)
    event: so.Mapped[Optional['Event']] = so.relationship()

    @classmethod
    def visible_to(cls, viewer):
        if getattr(viewer, 'is_admin', False):
            return sa.true()
        return cls.hidden == False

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
        return {
            'post_id': self.post_id,
            'bookmarked_at': self.timestamp.replace(
                tzinfo=timezone.utc).isoformat(),
            'post': {
                'id': self.post.id,
                'body': self.post.body,
                'timestamp': self.post.timestamp.replace(
                    tzinfo=timezone.utc).isoformat(),
                'language': self.post.language,
                'gif_url': self.post.gif_url,
                'user_id': self.post.user_id,
                'username': self.post.author.username
            }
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
