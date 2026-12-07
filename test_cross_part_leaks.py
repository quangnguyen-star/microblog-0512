#!/usr/bin/env python
"""The cross-part sweep: every route and API that returns posts, driven as a
viewer who may not read some of them.

Four kinds of post are planted for a stranger (carol): a subscriber-only post
she has no tier for, a post an admin hid, a post a moderator removed, and the
posts of two users she has a block with (she blocked one, the other blocked
her). Each carries words and a GIF that appear nowhere else, so a leak is a
substring of an answer. A listing must never hand them to her, and a
sponsored post must always say "Sponsored by @acme", even locked.

What each listing owes the viewer is in SURFACES. A block is kept out only of
the listings that ask for it (feed_filter(blocks=True): a list and its page,
the Lists tab, a collection and its page, For you); home, explore, a profile,
search, the tag page and the bookmarks never did, so no block is asserted of
them. An admin still sees a hidden post where Post.visible_to says so, so an
admin is held to the lock alone; a moderator who is not an admin is held to
all of it, and reads the posts themselves on the moderation page only.

The routes are derived from app.url_map the way test_creator_gating does it,
so a route that returns posts and is in neither SWEPT nor EXEMPT fails here.
A route that names posts without a marker the scan can read (the analytics top
posts, and the Lists tab, which hands the work to a helper) is in SWEPT by
hand. A surface whose card has not landed (a 501 stub) is
skipped and said so. The room recap post is an ordinary row of post, made
through app.rooms.recap.post_recap, and RecapPostTests drives it through the
listings.
"""
import inspect
import re
import unittest
from collections import namedtuple
from datetime import date, timedelta
from unittest import mock
import sqlalchemy as sa
from app import create_app, db
from app.analytics import dashboard
from app.creator import gating
from app.feed import timelines
from app.feed.serialize import post_dicts
from app.feed.timelines import explore_query, home_query, tag_posts_query
from app.lists import collections as collection_service
from app.lists import timeline as list_timeline
from app.lists.collections import add_post as add_to_collection
from app.lists.collections import create_collection
from app.lists.lists import create_list
from app.lists.members import add_member
from app.lists.timeline import followed_posts_query, list_posts_query
from app.models import (
    AudioRoom, AudioRoomMember, AudioRoomRecap, Bookmark, Campaign,
    ForYouEntry, ForYouRun, ListFollow, Offer, Post, PostEdit, PostTranslation,
    RollupPostDay, SponsorReview, Subscription, Tag, Tier, User, UserBlock,
    UserList)
from app.moderation import utcnow
from app.post_view import post_json
from app.posts_ext import PostExtError
from app.posts_ext.edits import post_history
from app.posts_ext.warnings import set_content_warning
from app.rooms import recap
from app.sponsor import promote
from config import Config

LOCKED_TEXT = 'Subscribe to see this post'
UNAVAILABLE_TEXT = 'Post unavailable'
SPONSOR_LABEL = 'Sponsored by @acme'
OPEN_MARK = 'openpost'
OFFER_WORDS = 'offersecret'
# What only one kind of post holds: its words and the slug of its GIF. The
# sponsored post that is locked is a locked post.
SECRETS = {
    'locked': ('lockedsecret', 'sponsoredlocked', 'qa-locked-gif',
               'warnedsecret', 'warnedwarning', 'warnededit',
               'warnedtranslation', 'qa-warned-gif'),
    'hidden': ('hiddensecret', 'qa-hidden-gif'),
    'removed': ('removedsecret', 'qa-removed-gif'),
    'blocked': ('blockedsecret', 'qa-blocked-gif'),
    'blocker': ('blockersecret', 'qa-blocker-gif'),
    'offer': (OFFER_WORDS, 'qa-offer-gif'),
}
# kind: (author, words, GIF slug or None). Every body holds LEAK_WORD and a
# tag, so the search and the tag page reach each of them.
LEAK_WORD = 'leakword'
TAG = 'sweeptag'
POSTS = (
    ('open', 'alice', OPEN_MARK, None),
    ('locked', 'alice', 'lockedsecret', 'locked'),
    ('hidden', 'alice', 'hiddensecret', 'hidden'),
    ('removed', 'alice', 'removedsecret', 'removed'),
    ('blocked', 'zed', 'blockedsecret', 'blocked'),
    ('blocker', 'yan', 'blockersecret', 'blocker'),
    ('sponsored', 'alice', 'sponsoredpost', None),
    ('sponsored_locked', 'alice', 'sponsoredlocked', 'locked'),
    ('warned', 'alice', 'warnedsecret #warnedtag', 'warned'),
)
SPONSORED = ('sponsored', 'sponsored_locked')
# The posts only a subscriber of alice reads, and everything a viewer who may
# not read a post is refused. The warned post also carries a content warning,
# an earlier version and a cached translation.
LOCKED_KINDS = ('locked', 'sponsored_locked', 'warned')
UNREADABLE = LOCKED_KINDS + ('hidden', 'removed')

Surface = namedtuple('Surface', 'endpoint path api hides placeholder viewers')
EVERY = ('locked', 'hidden', 'removed')
WITH_BLOCKS = EVERY + ('blocked', 'blocker')
OTHERS = ('admin', 'mod')
# endpoint, path, API (a token) or page (a session), the kinds the answer must
# never hold for carol, whether a locked post is in it as the placeholder
# (else it is left out), and who else is held to it: an admin is held to the
# lock alone.
SURFACES = (
    Surface('main.index', '/index', False, EVERY, True, OTHERS),
    Surface('main.explore', '/explore', False, EVERY, True, OTHERS),
    Surface('main.user', '/user/alice', False, EVERY, True, OTHERS),
    Surface('main.search', '/search?q=' + LEAK_WORD, False, EVERY, False,
            OTHERS),
    Surface('main.bookmarks', '/bookmarks', False, EVERY, True, ()),
    Surface('main.tag_page', '/tag/' + TAG, False, EVERY, False, OTHERS),
    Surface('main.for_you', '/for-you', False, WITH_BLOCKS, False, ()),
    Surface('main.lists', '/lists', False, WITH_BLOCKS, True, ()),
    Surface('main.show_list', '/l/{list_slug}', False, WITH_BLOCKS, True, ()),
    Surface('main.show_collection', '/c/{collection_slug}', False,
            WITH_BLOCKS, True, ()),
    Surface('api.get_bookmarks',
            '/api/users/{carol}/bookmarks?per_page=100', True, EVERY, True,
            ()),
    Surface('api.tag_posts', '/api/tags/%s/posts?per_page=100' % TAG, True,
            EVERY, False, ()),
    Surface('api.for_you_feed', '/api/feed/for-you', True, WITH_BLOCKS,
            False, ()),
    Surface('api.get_list_timeline',
            '/api/lists/{list}/timeline?per_page=100', True, WITH_BLOCKS,
            True, ()),
    Surface('api.get_collection_posts',
            '/api/collections/{collection}/posts?per_page=100', True,
            WITH_BLOCKS, True, ()),
)
# The routes about one post, driven for each kind of post in a test of their
# own.
PER_POST = ('main.post_permalink', 'main.report_post', 'main.edit_post_page',
            'main.post_history_page', 'main.reveal_post',
            'main.translate_post_text', 'api.get_post_history',
            'api.get_translation', 'api.update_post', 'api.create_bookmark')
