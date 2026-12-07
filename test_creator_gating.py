#!/usr/bin/env python
from datetime import timedelta
import inspect
import re
import unittest
from unittest import mock
from flask_login import AnonymousUserMixin
import jinja2
import sqlalchemy as sa
from app import create_app, db
from app.creator import gating
from app.digest.service import shown_ids, stored_posts
from app.feed import FeedError
from app.feed.for_you import read_page
from app.feed.likes import like_post
from app.feed.mutes import add_mute
from app.feed.ranking import candidate_query
from app.feed.serialize import POST_KEYS, post_dicts
from app.feed.tags import follow_tag
from app.feed.timelines import home_query, tag_posts_query
from app.feed.trending import trending_scores
from app.lists.collections import add_post as add_to_collection
from app.lists.collections import create_collection
from app.lists.lists import create_list
from app.lists.members import add_member
from app.models import (
    REINDEX_BATCH, Affinity, Article, Bookmark, Event, ForYouEntry,
    ForYouRun, Post, Subscription, Tag, Tier, User)
from app.moderation import utcnow
from app.post_view import LOCKED_BODY, post_json, post_view
from app.posts_ext import PostExtError
from app.posts_ext.edits import post_history
from app.posts_ext.translation import SUPPORTED_LANGUAGES, translate_post
from app.search import OPEN_TIER
from app.sponsor import pacing, promote
from config import Config

LOCKED_TEXT = 'Subscribe to see this post'
# What only the silver post holds besides its text and GIF: a tag, a content
# warning, a language and the title of the event it is linked to. The tag is
# not on the open post, so it can only come from the locked one.
LOCKED_TAG = 'okapitag'
LOCKED_WARNING = 'quokka-warning'
LOCKED_LANGUAGE = 'vi'
EVENT_TITLE = 'Zebra picnic'
SILVER_BODY = 'marmoset zebrafruit silver #zebratag #' + LOCKED_TAG
SECRETS = ('zebrafruit', 'qa-silver-gif', 'qa-gold-gif', LOCKED_TAG,
           LOCKED_WARNING, EVENT_TITLE)
# A language code is too short to look for as a substring of a page, so it is
# looked for where a page prints one: quoted, or as the text of an element.
LANGUAGE_MARKER = re.compile(r"""['">]%s['"<]""" % LOCKED_LANGUAGE)
JSON_KEYS = {'id', 'body', 'timestamp', 'language', 'gif_url', 'user_id',
             'username'}
POST_MARKERS = re.compile(
    r'\b(Post\b|post_view|post_json|post_dicts?|post_page|Bookmark|'
    r'posts=|_post\.html|bookmarked_posts|listed_for|visible_to)')
BODY_PRINTS = re.compile(
    r"""\b(?:shown|post)(?:\.body\b|\[\s*['"]body['"]\s*\])"""
    r"""|\|\s*linkify\b""")
# The templates that print the text of a post (post.body, shown.body,
# item.post.body, or a PostView through the linkify filter) and why each is
# safe. A template that prints one and is not here fails TemplateGuardTests:
# it would show a locked post to everyone.
TEMPLATES_PRINTING_A_BODY = {
    'post/_body.html': 'prints the post_view of the viewer through the '
                       'linkify filter: the placeholder, escaped, for a post '
                       'that is locked for them',
    'post/body/_tags.html': 'reads shown.body set by post/_body.html, so a '
                            'locked post has no text to take a tag from',
    'moderation/_post_card.html': 'the moderation page: a moderator reads '
                                  'the post itself, by design',
    'moderation/queue.html': 'the moderation queue: a moderator reads the '
                             'post itself, by design',
    'list_moderation/review.html': 'item.post comes from post_dicts, which '
                                   'gives the placeholder for a post the '
                                   'moderator may not read',
    'creator_analytics/dashboard.html': 'the top posts of the creator who '
                                        'asks, whose text is the post_view of '
                                        'that creator: a post is never locked '
                                        'for its author',
}


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    MS_TRANSLATOR_KEY = 'test-token'


def matches(query, document):
    """Whether the document answers the query, for the clauses the posts
    search sends."""
    if 'multi_match' in query:
        words = query['multi_match']['query'].lower().split()
        text = ' '.join(str(document.get(field, ''))
                        for field in query['multi_match']['fields']).lower()
        return all(word in text for word in words)
    if 'bool' in query:
        clauses = query['bool']
        return (all(matches(q, document) for q in clauses.get('must', []))
                and all(matches(q, document)
                        for q in clauses.get('filter', []))
                and not any(matches(q, document)
                            for q in clauses.get('must_not', []))
                and (not clauses.get('should')
                     or any(matches(q, document)
                            for q in clauses['should'])))
    if 'exists' in query:
        return query['exists']['field'] in document
    if 'term' in query:
        (field, value), = query['term'].items()
        return document.get(field) == value
    if 'terms' in query:
        (field, values), = query['terms'].items()
        return document.get(field) in values
    raise AssertionError('a clause the fake index does not know: %r' % query)


class FakeIndex:
    """An Elasticsearch client that keeps the documents it is given."""

    def __init__(self):
        self.documents = {}
        self.queries = []

    def index(self, index, id, document):
        self.documents[int(id)] = dict(document)

    def delete(self, index, id):
        self.documents.pop(int(id), None)

    def search(self, index, query, from_, size):
        self.queries.append(query)
        hits = [post_id for post_id, document
                in sorted(self.documents.items())
                if matches(query, document)]
        return {'hits': {'total': {'value': len(hits)},
                         'hits': [{'_id': str(post_id)}
                                  for post_id in hits[from_:from_ + size]]}}


class RefusingIndex(FakeIndex):
    """An index that fails on the documents of the posts in `refused`, as an
    Elasticsearch that is down or rejects a write does."""

    def __init__(self, refused=()):
        super().__init__()
        self.refused = set(refused)

    def index(self, index, id, document):
        if int(id) in self.refused:
            raise RuntimeError('the index refused the document')
        super().index(index, id, document)


class GatingCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.index = FakeIndex()
        self.app.elasticsearch = self.index
        with self.app.app_context():
            db.create_all()
        self.ids = {}
        # The silver post carries a content warning, which the pages keep
        # the text of back from everyone who has not turned warnings off
        # (M0N-119). The readers of that post have, so what they may read is
        # on the page for the tests to find; carol, erin and the admin, who
        # may not, have not.
        for name in ('bob', 'carol', 'dave', 'erin'):
            self.ids[name] = self.add_user(
                name, show_cw_always=name in ('bob', 'dave'))
        self.ids['alice'] = self.add_user(
            'alice', is_creator=True, show_cw_always=True)
        self.ids['frank'] = self.add_user('frank', is_creator=True)
        self.ids['admin'] = self.add_user('admin', is_admin=True)
        self.silver = self.add_tier('alice', 'Silver', 500, 0)
        self.gold = self.add_tier('alice', 'Gold', 1000, 1)
        self.franks = self.add_tier('frank', 'Basic', 500, 0)
        self.plain = self.add_post(
            'alice', 'plain public post #zebratag')
        self.silver_post = self.add_post(
            'alice', SILVER_BODY,
            gif_url='https://media.giphy.com/media/qa-silver-gif/giphy.gif',
            required_tier_id=self.silver, content_warning=LOCKED_WARNING,
            language=LOCKED_LANGUAGE)
        self.gold_post = self.add_post(
            'alice', 'marmoset zebrafruit gold #zebratag',
            gif_url='https://media.giphy.com/media/qa-gold-gif/giphy.gif',
            required_tier_id=self.gold)
        self.subscribe('bob', 'alice', self.silver)
        self.subscribe('dave', 'alice', self.gold)
        self.subscribe('erin', 'frank', self.franks)
        with self.app.app_context():
            alice = db.session.get(User, self.ids['alice'])
            for name in ('bob', 'carol', 'dave'):
                db.session.get(User, self.ids[name]).follow(alice)
                for post_id in (self.silver_post, self.gold_post):
                    db.session.add(Bookmark(user_id=self.ids[name],
                                            post_id=post_id))
            db.session.commit()
            carol = db.session.get(User, self.ids['carol'])
            reading = create_list(carol, 'Reading')
            add_member(reading, carol, alice)
            self.list_id = reading.id
            dave = db.session.get(User, self.ids['dave'])
            saved = create_collection(dave, 'Saved', is_public=True)
            add_to_collection(saved, dave, self.gold_post)
            self.collection_id = saved.id

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def add_user(self, username, **fields):
        with self.app.app_context():
            user = User(username=username, email=username + '@example.com',
                        **fields)
            user.set_password('cat')
            db.session.add(user)
            db.session.commit()
            return user.id

    def add_tier(self, creator, name, price_cents, position):
        with self.app.app_context():
            tier = Tier(creator_id=self.ids[creator], name=name,
                        price_cents=price_cents, position=position)
            db.session.add(tier)
            db.session.commit()
            return tier.id

    def add_post(self, author, body, **fields):
        fields.setdefault('language', 'en')
        with self.app.app_context():
            post = Post(body=body, user_id=self.ids[author], **fields)
            db.session.add(post)
            db.session.commit()
            return post.id

    def link_event(self, post_id):
        """A published event of alice's, linked to the post."""
        with self.app.app_context():
            starts = utcnow() + timedelta(days=2)
            event = Event(creator_id=self.ids['alice'], title=EVENT_TITLE,
                          place='Zebra park', starts_at=starts,
                          ends_at=starts + timedelta(hours=2),
                          status='published')
            db.session.add(event)
            db.session.flush()
            db.session.get(Post, post_id).event_id = event.id
            db.session.commit()

    def build_subscription(self, subscriber, creator, tier_id,
                           status='active', ending=False, days_left=20):
        """A Subscription to add to the session in use."""
        tier = db.session.get(Tier, tier_id)
        now = utcnow()
        return Subscription(
            subscriber_id=self.ids[subscriber],
            creator_id=self.ids[creator], tier_id=tier_id,
            price_cents=tier.price_cents, status=status,
            cancel_at_period_end=ending,
            current_period_start=now - timedelta(days=30 - days_left),
            current_period_end=now + timedelta(days=days_left))

    def subscribe(self, subscriber, creator, tier_id, **fields):
        with self.app.app_context():
            db.session.add(self.build_subscription(
                subscriber, creator, tier_id, **fields))
            db.session.commit()

    def sign_in(self, username):
        client = self.app.test_client()
        response = client.post('/auth/login', data={'username': username,
                                                    'password': 'cat'})
        self.assertEqual(response.status_code, 302)
        return client

    def token_headers(self, username):
        with self.app.app_context():
            user = db.session.get(User, self.ids[username])
            token = user.get_token()
            db.session.commit()
        return {'Authorization': 'Bearer ' + token}

    def locked(self, post_id, username=None):
        """locked_for for a post and the user, anonymous without one."""
        with self.app.app_context():
            post = db.session.get(Post, post_id)
            viewer = AnonymousUserMixin() if username is None \
                else db.session.get(User, self.ids[username])
            return gating.locked_for(post, viewer)

    def assert_hides_the_secrets(self, text):
        for secret in SECRETS:
            self.assertNotIn(secret, text)
        self.assertNotRegex(text, LANGUAGE_MARKER)


class LockedForTests(GatingCase):
    def test_a_post_with_no_tier_is_open_to_everyone(self):
        for username in (None, 'carol', 'bob', 'admin', 'alice'):
            with self.subTest(viewer=username):
                self.assertFalse(self.locked(self.plain, username))

    def test_nobody_is_a_viewer_who_is_not_signed_in(self):
        with self.app.app_context():
            post = db.session.get(Post, self.silver_post)
            self.assertTrue(gating.locked_for(post, None))
            self.assertTrue(gating.locked_for(post, AnonymousUserMixin()))

    def test_the_author_always_reads_their_own_post(self):
        self.assertFalse(self.locked(self.silver_post, 'alice'))
        self.assertFalse(self.locked(self.gold_post, 'alice'))

    def test_a_signed_in_user_without_a_subscription_is_locked_out(self):
        self.assertTrue(self.locked(self.silver_post, 'carol'))
        self.assertTrue(self.locked(self.gold_post, 'carol'))

    def test_an_admin_is_locked_out_like_anyone_else(self):
        self.assertTrue(self.locked(self.silver_post, 'admin'))

    def test_a_subscriber_reads_their_tier_and_the_tiers_below(self):
        self.assertFalse(self.locked(self.silver_post, 'bob'))
        self.assertTrue(self.locked(self.gold_post, 'bob'))
        self.assertFalse(self.locked(self.silver_post, 'dave'))
        self.assertFalse(self.locked(self.gold_post, 'dave'))

    def test_a_subscription_to_another_creator_opens_nothing(self):
        self.assertTrue(self.locked(self.silver_post, 'erin'))
        self.assertTrue(self.locked(self.gold_post, 'erin'))

    def test_tiers_of_the_same_price_rank_alike(self):
        twin = self.add_tier('alice', 'Silver twin', 500, 2)
        twin_post = self.add_post('alice', 'twin', required_tier_id=twin)
        self.assertFalse(self.locked(twin_post, 'bob'))

    def test_a_past_due_subscriber_keeps_access(self):
        self.subscribe('carol', 'alice', self.silver, status='past_due')
        self.assertFalse(self.locked(self.silver_post, 'carol'))

    def test_a_cancelled_subscription_gives_no_access(self):
        self.subscribe('carol', 'alice', self.silver, status='cancelled')
        self.assertTrue(self.locked(self.silver_post, 'carol'))

    def test_a_subscription_ending_keeps_access_until_the_period_ends(self):
        self.subscribe('carol', 'alice', self.silver, ending=True,
                       days_left=5)
        self.assertFalse(self.locked(self.silver_post, 'carol'))

    def test_a_subscription_whose_period_ended_gives_no_access(self):
        self.subscribe('carol', 'alice', self.silver, ending=True,
                       days_left=-1)
        self.assertTrue(self.locked(self.silver_post, 'carol'))

    def test_a_past_due_subscription_that_was_ending_is_over_with_its_period(
            self):
        self.subscribe('carol', 'alice', self.silver, status='past_due',
                       ending=True, days_left=-1)
        self.assertTrue(self.locked(self.silver_post, 'carol'))

    def test_a_renewal_that_is_due_does_not_lock_an_active_subscriber(self):
        self.subscribe('carol', 'alice', self.silver, days_left=-1)
        self.assertFalse(self.locked(self.silver_post, 'carol'))

    def test_a_cancellation_takes_effect_for_the_next_check(self):
        self.assertFalse(self.locked(self.silver_post, 'bob'))
        with self.app.app_context():
            subscription = db.session.scalar(
                sa.select(Subscription).where(
                    Subscription.subscriber_id == self.ids['bob']))
            subscription.status = 'cancelled'
            db.session.commit()
        self.assertTrue(self.locked(self.silver_post, 'bob'))

    def test_the_readable_tiers_follow_the_subscription(self):
        with self.app.app_context():
            ids = {name: gating.readable_tier_ids(
                db.session.get(User, self.ids[name]))
                for name in ('bob', 'carol', 'dave')}
            self.assertEqual(ids['bob'], {self.silver})
            self.assertEqual(ids['carol'], set())
            self.assertEqual(ids['dave'], {self.silver, self.gold})
            self.assertEqual(gating.readable_tier_ids(None), set())