# The pages of the marketplace that show what a creator offered a brand: the
# text of an offer is read by its creator, its brand and an admin.
OFFER_PAGES = ('main.admin_sponsor_review', 'main.creator_offers',
               'main.creator_offer', 'main.campaign_page')
# The creator's analytics: the top posts of the creator's own range. Their
# source holds no marker POST_MARKERS looks for, so they are named by hand.
ANALYTICS = ('api.my_analytics', 'main.creator_analytics')
SWEPT = ({surface.endpoint for surface in SURFACES} | set(PER_POST)
         | set(ANALYTICS) | set(OFFER_PAGES))
# Routes that mention a post and give a viewer no text of one.
EXEMPT = {
    'main.moderation_post': 'the moderation page shows the post itself, to '
                            'moderators only (ModerationTests)',
    'main.appeal_post': 'answers with a redirect',
    'api.add_collection_post': 'owner only, and for a post the owner reads: '
                               'a post she cannot read is a 404',
    'api.approve_agent_draft': 'answers with the agent draft the owner '
                               'approves, never a post of someone else',
    'main.out': 'answers with a redirect, never with text, and a locked '
                'post has no link to follow (test_creator_gating)',
    'main.moderation_list_report': 'moderators only; the preview reads the '
                                   'posts through post_dicts as the '
                                   'moderator, so a locked post is the '
                                   'placeholder',
    'api.get_post_tips': 'answers with tips, a locked post is a 404 '
                         '(test_creator_gating)',
    'api.tip_post': 'answers with a tip, a locked post is a 404 '
                    '(test_creator_gating)',
    'api.post_audio_room_recap': 'answers the host with the id and body of '
                                 'the post the host has just made, never '
                                 'with the post of someone else; the post '
                                 'is swept in RecapPostTests',
    'main.export_collection_csv': 'answers the owner with the /post/<id> '
                                  'link of each post they can read, never '
                                  'its text (CollectionTests)',
    'main.brand_offer_action': 'answers with a redirect to the campaign '
                               'page; the post an approval makes is '
                               'swept as a sponsored post',
    'main.tip_post': 'answers with a redirect, never with text; '
                     'tips.tip_post refuses a post the tipper may not '
                     'read, and its card has no tip form (TipTests)',
    'main.room_page': 'shows the recap and a link to the recap post, never '
                      'the post itself (RecapPostTests)',
    'api.approve_offer': 'answers the brand with its own offer, the text it '
                         'submitted; the post it creates is made by this '
                         'call, so it is never hidden, locked or removed '
                         'yet, and it is swept as a sponsored post',
}
POST_MARKERS = re.compile(
    r'\b(Post\b|post_view|post_json|post_dicts?|post_page|Bookmark|'
    r'posts=|_post\.html|bookmarked_posts|listed_for|visible_to)')


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False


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

    def index(self, index, id, document):
        self.documents[int(id)] = dict(document)

    def delete(self, index, id):
        self.documents.pop(int(id), None)

    def search(self, index, query, from_, size):
        hits = [post_id for post_id, document
                in sorted(self.documents.items())
                if matches(query, document)]
        return {'hits': {'total': {'value': len(hits)},
                         'hits': [{'_id': str(post_id)}
                                  for post_id in hits[from_:from_ + size]]}}


def sponsor_labels(data):
    """{post id: sponsored_by} of every post in a JSON answer, however deep."""
    found = {}
    if isinstance(data, dict):
        if 'id' in data and 'sponsored_by' in data:
            found[data['id']] = data['sponsored_by']
        for value in data.values():
            found.update(sponsor_labels(value))
    elif isinstance(data, list):
        for value in data:
            found.update(sponsor_labels(value))
    return found


class LeakCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.app.elasticsearch = FakeIndex()
        with self.app.app_context():
            db.create_all()
        self.ids = {}
        for name in ('bob', 'carol', 'dave', 'erin', 'zed', 'yan', 'acme'):
            self.ids[name] = self.add_user(name)
        self.ids['alice'] = self.add_user('alice', is_creator=True)
        self.ids['admin'] = self.add_user('admin', is_admin=True)
        self.ids['mod'] = self.add_user('mod', is_moderator=True)
        with self.app.app_context():
            silver = Tier(creator_id=self.ids['alice'], name='Silver',
                          price_cents=500, position=0)
            db.session.add(silver)
            db.session.commit()
            self.silver = silver.id
        self.subscribe('bob')
        self.subscribe('dave')
        offers = self.add_offers(2)
        self.post_ids = {}
        for kind, author, words, gif in POSTS:
            fields = {}
            if gif is not None:
                fields['gif_url'] = ('https://media.giphy.com/media/qa-%s-gif'
                                     '/giphy.gif' % gif)
            if kind in LOCKED_KINDS:
                fields['required_tier_id'] = self.silver
            if kind == 'warned':
                fields['content_warning'] = 'warnedwarning'
                fields['edited_at'] = utcnow()
            if kind in SPONSORED:
                fields['sponsor_offer_id'] = offers[SPONSORED.index(kind)]
            self.post_ids[kind] = self.add_post(
                author, '%s %s #%s' % (LEAK_WORD, words, TAG), **fields)
        self.add_history('warned')
        self.build_relations()
        self.flip_visibility_and_blocks()
        self.seed_for_you('carol')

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

    def subscribe(self, subscriber):
        with self.app.app_context():
            now = utcnow()
            db.session.add(Subscription(
                subscriber_id=self.ids[subscriber],
                creator_id=self.ids['alice'], tier_id=self.silver,
                price_cents=500, status='active', cancel_at_period_end=False,
                current_period_start=now - timedelta(days=10),
                current_period_end=now + timedelta(days=20)))
            db.session.commit()

    def add_offers(self, count):
        """The ids of `count` offers of the brand acme to alice."""
        with self.app.app_context():
            campaign = Campaign(
                brand_id=self.ids['acme'], name='Spring', brief='Say hello',
                status='running', topics_json='["sweeptopic"]',
                budget_cents=10000, daily_cap_cents=1000,
                starts_on=date(2026, 12, 7), ends_on=date(2027, 1, 7))
            db.session.add(campaign)
            db.session.flush()
            self.campaign_id = campaign.id
            offers = [Offer(
                campaign_id=campaign.id, brand_id=self.ids['acme'],
                creator_id=self.ids['alice'], rate_cents=500,
                status='posted', expires_at=utcnow() + timedelta(hours=72))
                for _ in range(count)]
            db.session.add_all(offers)
            db.session.commit()
            return [offer.id for offer in offers]

    def add_history(self, kind):
        """An earlier version of the post and a cached translation of it:
        what a viewer who may not read the post is never given."""
        with self.app.app_context():
            post_id = self.post_ids[kind]
            db.session.add(PostEdit(post_id=post_id, version=1,
                                    body='%s warnededit' % LEAK_WORD))
            db.session.add(PostTranslation(post_id=post_id, lang='vi',
                                           text='warnedtranslation'))
            db.session.commit()

    def add_post(self, author, body, **fields):
        fields.setdefault('language', 'en')
        with self.app.app_context():
            post = Post(body=body, user_id=self.ids[author], **fields)
            db.session.add(post)
            db.session.commit()
            return post.id

    def build_relations(self):
        """Everything that has to hold a post while the post is still
        readable to whoever builds it: bookmarks, a list, a followed list and
        a collection. The hiding and the blocks come after."""
        with self.app.app_context():
            users = {name: db.session.get(User, user_id)
                     for name, user_id in self.ids.items()}
            for name in ('carol', 'admin', 'mod'):
                users[name].follow(users['alice'])
            for name in ('carol', 'dave'):
                for post_id in self.post_ids.values():
                    db.session.add(Bookmark(user_id=self.ids[name],
                                            post_id=post_id))
            db.session.commit()
            reading = create_list(users['carol'], 'Reading')
            faves = create_list(users['dave'], 'Faves', is_public=True)
            for member in ('alice', 'zed', 'yan'):
                add_member(reading, users['carol'], users[member])
                add_member(faves, users['dave'], users[member])
            db.session.add(ListFollow(user_id=self.ids['carol'],
                                      list_id=faves.id))
            saved = create_collection(users['dave'], 'Saved', is_public=True)
            for post_id in self.post_ids.values():
                add_to_collection(saved, users['dave'], post_id)
            self.list_id = reading.id
            self.list_slug = reading.slug
            self.collection_id = saved.id
            self.collection_slug = saved.slug
            db.session.commit()

    def flip_visibility_and_blocks(self):
        with self.app.app_context():
            for kind in ('hidden', 'removed'):
                db.session.get(Post, self.post_ids[kind]).hidden = True
            db.session.get(Post, self.post_ids['removed']) \
                .moderation_status = 'removed'
            db.session.add(UserBlock(blocker_id=self.ids['carol'],
                                     blocked_id=self.ids['zed']))
            db.session.add(UserBlock(blocker_id=self.ids['yan'],
                                     blocked_id=self.ids['carol']))
            db.session.commit()

    def seed_for_you(self, username):
        """A For you list that holds every post, best first, as it was built
        before any of them was hidden, locked or blocked."""
        with self.app.app_context():
            user_id = self.ids[username]
            db.session.add(ForYouRun(user_id=user_id, computed_at=utcnow()))
            tag_id = db.session.scalar(
                sa.select(Tag.id).where(Tag.name == TAG))
            order = ['open', 'sponsored'] + [
                kind for kind, *_ in POSTS
                if kind not in ('open', 'sponsored')]
            for rank, kind in enumerate(order):
                db.session.add(ForYouEntry(
                    user_id=user_id, rank=rank, post_id=self.post_ids[kind],
                    score=10.0 - rank, factor='tag', factor_ref=tag_id))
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

    def api(self, method, viewer, path, **kwargs):
        return getattr(self.app.test_client(), method)(
            path, headers=self.token_headers(viewer), **kwargs)

    def surface(self, endpoint):
        return next(item for item in SURFACES if item.endpoint == endpoint)

    def fetch(self, viewer, surface):
        path = surface.path.format(
            carol=self.ids['carol'], list=self.list_id,
            collection=self.collection_id, list_slug=self.list_slug,
            collection_slug=self.collection_slug)
        if surface.api:
            return self.app.test_client().get(
                path, headers=self.token_headers(viewer))
        return self.sign_in(viewer).get(path)

    def leaked(self, text):
        """The kinds of post whose words or GIF are in `text`."""
        return {kind for kind, secrets in SECRETS.items()
                if any(secret in text for secret in secrets)}

    def owed(self, viewer, surface):
        """The kinds `surface` must never show `viewer`."""
        return {'locked'} if viewer == 'admin' else set(surface.hides)

    def leaks(self, viewer, surface):
        """What `surface` shows `viewer` of the posts it owes them to keep."""
        text = self.fetch(viewer, surface).get_data(as_text=True)
        return self.leaked(text) & self.owed(viewer, surface)