class PostViewTests(GatingCase):
    def view_of(self, post_id, username):
        with self.app.test_request_context():
            post = db.session.get(Post, post_id)
            viewer = db.session.get(User, self.ids[username])
            view = post_view(post, viewer)
            return (view.locked, str(view.body), view.gif_url,
                    post_json(post, viewer))

    def test_a_locked_post_shows_the_placeholder_and_no_gif(self):
        locked, body, gif_url, data = self.view_of(self.silver_post, 'carol')
        self.assertTrue(locked)
        self.assertEqual(body, LOCKED_TEXT)
        self.assertIsNone(gif_url)
        self.assertEqual(data['body'], LOCKED_TEXT)
        self.assertIsNone(data['gif_url'])
        self.assertEqual(set(data), JSON_KEYS)
        self.assert_hides_the_secrets(str(data))

    def test_the_placeholder_is_the_text_the_spec_gives(self):
        with self.app.test_request_context():
            self.assertEqual(str(LOCKED_BODY), LOCKED_TEXT)

    def test_a_subscriber_reads_the_post(self):
        locked, body, gif_url, data = self.view_of(self.silver_post, 'bob')
        self.assertFalse(locked)
        self.assertEqual(body, SILVER_BODY)
        self.assertIn('qa-silver-gif', gif_url)
        self.assertEqual(data['body'], body)
        self.assertEqual(set(data), JSON_KEYS)

    def test_a_listing_carries_nothing_derived_from_a_locked_post(self):
        with self.app.test_request_context():
            posts = [db.session.get(Post, post_id)
                     for post_id in (self.plain, self.silver_post)]
            carol = db.session.get(User, self.ids['carol'])
            bob = db.session.get(User, self.ids['bob'])
            hidden = {item['id']: item for item in post_dicts(posts, carol)}
            shown = {item['id']: item for item in post_dicts(posts, bob)}
        self.assertEqual(hidden[self.plain]['tags'], ['zebratag'])
        locked = hidden[self.silver_post]
        self.assertEqual(locked['body'], LOCKED_TEXT)
        self.assertIsNone(locked['gif_url'])
        self.assertEqual(locked['tags'], [])
        self.assertIsNone(locked['content_warning'])
        self.assert_hides_the_secrets(str(locked))
        self.assertCountEqual(shown[self.silver_post]['tags'],
                              ['zebratag', LOCKED_TAG])
        self.assertEqual(shown[self.silver_post]['content_warning'],
                         LOCKED_WARNING)
        self.assertIn('zebrafruit', shown[self.silver_post]['body'])

    def test_a_locked_post_gives_no_language_edit_time_or_article(self):
        with self.app.test_request_context():
            article = Article(author_id=self.ids['alice'], title='draft',
                              slug='draft', status='draft')
            db.session.add(article)
            db.session.commit()
            silver = db.session.get(Post, self.silver_post)
            silver.edited_at = utcnow()
            silver.article_id = article.id
            db.session.commit()
            carol = db.session.get(User, self.ids['carol'])
            bob = db.session.get(User, self.ids['bob'])
            hidden = post_dicts([silver], carol)[0]
            shown = post_dicts([silver], bob)[0]
            hidden_json = post_json(silver, carol)
            shown_json = post_json(silver, bob)
            article_id = article.id
        self.assertEqual(set(hidden), set(POST_KEYS))
        for key in ('language', 'edited_at', 'article_id'):
            self.assertIsNone(hidden[key], key)
        self.assertEqual(hidden['tags'], [])
        self.assertIsNone(hidden_json['language'])
        self.assertEqual(set(hidden_json), JSON_KEYS)
        self.assertEqual(shown['language'], LOCKED_LANGUAGE)
        self.assertIsNotNone(shown['edited_at'])
        self.assertEqual(shown['article_id'], article_id)
        self.assertEqual(shown_json['language'], LOCKED_LANGUAGE)


class PostBoxTests(GatingCase):
    def post_locked(self, username, tier_id, body='for the tier'):
        client = self.sign_in(username)
        return client, client.post('/index', data={
            'post': body, 'required_tier_id': str(tier_id)})

    def count(self, body):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(Post)
                .where(Post.body == body))

    def test_a_creator_limits_a_post_to_their_own_tier(self):
        _, response = self.post_locked('alice', self.gold, 'gold only')
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            post = db.session.scalar(
                sa.select(Post).where(Post.body == 'gold only'))
            self.assertEqual(post.required_tier_id, self.gold)

    def test_a_creator_cannot_use_another_creators_tier(self):
        _, response = self.post_locked('alice', self.franks, 'sneaky')
        self.assertEqual(response.status_code, 200)
        self.assertIn('That tier cannot be used.',
                      response.get_data(as_text=True))
        self.assertEqual(self.count('sneaky'), 0)

    def test_a_user_who_is_not_a_creator_cannot_lock_a_post(self):
        _, response = self.post_locked('bob', self.silver, 'not mine')
        self.assertEqual(response.status_code, 200)
        self.assertIn('That tier cannot be used.',
                      response.get_data(as_text=True))
        self.assertEqual(self.count('not mine'), 0)

    def test_a_creator_who_turned_the_mode_off_cannot_lock_a_post(self):
        with self.app.app_context():
            db.session.get(User, self.ids['alice']).is_creator = False
            db.session.commit()
        client, response = self.post_locked(
            'alice', self.gold, 'was a creator')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.count('was a creator'), 0)
        self.assertNotIn('post-tier-select',
                         client.get('/index').get_data(as_text=True))

    def test_a_creator_sees_the_tier_select_and_a_reader_does_not(self):
        self.assertIn('data-testid="post-tier-select"',
                      self.sign_in('alice').get('/index')
                      .get_data(as_text=True))
        self.assertNotIn('post-tier-select',
                         self.sign_in('bob').get('/index')
                         .get_data(as_text=True))


class SearchTests(GatingCase):
    def search(self, username, expression='marmoset', page=1, per_page=10):
        with self.app.app_context():
            posts, total = Post.search(
                expression, page, per_page,
                viewer=db.session.get(User, self.ids[username]))
            return [post.id for post in posts], total

    def test_a_word_only_a_locked_post_holds_finds_nothing_for_a_stranger(
            self):
        self.assertEqual(self.search('carol'), ([], 0))
        self.assertEqual(self.search('carol', 'zebrafruit'), ([], 0))
        self.assertEqual(self.search('admin', 'zebrafruit'), ([], 0))

    def test_a_subscriber_finds_the_posts_of_their_tier_only(self):
        self.assertEqual(self.search('bob'), ([self.silver_post], 1))
        self.assertEqual(
            self.search('dave'), ([self.silver_post, self.gold_post], 2))

    def test_the_author_finds_their_own_locked_posts(self):
        self.assertEqual(
            self.search('alice'), ([self.silver_post, self.gold_post], 2))

    def test_a_search_without_a_viewer_finds_no_locked_post(self):
        with self.app.app_context():
            posts, total = Post.search('marmoset', 1, 10)
            self.assertEqual((list(posts), total), ([], 0))
            posts, total = Post.search('plain', 1, 10)
            self.assertEqual(([post.id for post in posts], total),
                             ([self.plain], 1))

    def test_a_search_without_a_viewer_still_asks_the_index_to_filter(self):
        with self.app.app_context():
            Post.search('marmoset', 1, 10)
        sent = self.index.queries[-1]['bool']['filter']
        self.assertEqual(sent, [gating.search_filter(None)])

    def test_the_index_is_asked_to_leave_locked_posts_out(self):
        open_post = {'term': {'required_tier_id': OPEN_TIER}}
        self.search('carol')
        should = self.index.queries[-1]['bool']['filter'][0]['bool']['should']
        self.assertEqual(
            should, [open_post, {'term': {'user_id': self.ids['carol']}}])
        self.search('bob')
        should = self.index.queries[-1]['bool']['filter'][0]['bool']['should']
        self.assertEqual(
            should, [open_post, {'term': {'user_id': self.ids['bob']}},
                     {'terms': {'required_tier_id': [self.silver]}}])
        self.assertEqual(
            gating.search_filter(None),
            {'bool': {'should': [open_post], 'minimum_should_match': 1}})

    def test_every_post_says_in_the_index_whether_it_is_locked(self):
        alice = self.ids['alice']
        for post_id, tier_id in ((self.plain, OPEN_TIER),
                                 (self.silver_post, self.silver),
                                 (self.gold_post, self.gold)):
            document = self.index.documents[post_id]
            self.assertEqual(document['required_tier_id'], tier_id)
            self.assertEqual(document['user_id'], alice)

    def strip_markers(self, *post_ids):
        """Make the documents of these posts what an index written before
        posts carried their tier holds."""
        for post_id in post_ids:
            document = self.index.documents[post_id]
            del document['required_tier_id'], document['user_id']

    def test_a_document_without_the_marker_matches_nobody(self):
        self.strip_markers(self.plain, self.silver_post)
        self.assertEqual(self.search('carol', 'plain'), ([], 0))
        self.assertEqual(self.search('carol'), ([], 0))
        self.assertEqual(self.search('bob'), ([], 0))
        self.assertEqual(self.search('alice', 'plain'), ([], 0))
        self.assertEqual(self.search('alice'), ([self.gold_post], 1))

    def test_a_legacy_document_is_never_counted_or_paged_to(self):
        for number in range(3):
            self.add_post('alice', 'marmoset public %d' % number)
        legacy = [self.add_post('alice', 'marmoset legacy %d' % number,
                                required_tier_id=self.gold)
                  for number in range(4)]
        self.strip_markers(*legacy)
        self.assertEqual(self.search('carol', per_page=3)[1], 3)
        with mock.patch.dict(self.app.config, {'POSTS_PER_PAGE': 3}):
            html = self.sign_in('carol').get(
                '/search?q=marmoset').get_data(as_text=True)
        self.assertEqual(len(re.findall(r'<span id="post\d+">', html)), 3)
        self.assertNotIn('Older posts', html)
        self.assert_hides_the_secrets(html)

    def test_reindexing_the_posts_writes_the_marker_everywhere(self):
        self.strip_markers(self.plain, self.silver_post, self.gold_post)
        self.assertEqual(self.search('bob'), ([], 0))
        result = self.app.test_cli_runner().invoke(args=['reindex-posts'])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('posts_reindexed: 3', result.output)
        self.assertEqual(self.search('carol', 'plain'), ([self.plain], 1))
        self.assertEqual(self.search('carol'), ([], 0))
        self.assertEqual(self.search('bob'), ([self.silver_post], 1))
        self.assertEqual(
            self.index.documents[self.gold_post]['required_tier_id'],
            self.gold)

    def test_reindexing_needs_the_search_to_be_configured(self):
        self.app.elasticsearch = None
        result = self.app.test_cli_runner().invoke(args=['reindex-posts'])
        self.assertEqual(result.exit_code, 1)
        self.assertIn('Elasticsearch is not configured', result.output)

    def reindex(self):
        return self.app.test_cli_runner().invoke(args=['reindex-posts'])

    def test_reindexing_works_in_batches_of_500(self):
        self.assertEqual(REINDEX_BATCH, 500)

    def test_reindexing_reaches_every_post_across_the_batches(self):
        extra = [self.add_post('alice', 'marmoset open %d' % number)
                 for number in range(2)]
        every = [self.plain, self.silver_post, self.gold_post] + extra
        self.index.documents.clear()
        with mock.patch('app.models.REINDEX_BATCH', 2):
            result = self.reindex()
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn('posts_reindexed: 5', result.output)
        self.assertEqual(sorted(self.index.documents), sorted(every))

    def test_an_index_error_stops_only_its_batch_and_is_reported(self):
        extra = [self.add_post('alice', 'marmoset open %d' % number)
                 for number in range(3)]
        every = sorted([self.plain, self.silver_post, self.gold_post] + extra)
        refusing = RefusingIndex(refused={every[2]})
        self.app.elasticsearch = refusing
        with mock.patch('app.models.REINDEX_BATCH', 2):
            result = self.reindex()
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertEqual(sorted(refusing.documents),
                         [every[0], every[1], every[4], every[5]])
        self.assertIn('posts_reindexed: 4', result.output)
        self.assertNotIn('posts_reindexed: 6', result.output)
        self.assertIn('posts %d to %d' % (every[2], every[3]), result.output)
        self.assertIn('RuntimeError', result.output)
        self.assertNotIn('the index refused the document', result.output)
        self.assert_hides_the_secrets(result.output)

    def test_reindexing_again_after_an_error_writes_what_is_missing(self):
        every = [self.plain, self.silver_post, self.gold_post]
        refusing = RefusingIndex(refused={self.silver_post})
        self.app.elasticsearch = refusing
        with mock.patch('app.models.REINDEX_BATCH', 1):
            first = self.reindex()
        self.assertEqual(first.exit_code, 1, first.output)
        self.assertEqual(sorted(refusing.documents),
                         [self.plain, self.gold_post])
        refusing.refused.clear()
        with mock.patch('app.models.REINDEX_BATCH', 1):
            second = self.reindex()
        self.assertEqual(second.exit_code, 0, second.output)
        self.assertIn('posts_reindexed: 3', second.output)
        self.assertEqual(sorted(refusing.documents), sorted(every))

    def test_the_total_and_the_next_page_never_count_a_locked_post(self):
        for number in range(3):
            self.add_post('alice', 'marmoset public %d' % number)
        with mock.patch.dict(self.app.config, {'POSTS_PER_PAGE': 3}):
            stranger = self.sign_in('carol').get('/search?q=marmoset')
            subscriber = self.sign_in('bob').get('/search?q=marmoset')
        stranger_html = stranger.get_data(as_text=True)
        self.assertEqual(stranger.status_code, 200)
        self.assertEqual(len(re.findall(r'<span id="post\d+">',
                                        stranger_html)), 3)
        self.assertNotIn('Older posts', stranger_html)
        self.assert_hides_the_secrets(stranger_html)
        self.assertIn('Older posts', subscriber.get_data(as_text=True))

    def test_the_search_page_shows_a_subscriber_the_posts_of_their_tier(self):
        html = self.sign_in('bob').get('/search?q=marmoset').get_data(
            as_text=True)
        self.assertIn('zebrafruit silver', html)
        self.assertNotIn('zebrafruit gold', html)


class MuteTests(GatingCase):
    def mute(self, kind, value, username='carol'):
        with self.app.app_context():
            add_mute(db.session.get(User, self.ids[username]), kind, value)
            db.session.commit()

    def explore(self, username='carol'):
        return self.sign_in(username).get('/explore').get_data(as_text=True)

    def test_a_muted_word_does_not_tell_what_a_locked_post_says(self):
        self.mute('word', 'zebrafruit')
        html = self.explore()
        self.assertIn('id="post%d"' % self.silver_post, html)
        self.assertIn(LOCKED_TEXT, html)

    def test_a_muted_tag_leaves_the_posts_open_to_all_and_keeps_the_locked(
            self):
        self.mute('tag', 'zebratag')
        html = self.explore()
        self.assertNotIn('id="post%d"' % self.plain, html)
        self.assertIn('id="post%d"' % self.silver_post, html)


    def test_a_muted_word_applies_to_a_locked_post_the_viewer_can_read(self):
        self.mute('word', 'zebrafruit', 'bob')
        html = self.explore('bob')
        self.assertNotIn('id="post%d"' % self.silver_post, html)
        self.assertIn('id="post%d"' % self.gold_post, html)
        self.assertIn(LOCKED_TEXT, html)
        self.assert_hides_the_secrets(html)

    def test_a_muted_tag_applies_to_the_tiers_the_viewer_holds(self):
        self.mute('tag', 'zebratag', 'bob')
        html = self.explore('bob')
        for post_id in (self.plain, self.silver_post):
            self.assertNotIn('id="post%d"' % post_id, html)
        self.assertIn('id="post%d"' % self.gold_post, html)

    def test_an_author_mutes_their_own_locked_post_like_any_other(self):
        self.mute('word', 'zebrafruit', 'alice')
        html = self.explore('alice')
        for post_id in (self.silver_post, self.gold_post):
            self.assertNotIn('id="post%d"' % post_id, html)
        self.assertIn('id="post%d"' % self.plain, html)


class TagTests(GatingCase):
    """A hashtag comes from the text of a post, so a listing that picks posts
    by tag leaves out the locked ones: it would tell what they say."""

    def tag_page_ids(self, username):
        html = self.sign_in(username).get('/tag/zebratag').get_data(
            as_text=True)
        return {int(post_id) for post_id
                in re.findall(r'<span id="post(\d+)">', html)}

    def ids_of(self, query_function, username, *args):
        with self.app.app_context():
            viewer = db.session.get(User, self.ids[username])
            return set(db.session.scalars(
                query_function(viewer, *args).with_only_columns(Post.id)))

    def test_the_tag_page_lists_the_posts_the_viewer_may_read(self):
        self.assertEqual(self.tag_page_ids('carol'), {self.plain})
        self.assertEqual(self.tag_page_ids('bob'),
                         {self.plain, self.silver_post})
        self.assertEqual(self.tag_page_ids('dave'),
                         {self.plain, self.silver_post, self.gold_post})
        self.assertEqual(self.tag_page_ids('alice'),
                         {self.plain, self.silver_post, self.gold_post})

    def test_the_tag_api_lists_the_posts_the_viewer_may_read(self):
        for username, expected in (
                ('carol', {self.plain}),
                ('bob', {self.plain, self.silver_post})):
            response = self.app.test_client().get(
                '/api/tags/zebratag/posts',
                headers=self.token_headers(username))
            self.assertEqual({item['id']
                              for item in response.get_json()['items']},
                             expected)

    def test_a_followed_tag_does_not_bring_a_locked_post_home(self):
        with self.app.app_context():
            follow_tag(db.session.get(User, self.ids['erin']), 'zebratag')
        self.assertEqual(self.ids_of(tag_posts_query, 'erin', 'zebratag'),
                         {self.plain})
        self.assertEqual(self.ids_of(home_query, 'erin'), {self.plain})

    def test_a_subscriber_gets_the_followed_tags_posts_of_their_tier(self):
        with self.app.app_context():
            bob = db.session.get(User, self.ids['bob'])
            bob.unfollow(db.session.get(User, self.ids['alice']))
            follow_tag(bob, 'zebratag')
            db.session.commit()
        self.assertEqual(self.ids_of(home_query, 'bob'),
                         {self.plain, self.silver_post})

    def test_a_locked_post_adds_nothing_to_the_trending_scores(self):
        with self.app.app_context():
            scores = trending_scores(utcnow() + timedelta(minutes=1))
            (_, count), = scores.values()
        self.assertEqual(count, 1)