class ListingTests(LeakCase):
    def viewers(self, surface):
        return ('carol',) + surface.viewers

    def test_no_listing_shows_a_viewer_a_post_they_may_not_read(self):
        for surface in SURFACES:
            for viewer in self.viewers(surface):
                with self.subTest(endpoint=surface.endpoint, viewer=viewer):
                    self.assertEqual(self.leaks(viewer, surface), set())

    def test_every_listing_still_lists_the_post_anybody_may_read(self):
        for surface in SURFACES:
            for viewer in self.viewers(surface):
                with self.subTest(endpoint=surface.endpoint, viewer=viewer):
                    response = self.fetch(viewer, surface)
                    self.assertEqual(response.status_code, 200)
                    text = response.get_data(as_text=True)
                    self.assertIn(OPEN_MARK, text)
                    if surface.placeholder:
                        self.assertIn(LOCKED_TEXT, text)

    def test_a_listing_names_the_brand_of_every_sponsored_post(self):
        sponsored = self.post_ids['sponsored']
        locked = self.post_ids['sponsored_locked']
        for surface in SURFACES:
            for viewer in self.viewers(surface):
                with self.subTest(endpoint=surface.endpoint, viewer=viewer):
                    response = self.fetch(viewer, surface)
                    if surface.api:
                        labels = sponsor_labels(response.get_json())
                        self.assertEqual(labels[sponsored], 'acme')
                        if surface.placeholder:
                            self.assertEqual(labels[locked], 'acme')
                        named = {post_id for post_id, brand
                                 in labels.items() if brand is not None}
                        self.assertLessEqual(named, {sponsored, locked})
                        continue
                    text = response.get_data(as_text=True)
                    self.assertIn(SPONSOR_LABEL, text)
                    self.assertIn('sponsored-label-%d' % sponsored, text)
                    if surface.placeholder:
                        self.assertIn('sponsored-label-%d' % locked, text)

    def test_a_subscriber_still_reads_the_locked_posts_in_a_listing(self):
        text = self.sign_in('bob').get('/explore').get_data(as_text=True)
        self.assertIn('lockedsecret', text)
        self.assertIn('qa-locked-gif', text)
        self.assertNotIn(LOCKED_TEXT, text)

    def test_the_queries_behind_the_listings_leave_out_what_is_unreadable(
            self):
        def ids_of(query):
            return set(db.session.scalars(query.with_only_columns(Post.id)))

        def of(*kinds):
            return {self.post_ids[kind] for kind in kinds}

        with self.app.app_context():
            carol = db.session.get(User, self.ids['carol'])
            reading = db.session.get(UserList, self.list_id)
            queries = {
                'home': (ids_of(home_query(carol)), EVERY[1:]),
                'explore': (ids_of(explore_query(carol)), EVERY[1:]),
                'tag': (ids_of(tag_posts_query(carol, TAG)), EVERY),
                'list': (ids_of(list_posts_query(reading, carol)),
                         WITH_BLOCKS[1:]),
                'followed lists': (ids_of(followed_posts_query(carol)),
                                   WITH_BLOCKS[1:])}
        for name, (found, owed) in queries.items():
            with self.subTest(query=name):
                self.assertIn(self.post_ids['open'], found)
                self.assertEqual(found & of(*owed), set())

    def test_the_json_of_a_post_is_the_placeholder_when_it_is_locked(self):
        with self.app.test_request_context():
            carol = db.session.get(User, self.ids['carol'])
            posts = [db.session.get(Post, post_id)
                     for post_id in self.post_ids.values()]
            listed = {item['id']: item for item in post_dicts(posts, carol)}
            single = {post.id: post_json(post, carol) for post in posts}
            saved = {bookmark.post_id: bookmark.to_dict()['post']
                     for bookmark in db.session.scalars(
                         sa.select(Bookmark).where(
                             Bookmark.user_id == carol.id))}
        for kind in LOCKED_KINDS:
            for shape in (listed, single, saved):
                data = shape[self.post_ids[kind]]
                with self.subTest(kind=kind):
                    self.assertEqual(data['body'], LOCKED_TEXT)
                    self.assertIsNone(data['gif_url'])
                    self.assertIsNone(data['language'])
                    self.assertEqual(self.leaked(str(data)), set())
        warned = self.post_ids['warned']
        for shape in (listed, saved):
            self.assertIsNone(shape[warned]['content_warning'])
        self.assertEqual(listed[warned]['tags'], [])
        self.assertIsNone(listed[warned]['edited_at'])
        for kind in SPONSORED:
            for shape in (listed, single, saved):
                self.assertEqual(shape[self.post_ids[kind]]['sponsored_by'],
                                 'acme')
        for shape in (listed, single, saved):
            self.assertIsNone(shape[self.post_ids['open']]['sponsored_by'])


class CollectionTests(LeakCase):
    """A post in a collection that the viewer cannot read keeps its place as
    "Post unavailable", and says nothing else of itself."""

    def items_of(self, viewer):
        response = self.app.test_client().get(
            '/api/collections/%d/posts?per_page=100' % self.collection_id,
            headers=self.token_headers(viewer))
        self.assertEqual(response.status_code, 200)
        return response.get_json()['items'], response.get_data(as_text=True)

    def test_a_post_the_viewer_cannot_read_is_unavailable_and_anonymous(self):
        items, text = self.items_of('carol')
        unavailable = [item for item in items if not item['available']]
        self.assertEqual(len(unavailable), 4)
        for item in unavailable:
            self.assertEqual(item['message'], UNAVAILABLE_TEXT)
            self.assertIsNone(item['post'])
            self.assertIsNone(item['url'])
            self.assertIsNone(item['post_id'])
        self.assertEqual(self.leaked(text) & set(WITH_BLOCKS), set())
        self.assertIn(LOCKED_TEXT, text)

    def test_the_owner_is_told_which_post_is_gone_and_never_its_text(self):
        items, text = self.items_of('dave')
        gone = {item['post_id'] for item in items if not item['available']}
        self.assertEqual(gone, {self.post_ids['hidden'],
                                self.post_ids['removed']})
        for item in items:
            if not item['available']:
                self.assertEqual(item['message'], UNAVAILABLE_TEXT)
                self.assertIsNone(item['post'])
        self.assertEqual(self.leaked(text) & {'hidden', 'removed'}, set())
        self.assertIn('lockedsecret', text)

    def page_of(self, viewer):
        response = self.sign_in(viewer).get('/c/' + self.collection_slug)
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_the_page_keeps_the_place_of_a_post_the_viewer_cannot_read(self):
        text = self.page_of('carol')
        self.assertEqual(
            text.count('data-testid="collection-unavailable-'), 4)
        self.assertIn(UNAVAILABLE_TEXT, text)
        self.assertIn(LOCKED_TEXT, text)
        self.assertEqual(self.leaked(text) & set(WITH_BLOCKS), set())

    def test_the_page_of_the_owner_says_no_more_of_a_hidden_or_removed_post(
            self):
        text = self.page_of('dave')
        self.assertEqual(
            text.count('data-testid="collection-unavailable-'), 2)
        self.assertEqual(self.leaked(text) & {'hidden', 'removed'}, set())
        self.assertIn('lockedsecret', text)

    def test_the_export_links_only_the_posts_the_owner_can_read(self):
        response = self.sign_in('dave').get(
            '/collections/%d/export' % self.collection_id)
        self.assertEqual(response.status_code, 200)
        text = response.get_data(as_text=True)
        self.assertEqual(self.leaked(text), set())
        self.assertEqual(
            set(text.split()),
            {'/post/%d' % post_id for kind, post_id in self.post_ids.items()
             if kind not in ('hidden', 'removed')})

    def test_the_service_gives_the_lazy_message_inside_a_request_only(self):
        with self.app.test_request_context():
            carol = db.session.get(User, self.ids['carol'])
            saved = collection_service.get_collection(
                self.collection_id, carol)
            items = db.session.scalars(
                collection_service.items_query(saved)).all()
            rows = collection_service.item_dicts(saved, items, carol)
            messages = [str(row['message']) for row in rows
                        if row['message'] is not None]
        self.assertEqual(messages, [UNAVAILABLE_TEXT] * 4)