class CacheTests(GatingCase):
    """What a request knows of the tiers a viewer may read is kept for the
    request and dropped when a subscription changes."""

    def setUp(self):
        super().setUp()
        self.cache_app_context = self.app.app_context()
        self.cache_app_context.push()
        self.post = db.session.get(Post, self.gold_post)
        self.carol = db.session.get(User, self.ids['carol'])
        self.dave = db.session.get(User, self.ids['dave'])

    def tearDown(self):
        db.session.remove()
        self.cache_app_context.pop()
        super().tearDown()

    def test_a_subscription_made_in_the_request_opens_the_post_at_once(self):
        with self.app.test_request_context():
            self.assertTrue(gating.locked_for(self.post, self.carol))
            db.session.add(self.build_subscription(
                'carol', 'alice', self.gold))
            db.session.commit()
            self.assertFalse(gating.locked_for(self.post, self.carol))

    def test_a_flushed_subscription_opens_the_post_before_the_commit(self):
        with self.app.test_request_context():
            self.assertTrue(gating.locked_for(self.post, self.carol))
            db.session.add(self.build_subscription(
                'carol', 'alice', self.gold))
            db.session.flush()
            self.assertFalse(gating.locked_for(self.post, self.carol))

    def test_a_rollback_takes_back_what_the_request_had_seen(self):
        with self.app.test_request_context():
            db.session.add(self.build_subscription(
                'carol', 'alice', self.gold))
            db.session.flush()
            self.assertFalse(gating.locked_for(self.post, self.carol))
            db.session.rollback()
            self.assertTrue(gating.locked_for(self.post, self.carol))

    def test_a_bulk_cancellation_locks_the_post_at_once(self):
        with self.app.test_request_context():
            self.assertFalse(gating.locked_for(self.post, self.dave))
            db.session.execute(
                sa.update(Subscription)
                .where(Subscription.subscriber_id == self.ids['dave'])
                .values(status='cancelled'))
            self.assertTrue(gating.locked_for(self.post, self.dave))

    def test_a_changed_tier_price_is_seen_at_once(self):
        silver = db.session.get(Post, self.silver_post)
        with self.app.test_request_context():
            self.assertFalse(gating.locked_for(silver, self.dave))
            db.session.execute(
                sa.update(Tier).where(Tier.id == self.silver)
                .values(price_cents=5000))
            self.assertTrue(gating.locked_for(silver, self.dave))

    def test_the_next_request_looks_again_though_g_is_shared(self):
        with self.app.test_request_context():
            self.assertTrue(gating.locked_for(self.post, self.carol))
        db.session.add(self.build_subscription('carol', 'alice', self.gold))
        db.session.commit()
        with self.app.test_request_context():
            self.assertFalse(gating.locked_for(self.post, self.carol))

    def test_nothing_is_kept_outside_a_request(self):
        self.assertTrue(gating.locked_for(self.post, self.carol))
        db.session.add(self.build_subscription('carol', 'alice', self.gold))
        db.session.commit()
        self.assertFalse(gating.locked_for(self.post, self.carol))

    def test_another_moment_is_never_kept(self):
        with self.app.test_request_context():
            later = utcnow() + timedelta(days=40)
            self.assertEqual(gating.readable_tier_ids(self.dave, later),
                             frozenset())
            self.assertEqual(gating.readable_tier_ids(self.dave),
                             {self.silver, self.gold})


class QueryCountTests(GatingCase):
    """A listing pays for who may read what once, not once per locked post."""

    def count_statements(self, work):
        statements = []

        def record(conn, cursor, statement, parameters, context, many):
            statements.append(statement)

        with self.app.app_context():
            engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', record)
        try:
            work()
        finally:
            sa.event.remove(engine, 'before_cursor_execute', record)
        return len(statements)

    def locked_posts(self, count):
        return [self.add_post('alice', 'marmoset locked %d' % number,
                              required_tier_id=(self.silver, self.gold)[
                                  number % 2])
                for number in range(count)]

    def cost(self, post_ids, username, work):
        """The statements `work(posts, viewer)` runs in one request."""
        with self.app.test_request_context():
            viewer = db.session.get(User, self.ids[username])
            posts = [db.session.get(Post, post_id) for post_id in post_ids]
            return self.count_statements(lambda: work(posts, viewer))

    def test_the_tiers_are_looked_up_once_for_any_number_of_posts(self):
        post_ids = self.locked_posts(30)
        for username in ('carol', 'bob', 'dave'):
            statements = self.cost(
                post_ids * 3, username,
                lambda posts, viewer: [gating.locked_for(post, viewer)
                                       for post in posts])
            self.assertEqual(statements, 1, username)

    def test_a_listing_of_30_locked_posts_costs_what_one_of_3_costs(self):
        post_ids = self.locked_posts(30)
        for username in ('carol', 'bob'):
            few = self.cost(post_ids[:3], username,
                            lambda posts, viewer: post_dicts(posts, viewer))
            many = self.cost(post_ids, username,
                             lambda posts, viewer: post_dicts(posts, viewer))
            self.assertEqual(many, few, username)

    def test_a_search_pays_the_same_for_30_locked_hits_as_for_2(self):
        def search_cost():
            found = []
            with self.app.test_request_context():
                dave = db.session.get(User, self.ids['dave'])
                statements = self.count_statements(
                    lambda: found.extend(
                        Post.search('marmoset', 1, 50, viewer=dave)[0]))
            return statements, len(found)

        few, few_found = search_cost()
        self.locked_posts(28)
        many, many_found = search_cost()
        self.assertEqual((few_found, many_found), (2, 30))
        self.assertEqual(many, few)


class HistoryAndTranslationTests(GatingCase):
    """The history and the translation of a locked post go to the people who
    may read it, and to nobody else."""

    def history(self, post_id, username):
        with self.app.app_context():
            viewer = None if username is None \
                else db.session.get(User, self.ids[username])
            post = db.session.get(Post, post_id)
            return [version.body for version in post_history(post, viewer)]

    def assert_not_found(self, work):
        with self.assertRaises(PostExtError) as raised:
            work()
        self.assertEqual(raised.exception.status, 404)

    def test_the_author_and_a_subscriber_read_the_history(self):
        for username in ('alice', 'bob', 'dave'):
            self.assertEqual(self.history(self.silver_post, username),
                             [SILVER_BODY], username)
        self.assertEqual(self.history(self.gold_post, 'dave'),
                         ['marmoset zebrafruit gold #zebratag'])

    def test_nobody_else_gets_the_history_of_a_locked_post(self):
        for post_id, username in ((self.silver_post, 'carol'),
                                  (self.silver_post, 'admin'),
                                  (self.silver_post, 'erin'),
                                  (self.silver_post, None),
                                  (self.gold_post, 'bob')):
            with self.subTest(post=post_id, viewer=username):
                self.assert_not_found(
                    lambda: self.history(post_id, username))

    def test_the_history_of_an_open_post_stays_open(self):
        for username in ('carol', 'alice', None):
            self.assertEqual(self.history(self.plain, username),
                             ['plain public post #zebratag'])

    def test_the_history_needs_to_be_told_who_is_asking(self):
        with self.app.app_context():
            post = db.session.get(Post, self.plain)
            with self.assertRaises(TypeError):
                post_history(post)

    def translate(self, username, post_id):
        with self.app.app_context():
            user = db.session.get(User, self.ids[username])
            post = db.session.get(Post, post_id)
            return translate_post(user, post, SUPPORTED_LANGUAGES[0])

    def test_a_stranger_cannot_translate_a_locked_post(self):
        with mock.patch('app.posts_ext.translation.gemini.call') as call:
            for username in ('carol', 'admin', 'erin'):
                with self.subTest(viewer=username):
                    self.assert_not_found(
                        lambda: self.translate(username, self.silver_post))
            self.assert_not_found(
                lambda: self.translate('bob', self.gold_post))
        call.assert_not_called()

    def test_a_subscriber_translates_the_post_of_their_tier(self):
        with self.app.app_context():
            db.session.execute(
                sa.update(Post).where(Post.id == self.silver_post)
                .values(language=SUPPORTED_LANGUAGES[0]))
            db.session.commit()
        with mock.patch('app.posts_ext.translation.gemini.call') as call:
            result = self.translate('bob', self.silver_post)
        call.assert_not_called()
        self.assertEqual(result.text, SILVER_BODY)


class ReaderPathTests(GatingCase):
    """The digest, the For you feed, the likes and the signals read posts
    without going through a listing, so each of them leaves out or ignores
    what the user may not read."""

    def tagged_posts(self):
        return {self.plain, self.silver_post, self.gold_post}

    def seed_for_you(self, username, post_ids, factor='tag'):
        with self.app.app_context():
            user_id = self.ids[username]
            db.session.add(ForYouRun(user_id=user_id, computed_at=utcnow()))
            tag_id = db.session.scalar(
                sa.select(Tag.id).where(Tag.name == 'zebratag'))
            for rank, post_id in enumerate(post_ids):
                db.session.add(ForYouEntry(
                    user_id=user_id, rank=rank, post_id=post_id,
                    score=10.0 - rank, factor=factor, factor_ref=tag_id))
            db.session.commit()

    def test_the_for_you_candidates_leave_out_the_locked_posts(self):
        with self.app.app_context():
            ids = {}
            for username in ('carol', 'bob', 'dave', 'erin'):
                viewer = db.session.get(User, self.ids[username])
                ids[username] = set(db.session.scalars(
                    candidate_query(viewer, utcnow()).with_only_columns(
                        Post.id)))
        self.assertEqual(ids['carol'], {self.plain})
        self.assertEqual(ids['erin'], {self.plain})
        self.assertEqual(ids['bob'], {self.plain, self.silver_post})
        self.assertEqual(ids['dave'], self.tagged_posts())

    def test_the_for_you_page_leaves_out_a_post_locked_since_the_list_was_built(
            self):
        self.seed_for_you('carol', [self.silver_post, self.plain,
                                    self.gold_post])
        self.seed_for_you('bob', [self.gold_post, self.silver_post])
        with self.app.test_request_context():
            carol = db.session.get(User, self.ids['carol'])
            bob = db.session.get(User, self.ids['bob'])
            carol_items, _ = read_page(carol)
            bob_items, _ = read_page(bob)
        self.assertEqual([item['id'] for item in carol_items], [self.plain])
        self.assertEqual([item['id'] for item in bob_items],
                         [self.silver_post])
        self.assert_hides_the_secrets(str(carol_items))

    def test_the_digest_never_carries_a_post_the_reader_cannot_read(self):
        self.seed_for_you('carol', [self.silver_post, self.plain,
                                    self.gold_post])
        self.seed_for_you('bob', [self.gold_post, self.silver_post,
                                  self.plain])
        with self.app.app_context():
            carol = db.session.get(User, self.ids['carol'])
            bob = db.session.get(User, self.ids['bob'])
            everything = [self.silver_post, self.plain, self.gold_post]
            self.assertEqual(shown_ids(carol, everything), {self.plain})
            self.assertEqual(shown_ids(bob, everything),
                             {self.plain, self.silver_post})
            now = utcnow()
            self.assertEqual([post.id for post in stored_posts(carol, now)],
                             [self.plain])
            self.assertEqual([post.id for post in stored_posts(bob, now)],
                             [self.silver_post, self.plain])

    def test_a_user_cannot_like_a_post_they_cannot_read(self):
        with self.app.app_context():
            carol = db.session.get(User, self.ids['carol'])
            bob = db.session.get(User, self.ids['bob'])
            silver = db.session.get(Post, self.silver_post)
            plain = db.session.get(Post, self.plain)
            with self.assertRaises(FeedError) as raised:
                like_post(carol, silver)
            self.assertEqual(raised.exception.status, 404)
            self.assertEqual(like_post(carol, plain), 1)
            self.assertEqual(like_post(bob, silver), 1)

    def tag_affinities(self, username):
        with self.app.app_context():
            return set(db.session.scalars(
                sa.select(Affinity.score).where(
                    Affinity.user_id == self.ids[username],
                    Affinity.kind == 'tag')))

    def test_saving_a_locked_post_says_nothing_of_its_tags(self):
        with self.app.app_context():
            carol = db.session.get(User, self.ids['carol'])
            carol.add_bookmark(db.session.get(Post, self.silver_post))
            db.session.commit()
        self.assertEqual(self.tag_affinities('carol'), set())

    def test_saving_a_post_they_can_read_still_weighs_its_tags(self):
        with self.app.app_context():
            carol = db.session.get(User, self.ids['carol'])
            bob = db.session.get(User, self.ids['bob'])
            carol.add_bookmark(db.session.get(Post, self.plain))
            bob.add_bookmark(db.session.get(Post, self.silver_post))
            db.session.commit()
        self.assertEqual(len(self.tag_affinities('carol')), 1)
        self.assertEqual(len(self.tag_affinities('bob')), 1)