class PerPostTests(LeakCase):
    """The routes about one post, for each post that is not the viewer's to
    read."""

    PAGES = (('main.post_permalink', '/post/%d'),
             ('main.report_post', '/post/%d/report'))

    def test_a_hidden_or_removed_post_is_a_404_on_its_pages(self):
        for endpoint, pattern in self.PAGES:
            for viewer in ('carol', 'mod'):
                for kind in ('hidden', 'removed'):
                    with self.subTest(endpoint=endpoint, viewer=viewer,
                                      kind=kind):
                        response = self.sign_in(viewer).get(
                            pattern % self.post_ids[kind])
                        self.assertEqual(response.status_code, 404)
                        self.assertEqual(
                            self.leaked(response.get_data(as_text=True)),
                            set())

    def test_a_locked_post_is_the_placeholder_on_its_pages(self):
        for endpoint, pattern in self.PAGES:
            for viewer in ('carol', 'erin', 'admin', 'mod'):
                with self.subTest(endpoint=endpoint, viewer=viewer):
                    response = self.sign_in(viewer).get(
                        pattern % self.post_ids['locked'])
                    text = response.get_data(as_text=True)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(LOCKED_TEXT, text)
                    self.assertEqual(self.leaked(text), set())

    def test_the_label_of_a_sponsored_post_shows_on_its_page_to_anyone(self):
        for kind in SPONSORED:
            for viewer in ('alice', 'bob', 'carol', 'admin'):
                with self.subTest(kind=kind, viewer=viewer):
                    text = self.sign_in(viewer).get(
                        '/post/%d' % self.post_ids[kind]).get_data(
                        as_text=True)
                    self.assertIn(SPONSOR_LABEL, text)
                    self.assertIn(
                        'sponsored-label-%d' % self.post_ids[kind], text)

    def test_a_subscriber_reads_the_locked_sponsored_post_and_its_label(self):
        text = self.sign_in('bob').get(
            '/post/%d' % self.post_ids['sponsored_locked']).get_data(
            as_text=True)
        self.assertIn('sponsoredlocked', text)
        self.assertNotIn(LOCKED_TEXT, text)
        self.assertIn(SPONSOR_LABEL, text)

    def test_the_history_service_has_none_for_a_post_the_viewer_cannot_read(
            self):
        with self.app.app_context():
            erin = db.session.get(User, self.ids['erin'])
            for kind in ('locked', 'hidden', 'removed'):
                post = db.session.get(Post, self.post_ids[kind])
                with self.subTest(kind=kind):
                    with self.assertRaises(PostExtError) as raised:
                        post_history(post, erin)
                    self.assertEqual(raised.exception.status, 404)

    def test_saving_a_post_answers_with_no_text_the_viewer_may_not_read(self):
        for kind in ('locked', 'hidden', 'removed'):
            with self.subTest(kind=kind):
                response = self.app.test_client().post(
                    '/api/users/%d/bookmarks' % self.ids['erin'],
                    headers=self.token_headers('erin'),
                    json={'post_id': self.post_ids[kind]})
                self.assertEqual(
                    self.leaked(response.get_data(as_text=True)), set())


class ModerationTests(LeakCase):
    """An admin and a moderator read a post itself on the moderation page,
    and meet the lock everywhere else."""

    def test_the_moderation_page_shows_the_post_to_those_who_moderate(self):
        for viewer in ('admin', 'mod'):
            for kind, word in (('locked', 'lockedsecret'),
                               ('hidden', 'hiddensecret'),
                               ('removed', 'removedsecret')):
                with self.subTest(viewer=viewer, kind=kind):
                    response = self.sign_in(viewer).get(
                        '/moderation/post/%d' % self.post_ids[kind])
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(word, response.get_data(as_text=True))

    def test_nobody_else_reads_a_post_on_the_moderation_page(self):
        for viewer in ('carol', 'bob', 'erin'):
            for kind in ('locked', 'hidden', 'removed'):
                with self.subTest(viewer=viewer, kind=kind):
                    response = self.sign_in(viewer).get(
                        '/moderation/post/%d' % self.post_ids[kind])
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(
                        self.leaked(response.get_data(as_text=True)), set())

    def test_an_admin_meets_the_lock_in_the_listings(self):
        for endpoint in ('main.index', 'main.explore', 'main.user'):
            with self.subTest(endpoint=endpoint):
                text = self.fetch(
                    'admin', self.surface(endpoint)).get_data(as_text=True)
                self.assertIn(LOCKED_TEXT, text)
                self.assertEqual(self.leaked(text) & {'locked'}, set())


class AnalyticsTests(LeakCase):
    """The top posts of the analytics of a creator are posts of the creator,
    and a post an admin hid or moderation removed is not among them. The
    creator reads the text of their own subscriber-only post, so the lock is
    not asked of this surface."""

    READABLE = ('open', 'locked', 'warned', 'sponsored', 'sponsored_locked')

    def setUp(self):
        super().setUp()
        with self.app.app_context():
            day = utcnow().date() - timedelta(days=1)
            for kind, author, *_ in POSTS:
                if author == 'alice':
                    db.session.add(RollupPostDay(
                        post_id=self.post_ids[kind], day=day,
                        creator_id=self.ids['alice'], views=5, likes=1))
            db.session.commit()

    def api_top_posts(self):
        response = self.app.test_client().get(
            '/api/me/analytics', headers=self.token_headers('alice'))
        self.assertEqual(response.status_code, 200)
        return response.get_json()['top_posts']

    def page(self):
        response = self.sign_in('alice').get('/creator/analytics')
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_the_api_names_the_readable_posts_and_no_hidden_or_removed_one(
            self):
        items = self.api_top_posts()
        self.assertEqual({item['post_id'] for item in items},
                         {self.post_ids[kind] for kind in self.READABLE})
        text = ' '.join(item['body'] for item in items)
        self.assertEqual(self.leaked(text) & {'hidden', 'removed'}, set())
        self.assertIn('lockedsecret', text)

    def test_the_page_names_the_readable_posts_and_no_hidden_or_removed_one(
            self):
        text = self.page()
        for kind in self.READABLE:
            with self.subTest(kind=kind):
                self.assertIn('data-testid="top-post-%d"'
                              % self.post_ids[kind], text)
        for kind in ('hidden', 'removed'):
            with self.subTest(kind=kind):
                self.assertNotIn('data-testid="top-post-%d"'
                                 % self.post_ids[kind], text)
        self.assertEqual(self.leaked(text) & {'hidden', 'removed'}, set())

    def test_a_post_moderation_removed_is_left_out_even_when_not_hidden(self):
        with self.app.app_context():
            post = db.session.get(Post, self.post_ids['removed'])
            post.hidden = False
            db.session.commit()
        removed = self.post_ids['removed']
        self.assertNotIn(removed, {item['post_id']
                                   for item in self.api_top_posts()})
        with mock.patch.object(dashboard, 'MODERATED_STATUSES', ()):
            self.assertIn(removed, {item['post_id']
                                    for item in self.api_top_posts()})

    def test_a_user_who_is_not_a_creator_is_given_none_of_it(self):
        for viewer in ('carol', 'bob'):
            with self.subTest(viewer=viewer):
                response = self.app.test_client().get(
                    '/api/me/analytics', headers=self.token_headers(viewer))
                self.assertEqual(response.status_code, 403)
                self.assertEqual(
                    self.leaked(response.get_data(as_text=True)), set())
                page = self.sign_in(viewer).get('/creator/analytics')
                self.assertEqual(page.status_code, 403)
                self.assertEqual(
                    self.leaked(page.get_data(as_text=True)), set())