class RouteCase(GatingCase):
    """Every route that returns posts, driven as a user without the tier."""

    # endpoint: (method, path, status, shows the placeholder, body to send).
    # A status of None is not checked. A route with None that still answers
    # 501, a stub its card has not filled, is not asserted on until it does:
    # test_a_route_that_is_still_a_stub_is_said_to_be_skipped names them.
    COVERED = {
        'main.index': ('GET', '/index', 200, True, None),
        'main.explore': ('GET', '/explore', 200, True, None),
        'main.user': ('GET', '/user/alice', 200, True, None),
        'main.search': ('GET', '/search?q=marmoset', 200, False, None),
        'main.bookmarks': ('GET', '/bookmarks', 200, True, None),
        'main.post_permalink': ('GET', '/post/{silver}', 200, True, None),
        'main.tag_page': ('GET', '/tag/zebratag', 200, False, None),
        'main.for_you': ('GET', '/for-you', 200, False, None),
        'main.report_post': ('GET', '/post/{silver}/report', 200, True, None),
        'api.get_bookmarks': ('GET', '/api/users/{carol}/bookmarks', 200,
                              True, None),
        'api.create_bookmark': ('POST', '/api/users/{carol}/bookmarks', None,
                                True, {'post_id': '{silver}'}),
        'api.get_list_timeline': ('GET', '/api/lists/{list}/timeline', 200,
                                  True, None),
        'api.get_collection_posts': ('GET', '/api/collections/{collection}'
                                     '/posts', 200, True, None),
        'api.tag_posts': ('GET', '/api/tags/zebratag/posts', 200, False,
                          None),
        'api.for_you_feed': ('GET', '/api/feed/for-you', 200, False, None),
        'main.reveal_post': ('GET', '/posts/{silver}/reveal', 404, False,
                             None),
        'main.post_history_page': ('GET', '/post/{silver}/history', 404,
                                   False, None),
        'main.edit_post_page': ('GET', '/post/{silver}/edit', 403, False,
                                None),
        'main.translate_post_text': ('POST', '/post/{silver}/translate', 403,
                                     False, {'lang': 'fr'}),
        'api.get_post_history': ('GET', '/api/posts/{silver}/history', 404,
                                 False, None),
        'api.get_translation': ('GET', '/api/posts/{silver}/translation'
                                '?lang=fr', 403, False, None),
        'api.get_post_tips': ('GET', '/api/posts/{silver}/tips', 404, False,
                              None),
        'api.tip_post': ('POST', '/api/posts/{silver}/tips', 404, False,
                         {'amount': 5, 'idempotency_key': 'gating-tip'}),
    }
    # Routes that mention a post and show no text of it to a reader: the
    # moderation page is the one place a moderator reads a locked post, and
    # an appeal answers with a redirect.
    NOT_RETURNING_TEXT = {
        'main.moderation_post': 'the moderation page shows the post itself',
        'main.appeal_post': 'answers with a redirect',
        'api.add_collection_post': 'owner only, and for a post the owner '
                                   'reads (test_a_collection_refuses_...)',
        'api.approve_agent_draft': 'answers with the agent draft the owner '
                                   'approves, which is never a post of '
                                   'someone else (a draft is built from open '
                                   'posts only, app.agents.checks)',
        'api.update_post': 'the author only (403 for anyone else), and it '
                           'answers with the author\'s own post, which is '
                           'never locked for them',
        'main.out': 'answers with a redirect, never with text, and a locked '
                    'post has no link to follow '
                    '(test_a_locked_posts_links_are_followed_by_nobody_else)',
        'main.brand_offer_action': 'answers with a redirect; the post it '
                                   'creates is the sponsored post the brand '
                                   'approved, and the page never prints it',
        'main.moderation_list_report': 'moderators only; the preview of a '
                                       'reported collection reads its posts '
                                       'through post_dicts as the moderator, '
                                       'so a locked post is the placeholder '
                                       '(list_moderation/review.html is in '
                                       'TEMPLATES_PRINTING_A_BODY for it)',
    }

    def fill(self, value):
        names = {'silver': self.silver_post, 'carol': self.ids['carol'],
                 'list': self.list_id, 'collection': self.collection_id}
        if isinstance(value, dict):
            return {key: names[inner[1:-1]] if isinstance(inner, str)
                    and inner.startswith('{') else inner
                    for key, inner in value.items()}
        return value.format(**names)

    def drive(self, username, endpoint):
        method, path, _, _, body = self.COVERED[endpoint]
        path = self.fill(path)
        if path.startswith('/api/'):
            client, headers = self.app.test_client(), \
                self.token_headers(username)
        else:
            client, headers = self.sign_in(username), {}
        if method == 'GET':
            return client.get(path, headers=headers)
        return client.post(path, headers=headers,
                           json=None if body is None else self.fill(body))

    def endpoints_returning_posts(self):
        found = set()
        for rule in self.app.url_map.iter_rules():
            if rule.endpoint == 'static':
                continue
            try:
                source = inspect.getsource(self.app.view_functions[
                    rule.endpoint])
            except (OSError, TypeError):
                continue
            if POST_MARKERS.search(source):
                found.add(rule.endpoint)
        return found

    def test_every_route_that_returns_posts_is_covered(self):
        known = set(self.COVERED) | set(self.NOT_RETURNING_TEXT)
        self.assertEqual(
            sorted(self.endpoints_returning_posts() - known), [],
            'these routes read posts and are not in COVERED: add each one '
            'with the request that drives it, so the test proves a post '
            'locked for the viewer shows no text, no GIF and nothing '
            'derived from them')

    def test_a_new_route_that_returns_posts_is_found_and_fails_the_guard(self):
        def post_listing():
            return {'items': post_dicts([], None)}

        def unrelated():
            return {'ok': True}

        self.app.add_url_rule('/api/guard-listing', 'api.guard_listing',
                              post_listing)
        self.app.add_url_rule('/api/guard-other', 'api.guard_other',
                              unrelated)
        known = set(self.COVERED) | set(self.NOT_RETURNING_TEXT)
        found = self.endpoints_returning_posts() - known
        self.assertEqual(found, {'api.guard_listing'})

    def test_the_covered_routes_exist(self):
        endpoints = {rule.endpoint for rule in self.app.url_map.iter_rules()}
        known = set(self.COVERED) | set(self.NOT_RETURNING_TEXT)
        self.assertEqual(sorted(known - endpoints), [])

    def check_route(self, username, endpoint):
        """Drive `endpoint` as `username` and assert that the answer holds
        nothing of a post locked for them. False for a stub (a status of None
        and a 501), which has no posts to check yet."""
        _, _, status, placeholder, _ = self.COVERED[endpoint]
        response = self.drive(username, endpoint)
        if status is None and response.status_code == 501:
            return False
        text = response.get_data(as_text=True)
        if status is not None:
            self.assertEqual(response.status_code, status, text)
        self.assert_hides_the_secrets(text)
        if placeholder and username == 'carol':
            self.assertIn(LOCKED_TEXT, text)
        return True

    def viewers_of(self, path):
        """The viewers without the tier that can drive `path`: the paths of
        carol's own data answer only to her."""
        if '{carol}' in path or '{list}' in path:
            return ('carol',)
        return ('carol', 'admin', 'erin')

    def test_a_viewer_without_the_tier_gets_no_text_from_any_route(self):
        for endpoint, (_, path, _, _, _) in self.COVERED.items():
            for username in self.viewers_of(path):
                with self.subTest(endpoint=endpoint, viewer=username):
                    self.check_route(username, endpoint)

    def test_a_route_that_is_still_a_stub_is_said_to_be_skipped(self):
        stubs = sorted(
            endpoint for endpoint, (_, _, status, _, _) in self.COVERED.items()
            if status is None and self.drive('carol', endpoint).status_code
            == 501)
        if stubs:
            self.skipTest(
                'still a 501 stub, so nothing is asserted of what they '
                'return until their card fills them: ' + ', '.join(stubs))

    def test_nothing_a_locked_post_holds_is_on_any_page_for_a_stranger(self):
        self.link_event(self.silver_post)
        pages = [endpoint for endpoint, (_, path, _, _, _)
                 in self.COVERED.items() if not path.startswith('/api/')]
        self.assertIn('main.post_permalink', pages)
        for endpoint in pages:
            for username in self.viewers_of(self.COVERED[endpoint][1]):
                with self.subTest(endpoint=endpoint, viewer=username):
                    self.assertTrue(self.check_route(username, endpoint))

    def test_a_collection_refuses_a_post_its_owner_cannot_read(self):
        with self.app.app_context():
            carol = db.session.get(User, self.ids['carol'])
            collection = create_collection(carol, 'Mine')
            collection_id = collection.id
        response = self.app.test_client().post(
            '/api/collections/%d/posts' % collection_id,
            headers=self.token_headers('carol'),
            json={'post_id': self.silver_post})
        self.assertEqual(response.status_code, 404)
        self.assert_hides_the_secrets(response.get_data(as_text=True))

    def test_a_subscriber_still_reads_the_post_on_its_page(self):
        text = self.sign_in('bob').get(
            '/post/%d' % self.silver_post).get_data(as_text=True)
        self.assertIn('zebrafruit silver', text)
        self.assertIn('qa-silver-gif', text)
        self.assertNotIn(LOCKED_TEXT, text)
        higher = self.sign_in('bob').get(
            '/post/%d' % self.gold_post).get_data(as_text=True)
        self.assertIn(LOCKED_TEXT, higher)
        self.assert_hides_the_secrets(higher)

    def test_a_locked_posts_links_are_followed_by_nobody_else(self):
        url = 'https://example.org/path'
        post_id = self.add_post('read this ' + url,
                                required_tier_id=self.silver)
        for username in ('carol', 'admin', 'erin'):
            with self.subTest(viewer=username):
                response = self.sign_in(username).get('/out/%d/1' % post_id)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn('Location', response.headers)
        stranger = self.sign_in('carol').get('/post/%d' % post_id)
        self.assertNotIn('example.org', stranger.get_data(as_text=True))
        subscriber = self.sign_in('bob').get('/out/%d/1' % post_id)
        self.assertEqual(subscriber.status_code, 302)
        self.assertEqual(subscriber.headers['Location'], url)

    def test_a_subscriber_reads_the_posts_in_the_api(self):
        response = self.app.test_client().get(
            '/api/tags/zebratag/posts', headers=self.token_headers('dave'))
        bodies = [item['body'] for item in response.get_json()['items']]
        self.assertIn(SILVER_BODY, bodies)
        self.assertIn('marmoset zebrafruit gold #zebratag', bodies)
        self.assertNotIn(LOCKED_TEXT, bodies)

    def test_a_linked_event_is_not_shown_on_a_locked_post(self):
        self.link_event(self.silver_post)
        stranger = self.sign_in('carol').get(
            '/post/%d' % self.silver_post).get_data(as_text=True)
        self.assertNotIn(EVENT_TITLE, stranger)
        self.assertNotIn('event-card-post-%d' % self.silver_post, stranger)
        subscriber = self.sign_in('bob').get(
            '/post/%d' % self.silver_post).get_data(as_text=True)
        self.assertIn(EVENT_TITLE, subscriber)

    def test_the_author_reads_their_posts_everywhere(self):
        text = self.sign_in('alice').get('/user/alice').get_data(as_text=True)
        self.assertIn('zebrafruit silver', text)
        self.assertIn('zebrafruit gold', text)
        self.assertNotIn(LOCKED_TEXT, text)

    def test_a_post_id_beyond_the_database_range_is_a_404(self):
        client = self.sign_in('carol')
        self.assertEqual(
            client.get('/post/%d' % 2 ** 63).status_code, 404)
        client = self.app.test_client()
        headers = self.token_headers('carol')
        oversize = 2 ** 63
        for response in (
                client.get('/api/posts/%d/history' % oversize,
                           headers=headers),
                client.get('/api/posts/%d/translation?lang=en' % oversize,
                           headers=headers),
                client.put('/api/posts/%d' % oversize, headers=headers,
                           json={'body': 'x'})):
            self.assertEqual(response.status_code, 404)
        in_range = client.get('/api/posts/%d/history' % self.plain,
                              headers=headers)
        self.assertEqual(in_range.status_code, 200)
        response = self.app.test_client().post(
            '/api/users/%d/bookmarks' % self.ids['carol'],
            headers=self.token_headers('carol'), json={'post_id': 2 ** 63})
        self.assertEqual(response.status_code, 404)