class RecapPostTests(LeakCase):
    """The post a host makes about an ended room is an ordinary post: it is in
    the listings while it is readable and in none of them once it is hidden or
    removed."""

    PAGES = ('/explore', '/index', '/user/alice', '/search?q=talk')

    def make_recap_post(self):
        """The id of the post alice makes about her ended room, through the
        recap service."""
        with self.app.app_context():
            now = utcnow()
            room = AudioRoom(
                host_id=self.ids['alice'], title='Rooftop talk',
                audience='public', status='ended', end_reason='host',
                starts_at=now - timedelta(hours=2),
                started_at=now - timedelta(hours=2),
                ended_at=now - timedelta(hours=1),
                last_staff_seen_at=now - timedelta(hours=1))
            db.session.add(room)
            db.session.flush()
            self.room_id = room.id
            db.session.add(AudioRoomMember(
                room_id=room.id, user_id=self.ids['alice'], role='host',
                joined_at=room.started_at, left_at=room.ended_at))
            db.session.add(AudioRoomRecap(room_id=room.id,
                                          status='unavailable'))
            db.session.commit()
            post = recap.post_recap(
                db.session.get(User, self.ids['alice']), room.id,
                'http://localhost', 'recapsecret talk')
            return post.id

    def stranger_reads(self, path):
        return 'recapsecret' in self.sign_in('carol').get(path).get_data(
            as_text=True)

    def test_a_readable_recap_post_is_in_the_listings(self):
        self.make_recap_post()
        for path in self.PAGES:
            with self.subTest(path=path):
                self.assertTrue(self.stranger_reads(path))

    def test_the_ended_page_links_the_recap_post_and_shows_none_of_its_text(
            self):
        post_id = self.make_recap_post()
        for hidden in (False, True):
            with self.app.app_context():
                db.session.get(Post, post_id).hidden = hidden
                db.session.commit()
            for viewer in ('carol', 'mod'):
                with self.subTest(hidden=hidden, viewer=viewer):
                    response = self.sign_in(viewer).get(
                        '/live/%d' % self.room_id)
                    text = response.get_data(as_text=True)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn('data-testid="recap-post-link"', text)
                    self.assertNotIn('recapsecret', text)

    def test_a_hidden_or_removed_recap_post_is_in_none_of_them(self):
        post_id = self.make_recap_post()
        for status in ('visible', 'removed'):
            with self.app.app_context():
                post = db.session.get(Post, post_id)
                post.hidden = True
                post.moderation_status = status
                db.session.commit()
            for path in self.PAGES:
                with self.subTest(status=status, path=path):
                    self.assertFalse(self.stranger_reads(path))


class PostExtTests(LeakCase):
    """The routes that act on one post: translate, reveal, history, edit and
    PUT. A post the viewer cannot read gives them none of its text, GIF,
    language, tags, warning, earlier versions or translation, and a warning an
    admin put on a post stays when its author edits it."""

    VIEWERS = ('carol', 'erin', 'mod', 'admin')

    def held_to(self, viewer):
        """The posts `viewer` is refused. An admin reads a hidden post where
        Post.visible_to says so, so is held to the lock alone."""
        return LOCKED_KINDS if viewer == 'admin' else UNREADABLE

    def assert_refused(self, response, statuses=(403, 404)):
        self.assertIn(response.status_code, statuses)
        self.assertEqual(self.leaked(response.get_data(as_text=True)), set())

    def test_translate_gives_no_translation_of_a_post_the_viewer_cannot_read(
            self):
        for viewer in self.VIEWERS:
            client = self.sign_in(viewer)
            for kind in self.held_to(viewer):
                post_id = self.post_ids[kind]
                with self.subTest(viewer=viewer, kind=kind):
                    self.assert_refused(client.post(
                        '/post/%d/translate' % post_id,
                        json={'lang': 'vi', 'csrf_token': ''}))
                    self.assert_refused(self.api(
                        'get', viewer,
                        '/api/posts/%d/translation?lang=vi' % post_id))

    def test_reveal_is_a_404_for_a_post_the_viewer_cannot_read(self):
        for viewer in self.VIEWERS:
            client = self.sign_in(viewer)
            for kind in self.held_to(viewer):
                with self.subTest(viewer=viewer, kind=kind):
                    response = client.get(
                        '/posts/%d/reveal' % self.post_ids[kind])
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(
                        self.leaked(response.get_data(as_text=True)), set())

    def test_history_is_a_404_for_a_post_the_viewer_cannot_read(self):
        for viewer in self.VIEWERS:
            client = self.sign_in(viewer)
            for kind in self.held_to(viewer):
                post_id = self.post_ids[kind]
                with self.subTest(viewer=viewer, kind=kind):
                    for response in (
                            client.get('/post/%d/history' % post_id),
                            self.api('get', viewer,
                                     '/api/posts/%d/history' % post_id)):
                        self.assertEqual(response.status_code, 404)
                        self.assertEqual(
                            self.leaked(response.get_data(as_text=True)),
                            set())

    def test_a_subscriber_reads_the_text_history_and_translation_of_it(self):
        post_id = self.post_ids['warned']
        revealed = self.sign_in('bob').get('/posts/%d/reveal' % post_id)
        self.assertEqual(revealed.status_code, 200)
        self.assertIn('warnedsecret', revealed.get_json()['body'])
        history = self.api('get', 'bob', '/api/posts/%d/history' % post_id)
        self.assertEqual(history.status_code, 200)
        versions = ' '.join(item['body']
                            for item in history.get_json()['items'])
        self.assertIn('warnededit', versions)
        self.assertIn('warnedsecret', versions)
        translation = self.api(
            'get', 'bob', '/api/posts/%d/translation?lang=vi' % post_id)
        self.assertEqual(translation.status_code, 200)
        self.assertEqual(translation.get_json()['text'], 'warnedtranslation')

    def test_nobody_but_the_author_edits_a_post_and_none_is_given_its_text(
            self):
        for viewer in self.VIEWERS:
            client = self.sign_in(viewer)
            for kind in self.held_to(viewer):
                post_id = self.post_ids[kind]
                with self.subTest(viewer=viewer, kind=kind):
                    self.assert_refused(client.get('/post/%d/edit' % post_id))
                    self.assert_refused(client.post(
                        '/post/%d/edit' % post_id,
                        data={'body': 'hijacked', 'content_warning': '',
                              'shown_warning': ''}))
                    self.assert_refused(self.api(
                        'put', viewer, '/api/posts/%d' % post_id,
                        json={'body': 'hijacked'}))
        with self.app.app_context():
            for kind in UNREADABLE:
                with self.subTest(kind=kind):
                    self.assertNotIn(
                        'hijacked',
                        db.session.get(Post, self.post_ids[kind]).body)

    def test_a_warning_an_admin_put_on_a_post_stays_when_the_author_edits(
            self):
        post_id = self.post_ids['open']
        with self.app.app_context():
            set_content_warning(db.session.get(User, self.ids['admin']),
                                db.session.get(Post, post_id), 'adminwarning')
        response = self.api(
            'put', 'alice', '/api/posts/%d' % post_id,
            json={'body': OPEN_MARK + ' edited', 'content_warning': ''})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()['content_warning'],
                         'adminwarning')
        page = self.sign_in('alice').post(
            '/post/%d/edit' % post_id,
            data={'body': OPEN_MARK + ' again', 'content_warning': '',
                  'shown_warning': ''})
        self.assertEqual(page.status_code, 302)
        with self.app.app_context():
            self.assertEqual(db.session.get(Post, post_id).content_warning,
                             'adminwarning')


class TipTests(LeakCase):
    """The tip form is on the page of a post the viewer can read: a locked
    post offers a viewer who cannot read it a link to subscribe, and nothing
    to tip."""

    def test_a_locked_post_has_no_tip_form_for_the_viewer_who_cannot_read_it(
            self):
        client = self.sign_in('carol')
        for kind in LOCKED_KINDS:
            post_id = self.post_ids[kind]
            with self.subTest(kind=kind):
                text = client.get('/post/%d' % post_id).get_data(as_text=True)
                self.assertNotIn('tip-form-%d' % post_id, text)
                self.assertNotIn('tip-box-%d' % post_id, text)
                self.assertIn('subscribe-link-%d' % post_id, text)

    def test_a_post_anybody_may_read_has_its_tip_form(self):
        post_id = self.post_ids['open']
        text = self.sign_in('carol').get('/post/%d' % post_id).get_data(
            as_text=True)
        self.assertIn('tip-form-%d' % post_id, text)


class SponsorPageTests(LeakCase):
    """The pages of the marketplace show the text an offered post was
    submitted with. An admin reads it on the review page, and nobody else
    reads it anywhere else."""

    def setUp(self):
        super().setUp()
        self.ids['cora'] = self.add_user('cora', is_creator=True)
        with self.app.app_context():
            offer = Offer(
                campaign_id=self.campaign_id, brand_id=self.ids['acme'],
                creator_id=self.ids['alice'], rate_cents=500,
                status='in_review', expires_at=utcnow() + timedelta(hours=72),
                submitted_body='%s words' % OFFER_WORDS,
                submitted_gif_url='https://media.giphy.com/media/'
                                  'qa-offer-gif/giphy.gif')
            db.session.add(offer)
            db.session.flush()
            db.session.add(SponsorReview(offer_id=offer.id,
                                         status='pending'))
            db.session.commit()
            self.offer_id = offer.id

    def read(self, viewer, path):
        response = self.sign_in(viewer).get(path)
        return response.status_code, response.get_data(as_text=True)

    def test_an_admin_reads_the_offered_post_on_the_review_page(self):
        status, text = self.read('admin', '/admin/sponsor-review')
        self.assertEqual(status, 200)
        self.assertIn(OFFER_WORDS, text)

    def test_nobody_else_reads_the_review_page(self):
        for viewer in ('carol', 'bob', 'mod', 'alice', 'cora', 'acme'):
            with self.subTest(viewer=viewer):
                status, text = self.read(viewer, '/admin/sponsor-review')
                self.assertEqual(status, 403)
                self.assertEqual(self.leaked(text), set())

    def test_the_offers_of_a_creator_are_not_open_to_anyone_else(self):
        paths = ('/offers', '/offers/%d' % self.offer_id)
        for viewer in ('carol', 'bob', 'mod', 'admin', 'acme'):
            for path in paths:
                with self.subTest(viewer=viewer, path=path):
                    status, text = self.read(viewer, path)
                    self.assertEqual(status, 403)
                    self.assertEqual(self.leaked(text), set())
        inbox_status, inbox = self.read('cora', '/offers')
        self.assertEqual(inbox_status, 200)
        self.assertEqual(self.leaked(inbox), set())
        page_status, page = self.read('cora', '/offers/%d' % self.offer_id)
        self.assertEqual(page_status, 404)
        self.assertEqual(self.leaked(page), set())

    def test_the_page_of_a_campaign_is_not_open_to_a_viewer_who_is_no_brand(
            self):
        for viewer in ('carol', 'cora', 'mod', 'admin', 'alice'):
            with self.subTest(viewer=viewer):
                status, text = self.read(
                    viewer, '/brand/campaigns/%d' % self.campaign_id)
                self.assertEqual(status, 403)
                self.assertEqual(self.leaked(text), set())


class PromotedTests(LeakCase):
    """A promoted post is chosen for the home timeline of a viewer by
    promote.candidate_query, and shown on a card like every other: the lock
    and the label of a sponsored post hold for it too."""

    DAY = date(2026, 12, 10)
    TOPICS = ['sweeptopic']

    def candidates(self, viewer='carol'):
        with self.app.app_context():
            rows = db.session.execute(promote.candidate_query(
                db.session.get(User, self.ids[viewer]), self.TOPICS, [],
                self.DAY)).all()
            return {post.id for post, _campaign_id in rows}

    def candidates_in_a_block(self, blocker, blocked):
        """The candidates of carol while `blocker` has blocked `blocked`."""
        with self.app.app_context():
            block = UserBlock(blocker_id=self.ids[blocker],
                              blocked_id=self.ids[blocked])
            db.session.add(block)
            db.session.commit()
        found = self.candidates()
        with self.app.app_context():
            db.session.delete(db.session.get(
                UserBlock, (self.ids[blocker], self.ids[blocked])))
            db.session.commit()
        return found

    def test_the_sponsored_posts_are_the_candidates_of_a_viewer(self):
        self.assertEqual(self.candidates(),
                         {self.post_ids['sponsored'],
                          self.post_ids['sponsored_locked']})

    def test_a_post_from_a_brand_in_a_block_with_the_viewer_is_no_candidate(
            self):
        for blocker, blocked in (('carol', 'acme'), ('acme', 'carol'),
                                 ('carol', 'alice'), ('alice', 'carol')):
            with self.subTest(blocker=blocker, blocked=blocked):
                self.assertEqual(
                    self.candidates_in_a_block(blocker, blocked), set())

    def test_a_hidden_or_removed_sponsored_post_is_no_candidate(self):
        with self.app.app_context():
            db.session.get(Post, self.post_ids['sponsored']).hidden = True
            db.session.get(Post, self.post_ids['sponsored_locked']) \
                .moderation_status = 'removed'
            db.session.commit()
        self.assertEqual(self.candidates(), set())

    def test_a_locked_sponsored_post_is_never_served_to_the_viewer(self):
        with self.app.app_context():
            carol = db.session.get(User, self.ids['carol'])
            post = db.session.get(Post, self.post_ids['sponsored_locked'])
            self.assertEqual(promote.serve_one(
                self.campaign_id, post, carol, utcnow()), promote.LOCKED)
            with mock.patch.object(gating, 'locked_for', return_value=False):
                self.assertNotEqual(promote.serve_one(
                    self.campaign_id, post, carol, utcnow()), promote.LOCKED)

    def test_a_promoted_card_is_the_placeholder_and_names_its_brand(self):
        locked = self.post_ids['sponsored_locked']
        for number in range(7):
            self.add_post('alice', 'fillerword %d' % number)

        def chosen(viewer, post_ids, now=None):
            return [promote.Promoted(db.session.get(Post, locked),
                                     self.campaign_id, False)]

        client = self.sign_in('carol')
        plain = client.get('/index').get_data(as_text=True)
        self.assertNotIn('promoted-item-', plain)
        with mock.patch.object(promote, 'page_items', side_effect=chosen):
            promoted = client.get('/index').get_data(as_text=True)
        self.assertIn('data-testid="promoted-item-%d"' % locked, promoted)
        self.assertEqual(promoted.count(LOCKED_TEXT),
                         plain.count(LOCKED_TEXT) + 1)
        label = 'sponsored-label-%d' % locked
        self.assertEqual(promoted.count(label), plain.count(label) + 1)
        self.assertEqual(self.leaked(promoted), set())