class TemplateGuardTests(GatingCase):
    """A route is only one way a post reaches a page: a template that prints
    the text of a post itself shows it to everyone unless it is the gated
    partial. Each template that does is listed, with the reason it is safe."""

    def templates_printing_a_post_body(self):
        env = self.app.jinja_env
        return {name for name in env.list_templates()
                if BODY_PRINTS.search(env.loader.get_source(env, name)[0])}

    def test_every_template_that_prints_a_post_body_is_listed(self):
        found = self.templates_printing_a_post_body()
        self.assertEqual(
            sorted(found - set(TEMPLATES_PRINTING_A_BODY)), [],
            'these templates print the text of a post and are not in '
            'TEMPLATES_PRINTING_A_BODY: print it through post_view (the '
            'placeholder for a locked post), or list the template with the '
            'reason it is safe')

    def test_the_listed_templates_still_print_a_post_body(self):
        found = self.templates_printing_a_post_body()
        self.assertEqual(sorted(set(TEMPLATES_PRINTING_A_BODY) - found), [],
                         'these templates no longer print a post body: '
                         'take them off the list')

    def test_the_scan_knows_each_way_a_template_prints_a_body(self):
        for source in ('{{ post.body }}', '{{ shown.body }}',
                       '{{ item.post.body }}', '{{ row.post.body|e }}',
                       "{{ post['body'] }}", '{{ post["body"] }}',
                       '{{ shown|linkify(post) }}',
                       '{{ view | linkify(post) }}'):
            self.assertTrue(BODY_PRINTS.search(source), source)
        for source in ('{{ post.body_html }}', '{{ message.body }}',
                       '{{ companion_post.body }}', '{{ post.id }}',
                       '{{ linkify_tags(tags) }}'):
            self.assertFalse(BODY_PRINTS.search(source), source)

    def test_a_new_template_that_prints_a_post_body_fails_the_guard(self):
        env = self.app.jinja_env
        added = jinja2.DictLoader({
            'leak/_card.html': '<p>{{ post.body }}</p>',
            'leak/_title.html': '<p>{{ post.id }}</p>'})
        with mock.patch.object(env, 'loader',
                               jinja2.ChoiceLoader([added, env.loader])):
            found = (self.templates_printing_a_post_body()
                     - set(TEMPLATES_PRINTING_A_BODY))
        self.assertEqual(found, {'leak/_card.html'})


class TranslateActionTests(GatingCase):
    """The Translate control under a post is offered for a post in another
    language, so a post locked for the viewer carries none."""

    def pages(self):
        return ['/post/%d' % self.silver_post,
                '/post/%d/report' % self.silver_post, '/user/alice',
                '/explore', '/index', '/bookmarks', '/search?q=marmoset',
                '/tag/zebratag']

    def translate_control(self, post_id):
        return re.compile(r'data-post-translate="%d"' % post_id)

    def page(self, username, path):
        return self.sign_in(username).get(path).get_data(as_text=True)

    def test_a_reader_of_the_post_is_offered_to_translate_it(self):
        with mock.patch('app.gemini.gemini_enabled', return_value=True):
            for username in ('bob', 'dave'):
                for path in ('/post/%d' % self.silver_post, '/user/alice'):
                    with self.subTest(viewer=username, path=path):
                        html = self.page(username, path)
                        self.assertRegex(html, self.translate_control(
                            self.silver_post))

    def test_a_stranger_is_not_offered_to_translate_a_locked_post(self):
        for username in ('carol', 'admin', 'erin'):
            for path in self.pages():
                with self.subTest(viewer=username, path=path):
                    html = self.page(username, path)
                    self.assertNotRegex(html, self.translate_control(
                        self.silver_post))
                    self.assertNotIn('id="translation%d"' % self.silver_post,
                                     html)
                    self.assertNotRegex(html, LANGUAGE_MARKER)

    def test_the_placeholder_page_has_no_translate_call_at_all(self):
        html = self.page('carol', '/post/%d' % self.silver_post)
        self.assertIn(LOCKED_TEXT, html)
        self.assertNotIn('javascript:translate(', html)

    def post_views_queued(self, username, translator_key):
        client = self.sign_in(username)
        with mock.patch.dict(self.app.config,
                             {'MS_TRANSLATOR_KEY': translator_key}), \
                mock.patch('app.analytics.hooks.post_rendered') as rendered:
            client.get('/post/%d' % self.silver_post)
        return rendered.call_count

    def test_asking_whether_to_translate_counts_no_extra_view(self):
        for username in ('carol', 'bob'):
            with self.subTest(viewer=username):
                counted = self.post_views_queued(username, None)
                self.assertGreater(counted, 0)
                self.assertEqual(
                    self.post_views_queued(username, 'test-token'), counted)


class PromotedItemTests(GatingCase):
    """A sponsored post that is limited to a tier is never promoted to a
    viewer who may not read it: it is not served, so it is not charged to
    them either. The item itself is drawn through _post.html, which prints
    the post_view, and the card's own template holds no text."""

    def serve(self, post_id, username):
        """promote.serve_one for the post and the user, and whether the
        pacing was asked to take a price for it."""
        with self.app.app_context():
            post = db.session.get(Post, post_id)
            viewer = db.session.get(User, self.ids[username])
            with mock.patch.object(pacing, 'serve',
                                   return_value=pacing.CHARGED) as charged:
                outcome = promote.serve_one(1, post, viewer, utcnow())
            return outcome, charged.called

    def test_a_locked_post_is_not_served_to_a_stranger(self):
        for username in ('carol', 'erin', 'admin'):
            with self.subTest(viewer=username):
                outcome, charged = self.serve(self.silver_post, username)
                self.assertEqual(outcome, promote.LOCKED)
                self.assertFalse(charged)

    def test_a_post_above_the_viewers_tier_is_not_served(self):
        outcome, charged = self.serve(self.gold_post, 'bob')
        self.assertEqual(outcome, promote.LOCKED)
        self.assertFalse(charged)

    def test_a_subscriber_and_an_open_post_are_served(self):
        for post_id, username in ((self.silver_post, 'bob'),
                                  (self.gold_post, 'dave'),
                                  (self.plain, 'carol')):
            with self.subTest(post=post_id, viewer=username):
                outcome, charged = self.serve(post_id, username)
                self.assertEqual(outcome, pacing.CHARGED)
                self.assertTrue(charged)

    def test_the_promoted_item_template_prints_no_text_of_its_own(self):
        source = self.app.jinja_env.loader.get_source(
            self.app.jinja_env, '_promoted_item.html')[0]
        self.assertIn("{% include '_post.html' %}", source)
        self.assertFalse(BODY_PRINTS.search(source))


if __name__ == '__main__':
    unittest.main(verbosity=2)