class GuardTests(LeakCase):
    """A route that returns posts and is in neither SWEPT nor EXEMPT is a
    route nobody drove as a viewer who may not read some of them."""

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

    def test_every_route_that_returns_posts_is_in_the_sweep(self):
        known = SWEPT | set(EXEMPT)
        self.assertEqual(
            sorted(self.endpoints_returning_posts() - known), [],
            'these routes read posts and are in neither SWEPT nor EXEMPT: '
            'add each one to SURFACES (or PER_POST) with the request that '
            'drives it, so the sweep proves a locked, hidden, removed or '
            'blocked post is never in what it returns')

    def test_every_swept_route_exists(self):
        endpoints = {rule.endpoint for rule in self.app.url_map.iter_rules()}
        self.assertEqual(sorted((SWEPT | set(EXEMPT)) - endpoints), [])

    def test_each_surface_path_is_the_route_it_names(self):
        adapter = self.app.url_map.bind('localhost')
        for surface in SURFACES:
            path = surface.path.split('?')[0].format(
                carol=1, list=1, collection=1, list_slug='slug',
                collection_slug='slug')
            with self.subTest(endpoint=surface.endpoint):
                endpoint, _ = adapter.match(path, method='GET')
                self.assertEqual(endpoint, surface.endpoint)
                self.assertEqual(
                    surface.endpoint.startswith('api.'), surface.api)

    def test_a_new_route_that_returns_posts_is_found_and_fails_the_guard(
            self):
        def post_listing():
            return {'items': post_dicts([], None)}

        def unrelated():
            return {'ok': True}

        self.app.add_url_rule('/api/guard-listing', 'api.guard_listing',
                              post_listing)
        self.app.add_url_rule('/api/guard-other', 'api.guard_other',
                              unrelated)
        found = self.endpoints_returning_posts() - (SWEPT | set(EXEMPT))
        self.assertEqual(found, {'api.guard_listing'})


class SweepProofTests(LeakCase):
    """The sweep fails when a listing loses its gating: the same function the
    sweep runs reports the leak once the gating is taken out."""

    def test_taking_out_the_lock_leaks_a_locked_post_everywhere(self):
        for endpoint in ('main.explore', 'main.user', 'main.bookmarks',
                         'main.lists', 'main.show_list',
                         'main.show_collection', 'api.get_list_timeline',
                         'api.get_collection_posts'):
            surface = self.surface(endpoint)
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.leaks('carol', surface), set())
                with mock.patch.object(gating, 'locked_for',
                                       return_value=False):
                    self.assertIn('locked', self.leaks('carol', surface))

    def test_taking_out_the_hidden_filter_leaks_hidden_and_removed_posts(
            self):
        surface = self.surface('main.explore')
        self.assertEqual(self.leaks('carol', surface), set())
        with mock.patch.object(timelines, 'feed_filter',
                               lambda *args, **kwargs: []):
            self.assertGreaterEqual(self.leaks('carol', surface),
                                    {'hidden', 'removed'})

    def test_taking_out_the_collection_filter_leaks_every_unreadable_post(
            self):
        for endpoint in ('api.get_collection_posts', 'main.show_collection'):
            surface = self.surface(endpoint)
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.leaks('carol', surface), set())
                with mock.patch.object(collection_service, 'readable',
                                       lambda viewer: []):
                    self.assertGreaterEqual(
                        self.leaks('carol', surface),
                        {'hidden', 'removed', 'blocked', 'blocker'})

    def test_taking_out_the_list_filter_leaks_every_unreadable_post(self):
        for endpoint in ('main.lists', 'main.show_list'):
            surface = self.surface(endpoint)
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.leaks('carol', surface), set())
                with mock.patch.object(list_timeline, 'feed_filter',
                                       lambda *args, **kwargs: []):
                    self.assertGreaterEqual(
                        self.leaks('carol', surface),
                        {'hidden', 'removed', 'blocked', 'blocker'})

    def test_taking_out_the_lock_leaks_a_translation_a_history_and_a_reveal(
            self):
        post_id = self.post_ids['warned']
        carol = self.sign_in('carol')
        reads = {
            'api translation': lambda: self.api(
                'get', 'carol', '/api/posts/%d/translation?lang=vi' % post_id),
            'web translation': lambda: carol.post(
                '/post/%d/translate' % post_id,
                json={'lang': 'vi', 'csrf_token': ''}),
            'api history': lambda: self.api(
                'get', 'carol', '/api/posts/%d/history' % post_id),
            'reveal': lambda: carol.get('/posts/%d/reveal' % post_id)}
        for name, read in reads.items():
            with self.subTest(route=name):
                self.assertEqual(
                    self.leaked(read().get_data(as_text=True)), set())
                with mock.patch.object(gating, 'locked_for',
                                       return_value=False):
                    response = read()
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(
                        'locked',
                        self.leaked(response.get_data(as_text=True)))

    def test_taking_out_the_search_lock_leaks_a_locked_post(self):
        surface = self.surface('main.search')
        self.assertEqual(self.leaks('carol', surface), set())
        with mock.patch.object(gating, 'search_filter',
                               return_value={'bool': {'must': []}}), \
                mock.patch.object(gating, 'locked_for', return_value=False):
            self.assertIn('locked', self.leaks('carol', surface))


if __name__ == '__main__':
    unittest.main(verbosity=2)
