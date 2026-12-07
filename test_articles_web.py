#!/usr/bin/env python
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import json
import re
import unittest
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from flask import render_template_string
import sqlalchemy as sa
from app import create_app, db
from app.articles import ArticleError, domains, service
from app.models import (
    Article, ArticleSlug, AuditLog, CtaDomain, Post, User)
from app.moderation import utcnow
from app.moderation.decisions import decide_reports
from app.moderation.reports import report_post
from app.moderation.rules import AUTO_HIDE_REPORTS
from config import Config

BASE = 'https://blog.example.com'
COVER = 'https://media.giphy.com/media/abc123/giphy.gif'
SITEMAP_NS = {'s': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
ITEM_KEYS = {
    'id', 'title', 'slug', 'url', 'status', 'body_md', 'body_html',
    'cover_gif_url', 'tags', 'cta', 'author_id', 'username', 'scheduled_for',
    'published_at', 'created_at', 'updated_at', 'companion_post_id'}
CTA = {'heading': 'Try it', 'text': 'A good offer', 'label': 'Go',
       'url': 'https://shop.example.com/offer'}


class TestConfig(Config):
    TESTING = True
    SERVER_NAME = None
    SQLALCHEMY_DATABASE_URI = 'sqlite://'
    ELASTICSEARCH_URL = None
    WTF_CSRF_ENABLED = False
    PUBLIC_BASE_URL = BASE


class CsrfConfig(TestConfig):
    WTF_CSRF_ENABLED = True


def testids(page):
    return set(re.findall(r'data-testid="([^"]*)"', page))


def tag_of(page, testid):
    match = re.search(r'<[^>]*data-testid="%s"[^>]*>' % re.escape(testid),
                      page)
    return match.group(0) if match else None


def attribute_of(tag, name):
    return re.search(r'%s="([^"]*)"' % name, tag).group(1)


def text_of(page, testid):
    match = re.search(
        r'data-testid="%s"[^>]*>\s*([^<]*?)\s*<' % re.escape(testid), page)
    return match.group(1) if match else None


def json_ld_of(page):
    match = re.search(
        r'<script type="application/ld\+json">(.*?)</script>', page, re.S)
    return match.group(1) if match else None


def path_of(response):
    return urlsplit(response.headers['Location']).path


class MetaCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.metas = []

    def handle_starttag(self, tag, attrs):
        if tag == 'meta':
            self.metas.append(dict(attrs))


def meta_content(page, **match):
    """The content of the meta tag of `page` whose attributes include
    `match`, as a browser reads it, None when there is no such tag."""
    collector = MetaCollector()
    collector.feed(page)
    for meta in collector.metas:
        if all(meta.get(name) == value for name, value in match.items()):
            return meta.get('content')
    return None


def robots_of(page):
    """The content of the robots meta tag of `page`, which must have one: a
    page without it fails here, so that a change in how the template writes
    the tag cannot turn an expected tag into a quiet None. A test that
    expects no tag asks for `meta_content(page, name='robots')`, which reads
    the tag the way a browser does, whatever its attribute order or
    quoting."""
    content = meta_content(page, name='robots')
    if content is None:
        raise AssertionError('the page has no robots meta tag')
    return content


def token_of(html):
    return re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)


def form_of(html, action):
    return re.search(r'<form[^>]*action="%s".*?</form>' % re.escape(action),
                     html, re.S).group(0)


def future(days=2):
    return utcnow() + timedelta(days=days)


class ArticlesWebCase(unittest.TestCase):
    config = TestConfig

    def setUp(self):
        self.app = create_app(self.config)
        self.clients = {}
        self.ids = {}
        self.tokens = {}
        with self.app.app_context():
            db.create_all()
            for name, fields in (
                    ('writer', {}), ('reader', {}), ('other', {}),
                    ('boss', {'is_admin': True}),
                    ('mod', {'is_moderator': True})):
                user = User(username=name, email=name + '@example.com',
                            **fields)
                user.set_password('cat')
                db.session.add(user)
            db.session.add(CtaDomain(domain='example.com'))
            db.session.commit()
            for user in db.session.scalars(sa.select(User)):
                self.ids[user.username] = user.id
                self.tokens[user.username] = user.get_token()
            db.session.commit()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()

    def client_of(self, username):
        if username not in self.clients:
            client = self.app.test_client()
            response = client.post('/auth/login', data={
                'username': username, 'password': 'cat'})
            self.assertEqual(response.status_code, 302)
            self.clients[username] = client
        return self.clients[username]

    def get(self, username, url, **kwargs):
        client = self.client_of(username) if username \
            else self.app.test_client()
        return client.get(url, **kwargs)

    def page(self, username, url):
        response = self.get(username, url)
        self.assertEqual(response.status_code, 200, url)
        return response.get_data(as_text=True)

    def post(self, username, url, data=None, follow=False):
        return self.client_of(username).post(
            url, data=data or {}, follow_redirects=follow)

    def user(self, name):
        return db.session.get(User, self.ids[name])

    def make(self, status='draft', author='writer', title='A fine article',
             body='Some **bold** words.', **kwargs):
        """A new article in `status`; its id and slug."""
        with self.app.app_context():
            user = self.user(author)
            article = service.create_article(
                user, title=title, body_md=body, **kwargs)
            if status == 'scheduled':
                service.schedule_article(user, article, future())
            elif status in ('published', 'unpublished'):
                service.publish_article(user, article)
            if status == 'unpublished':
                service.unpublish_article(user, article)
            return article.id, article.slug

    def row(self, article_id):
        with self.app.app_context():
            article = db.session.get(Article, article_id)
            return {
                'status': article.status, 'slug': article.slug,
                'title': article.title, 'body_md': article.body_md,
                'companion': article.companion_post_id,
                'cta_url': article.cta_url,
                'scheduled_for': article.scheduled_for}

    def count(self, model, *conditions):
        with self.app.app_context():
            return db.session.scalar(
                sa.select(sa.func.count()).select_from(model)
                .where(*conditions))

    def hide(self, article_id):
        """Report the companion post of the article until it is hidden."""
        with self.app.app_context():
            article = db.session.get(Article, article_id)
            post = db.session.get(Post, article.companion_post_id)
            for number in range(AUTO_HIDE_REPORTS):
                reporter = User(username='rep%d' % number,
                                email='rep%d@example.com' % number)
                db.session.add(reporter)
                db.session.commit()
                report_post(reporter, post, 'spam')
            self.assertTrue(post.hidden)
            return post.id


class AuthorListTests(ArticlesWebCase):
    def test_the_list_needs_a_sign_in(self):
        response = self.get(None, '/articles')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])

    def test_the_list_shows_only_the_authors_articles(self):
        mine, _slug = self.make(title='Mine alone')
        theirs, _slug = self.make(author='reader', title='Theirs alone')
        page = self.page('writer', '/articles')
        self.assertIn('data-testid="article-row-%d"' % mine, page)
        self.assertNotIn('article-row-%d"' % theirs, page)
        self.assertIn('Mine alone', page)
        self.assertNotIn('Theirs alone', page)

    def test_an_author_without_articles_sees_an_empty_state(self):
        page = self.page('writer', '/articles')
        self.assertIn('data-testid="articles-empty"', page)
        self.assertIn('data-testid="article-new"', page)

    def test_each_row_says_its_status(self):
        labels = {'draft': 'Draft', 'scheduled': 'Scheduled',
                  'published': 'Published', 'unpublished': 'Unpublished'}
        ids = {status: self.make(status, title='Is ' + status)[0]
               for status in labels}
        page = self.page('writer', '/articles')
        for status, label in labels.items():
            self.assertEqual(
                text_of(page, 'article-status-%d' % ids[status]), label)
        self.assertIn('article-view-%d' % ids['published'], testids(page))
        self.assertNotIn('article-view-%d' % ids['draft'], testids(page))
        self.assertIn('article-scheduled-%d' % ids['scheduled'],
                      testids(page))

    def test_the_domains_link_is_for_an_admin(self):
        self.assertNotIn('cta-domains-link',
                         testids(self.page('writer', '/articles')))
        self.assertIn('cta-domains-link',
                      testids(self.page('boss', '/articles')))


class EditorTests(ArticlesWebCase):
    def fields(self, **overrides):
        data = {'title': 'Hello world', 'body_md': 'Body text',
                'tags': 'Python, web', 'gif_url': '', 'cta_heading': '',
                'cta_text': '', 'cta_label': '', 'cta_url': ''}
        data.update(overrides)
        return data

    def test_the_new_article_form_has_the_picker_and_no_slug(self):
        page = self.page('writer', '/articles/new')
        self.assertIn('data-testid="article-save-draft"', page)
        self.assertIn('data-testid="gif-picker"', page)
        self.assertIn('id="gif_url"', page)
        self.assertNotIn('name="slug"', page)
        self.assertNotIn('article-state', testids(page))

    def test_saving_a_new_article_makes_a_draft_and_opens_the_editor(self):
        response = self.post('writer', '/articles/new', self.fields())
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            article = db.session.scalar(sa.select(Article))
            self.assertEqual(
                path_of(response), '/articles/%d/edit' % article.id)
            self.assertEqual(article.status, 'draft')
            self.assertEqual(article.slug, 'hello-world')
            self.assertEqual(article.author_id, self.ids['writer'])
            self.assertEqual(service.tag_names_of(article),
                             ['python', 'web'])
            self.assertIsNone(article.cta_url)

    def test_a_call_to_action_on_an_allowed_domain_is_saved(self):
        self.post('writer', '/articles/new', self.fields(
            cta_heading='Try it', cta_text='A good offer',
            cta_label='Go', cta_url='https://shop.example.com/offer'))
        with self.app.app_context():
            article = db.session.scalar(sa.select(Article))
            self.assertEqual(service.current_cta(article), CTA)

    def test_a_link_off_the_list_is_refused_and_nothing_is_saved(self):
        response = self.post('writer', '/articles/new', self.fields(
            title='Kept in the form', cta_label='Go',
            cta_url='https://evil.example.net/x'))
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn('data-testid="article-form-error"', page)
        self.assertIn('allowed domains', page)
        self.assertIn('value="Kept in the form"', page)
        self.assertEqual(self.count(Article), 0)

    def test_a_call_to_action_needs_a_label(self):
        response = self.post('writer', '/articles/new', self.fields(
            cta_url='https://shop.example.com/offer'))
        self.assertIn('Enter a label for the button.',
                      response.get_data(as_text=True))
        self.assertEqual(self.count(Article), 0)

    def test_a_title_is_required(self):
        response = self.post('writer', '/articles/new',
                             self.fields(title=' '))
        self.assertIn('Enter a title.', response.get_data(as_text=True))

    def test_the_editor_shows_what_was_saved(self):
        article_id, slug = self.make(
            tags=['one', 'two'], cover_gif_url=COVER, cta=CTA)
        page = self.page('writer', '/articles/%d/edit' % article_id)
        self.assertIn('value="A fine article"', page)
        self.assertIn('Some **bold** words.', page)
        self.assertIn('value="one, two"', page)
        self.assertIn('value="%s"' % slug, page)
        self.assertIn('value="%s"' % COVER, page)
        self.assertIn('value="https://shop.example.com/offer"', page)
        self.assertEqual(text_of(page, 'article-status'), 'Draft')
        self.assertIn('data-testid="article-updated"', page)
        self.assertIn('0 revisions', page)

    def test_saving_changes_keeps_the_slug(self):
        article_id, slug = self.make()
        response = self.post(
            'writer', '/articles/%d/edit' % article_id,
            self.fields(title='A new title', body_md='New words.',
                        slug=''), follow=True)
        self.assertIn('Article saved.', response.get_data(as_text=True))
        row = self.row(article_id)
        self.assertEqual(row['title'], 'A new title')
        self.assertEqual(row['body_md'], 'New words.')
        self.assertEqual(row['slug'], slug)

    def test_removing_the_call_to_action_takes_it_off(self):
        article_id, slug = self.make(cta=CTA)
        self.post('writer', '/articles/%d/edit' % article_id,
                  self.fields(title='A fine article', slug=slug))
        self.assertIsNone(self.row(article_id)['cta_url'])

    def test_a_new_slug_keeps_the_old_address_redirecting(self):
        article_id, slug = self.make('published')
        self.post('writer', '/articles/%d/edit' % article_id,
                  self.fields(title='A fine article', slug='Brand New'))
        self.assertEqual(self.row(article_id)['slug'], 'brand-new')
        old = self.get(None, '/a/' + slug)
        self.assertEqual(old.status_code, 301)
        self.assertEqual(path_of(old), '/a/brand-new')
        self.assertEqual(self.get(None, '/a/brand-new').status_code, 200)

    def test_a_slug_another_article_has_saves_nothing(self):
        _first, taken = self.make(title='First one')
        second, _slug = self.make(title='Second one')
        response = self.post(
            'writer', '/articles/%d/edit' % second,
            self.fields(title='Changed title', slug=taken))
        page = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('That slug is already in use.', page)
        self.assertEqual(self.row(second)['title'], 'Second one')

    def test_someone_elses_article_is_a_404_everywhere(self):
        article_id, _slug = self.make()
        for url in ('/articles/%d/edit', '/articles/%d/revisions'):
            self.assertEqual(
                self.get('reader', url % article_id).status_code, 404)
        for action in ('publish', 'schedule', 'draft', 'unpublish',
                       'delete', 'edit'):
            response = self.post('reader', '/articles/%d/%s' % (
                article_id, action), self.fields())
            self.assertEqual(response.status_code, 404, action)
        self.assertEqual(self.row(article_id)['status'], 'draft')
        self.assertEqual(self.row(article_id)['title'], 'A fine article')

    def test_an_unknown_or_oversize_id_is_a_404(self):
        for article_id in (999999, 2 ** 63, 2 ** 70):
            self.assertEqual(self.get(
                'writer', '/articles/%d/edit' % article_id).status_code, 404)
            self.assertEqual(self.post(
                'writer', '/articles/%d/publish' % article_id
            ).status_code, 404)

    def test_the_editor_needs_a_sign_in(self):
        article_id, _slug = self.make()
        for url in ('/articles/new', '/articles/%d/edit' % article_id):
            response = self.get(None, url)
            self.assertEqual(response.status_code, 302)
            self.assertIn('/auth/login', response.headers['Location'])


class StateButtonTests(ArticlesWebCase):
    def buttons(self, status):
        article_id, _slug = self.make(status)
        page = self.page('writer', '/articles/%d/edit' % article_id)
        return testids(page) & {
            'article-schedule', 'article-draft', 'article-publish',
            'article-unpublish', 'article-delete'}

    def test_the_buttons_follow_the_status(self):
        self.assertEqual(self.buttons('draft'), {
            'article-schedule', 'article-publish', 'article-delete'})
        self.assertEqual(self.buttons('scheduled'), {
            'article-draft', 'article-publish'})
        self.assertEqual(self.buttons('published'), {'article-unpublish'})
        self.assertEqual(self.buttons('unpublished'), {
            'article-publish', 'article-delete'})

    def test_an_unpublished_article_offers_to_publish_again(self):
        article_id, _slug = self.make('unpublished')
        page = self.page('writer', '/articles/%d/edit' % article_id)
        self.assertEqual(text_of(page, 'article-publish'), 'Publish again')

    def test_publish_makes_the_article_public(self):
        article_id, slug = self.make()
        response = self.post(
            'writer', '/articles/%d/publish' % article_id, follow=True)
        page = response.get_data(as_text=True)
        self.assertIn('Article published.', page)
        self.assertEqual(text_of(page, 'article-status'), 'Published')
        row = self.row(article_id)
        self.assertEqual(row['status'], 'published')
        self.assertIsNotNone(row['companion'])
        self.assertEqual(self.get(None, '/a/' + slug).status_code, 200)

    def test_an_illegal_move_is_said_on_the_page(self):
        article_id, _slug = self.make('published')
        response = self.post(
            'writer', '/articles/%d/publish' % article_id, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('cannot be made published',
                      response.get_data(as_text=True))
        self.assertEqual(self.row(article_id)['status'], 'published')

    def test_an_article_with_no_text_cannot_be_published(self):
        article_id, _slug = self.make(body='')
        response = self.post(
            'writer', '/articles/%d/publish' % article_id, follow=True)
        self.assertIn('Write the article before it goes out.',
                      response.get_data(as_text=True))
        self.assertEqual(self.row(article_id)['status'], 'draft')

    def test_a_blocked_author_is_told_why(self):
        article_id, _slug = self.make()
        with self.app.app_context():
            self.user('writer').posting_blocked_until = future(1)
            db.session.commit()
        response = self.post(
            'writer', '/articles/%d/publish' % article_id, follow=True)
        self.assertIn('You cannot publish until',
                      response.get_data(as_text=True))
        self.assertEqual(self.row(article_id)['status'], 'draft')

    def test_schedule_takes_a_time_in_utc(self):
        article_id, _slug = self.make()
        when = future(3).replace(microsecond=0, second=0)
        response = self.post(
            'writer', '/articles/%d/schedule' % article_id,
            {'publish_at': when.strftime('%Y-%m-%dT%H:%M')}, follow=True)
        page = response.get_data(as_text=True)
        self.assertIn('Article scheduled.', page)
        self.assertEqual(text_of(page, 'article-status'), 'Scheduled')
        row = self.row(article_id)
        self.assertEqual(row['status'], 'scheduled')
        self.assertEqual(row['scheduled_for'], when)
        self.assertIn(when.strftime('%Y-%m-%d %H:%M'),
                      text_of(page, 'article-scheduled'))

    def test_schedule_refuses_the_past_and_a_missing_time(self):
        article_id, _slug = self.make()
        past = (utcnow() - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M')
        for value, message in ((past, 'Pick a time in the future.'),
                               ('', 'Pick a date and time.'),
                               ('tomorrow', 'Pick a date and time.')):
            response = self.post(
                'writer', '/articles/%d/schedule' % article_id,
                {'publish_at': value}, follow=True)
            self.assertIn(message, response.get_data(as_text=True))
            self.assertEqual(self.row(article_id)['status'], 'draft')

    def test_back_to_draft_unschedules(self):
        article_id, _slug = self.make('scheduled')
        self.post('writer', '/articles/%d/draft' % article_id)
        row = self.row(article_id)
        self.assertEqual(row['status'], 'draft')
        self.assertIsNone(row['scheduled_for'])

    def test_a_scheduled_article_can_be_published_now(self):
        article_id, _slug = self.make('scheduled')
        self.post('writer', '/articles/%d/publish' % article_id)
        self.assertEqual(self.row(article_id)['status'], 'published')

    def test_unpublish_and_publish_again(self):
        article_id, slug = self.make('published')
        self.post('writer', '/articles/%d/unpublish' % article_id)
        self.assertEqual(self.row(article_id)['status'], 'unpublished')
        self.assertEqual(self.get(None, '/a/' + slug).status_code, 404)
        self.post('writer', '/articles/%d/publish' % article_id)
        self.assertEqual(self.row(article_id)['status'], 'published')
        self.assertEqual(self.get(None, '/a/' + slug).status_code, 200)

    def test_delete_removes_a_draft_and_goes_to_the_list(self):
        article_id, _slug = self.make()
        response = self.post(
            'writer', '/articles/%d/delete' % article_id, {'confirm': 'yes'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(path_of(response), '/articles')
        self.assertEqual(self.count(Article), 0)

    def test_a_published_article_is_not_deleted(self):
        article_id, _slug = self.make('published')
        response = self.post(
            'writer', '/articles/%d/delete' % article_id, {'confirm': 'yes'},
            follow=True)
        self.assertIn('cannot be deleted', response.get_data(as_text=True))
        self.assertEqual(self.count(Article), 1)

    def test_the_editor_offers_delete_as_a_link_to_a_confirmation(self):
        article_id, _slug = self.make()
        page = self.page('writer', '/articles/%d/edit' % article_id)
        link = tag_of(page, 'article-delete')
        self.assertTrue(link.startswith('<a '))
        self.assertEqual(attribute_of(link, 'href'),
                         '/articles/%d/delete' % article_id)
        self.assertNotIn('action="/articles/%d/delete"' % article_id, page)

    def test_the_confirmation_page_asks_before_anything_is_deleted(self):
        article_id, _slug = self.make(title='Worth keeping')
        page = self.page('writer', '/articles/%d/delete' % article_id)
        self.assertIn('Worth keeping', page)
        self.assertIn('article-delete-warning', testids(page))
        self.assertIn('article-delete-confirm', testids(page))
        cancel = tag_of(page, 'article-delete-cancel')
        self.assertEqual(attribute_of(cancel, 'href'),
                         '/articles/%d/edit' % article_id)
        self.assertEqual(self.count(Article), 1)

    def test_a_post_without_the_confirmation_deletes_nothing(self):
        article_id, _slug = self.make()
        response = self.post(
            'writer', '/articles/%d/delete' % article_id, follow=True)
        self.assertIn('confirm on the page that opens',
                      response.get_data(as_text=True))
        self.assertEqual(self.count(Article), 1)

    def test_the_confirmation_page_of_a_published_article_is_the_editor(self):
        article_id, _slug = self.make('published')
        response = self.get('writer', '/articles/%d/delete' % article_id,
                            follow_redirects=True)
        self.assertEqual(response.request.path,
                         '/articles/%d/edit' % article_id)
        self.assertIn('cannot be deleted', response.get_data(as_text=True))

    def test_the_confirmation_page_is_the_authors_alone(self):
        article_id, _slug = self.make()
        url = '/articles/%d/delete' % article_id
        self.assertEqual(self.get('reader', url).status_code, 404)
        response = self.get(None, url)
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        self.assertEqual(self.get('writer', '/articles/999999/delete'
                                  ).status_code, 404)


class RevisionPageTests(ArticlesWebCase):
    def test_the_revisions_of_a_published_article_are_listed_newest_first(
            self):
        article_id, _slug = self.make('published', title='First title')
        with self.app.app_context():
            article = db.session.get(Article, article_id)
            service.update_article(
                self.user('writer'), article, title='Second title')
        page = self.page('writer', '/articles/%d/revisions' % article_id)
        self.assertLess(page.index('data-testid="revision-2"'),
                        page.index('data-testid="revision-1"'))
        self.assertIn('Second title', page)
        self.assertIn('First title', page)

    def test_the_editor_counts_the_revisions(self):
        article_id, _slug = self.make('published')
        page = self.page('writer', '/articles/%d/edit' % article_id)
        self.assertIn('1 revision', page)
        self.assertEqual(text_of(page, 'article-view'), 'View article')

    def test_a_draft_has_no_revisions(self):
        article_id, _slug = self.make()
        page = self.page('writer', '/articles/%d/revisions' % article_id)
        self.assertIn('data-testid="revisions-empty"', page)


class PublicPageTests(ArticlesWebCase):
    def test_anyone_reads_a_published_article(self):
        article_id, slug = self.make(
            'published', title='Search friendly', tags=['python'],
            cover_gif_url=COVER)
        page = self.page(None, '/a/' + slug)
        self.assertIn('<title>Search friendly - Microblog</title>', page)
        self.assertIn('<h1 class="text-break" data-testid="article-title">'
                      'Search friendly</h1>', page)
        self.assertIn('<strong>bold</strong>', page)
        self.assertEqual(text_of(page, 'article-author'), 'writer')
        self.assertIn('data-testid="article-cover"', page)
        self.assertIn('/tag/python', page)
        self.assertIn('data-testid="article-%d"' % article_id, page)
        self.assertNotIn('article-banner', testids(page))

    def test_the_head_has_the_description_the_canonical_and_open_graph(self):
        _article_id, slug = self.make('published', title='Search friendly')
        page = self.page(None, '/a/' + slug)
        self.assertIn('<meta name="description" content="Some bold words.">',
                      page)
        self.assertIn('<link rel="canonical" href="%s/a/%s">' % (BASE, slug),
                      page)
        self.assertIn('<meta property="og:type" content="article">', page)
        self.assertIn(
            '<meta property="og:title" content="Search friendly">', page)
        self.assertIn('<meta property="og:url" content="%s/a/%s">'
                      % (BASE, slug), page)
        self.assertIn('<meta name="twitter:card" content="summary">', page)
        self.assertIsNone(meta_content(page, name='robots'))
        self.assertNotIn('noindex', page)

    def test_the_json_ld_is_an_article(self):
        article_id, slug = self.make('published', title='Search friendly',
                                     tags=['python'])
        data = json.loads(json_ld_of(self.page(None, '/a/' + slug)))
        self.assertEqual(data['@type'], 'Article')
        self.assertEqual(data['headline'], 'Search friendly')
        self.assertEqual(data['mainEntityOfPage'], '%s/a/%s' % (BASE, slug))
        self.assertEqual(data['author']['name'], 'writer')
        self.assertEqual(data['keywords'], 'python')
        self.assertIn('datePublished', data)

    def test_the_json_ld_cannot_be_closed_by_a_title(self):
        title = 'Hi </script><script>alert(1)</script>'
        _article_id, slug = self.make('published', title=title)
        page = self.page(None, '/a/' + slug)
        self.assertNotIn('</script><script>alert(1)', page)
        block = json_ld_of(page)
        self.assertIn('<\\/script>', block)
        self.assertNotIn('</', block)
        self.assertEqual(json.loads(block)['headline'], title)

    def test_the_call_to_action_shows_while_its_domain_is_listed(self):
        article_id, slug = self.make('published', cta=CTA)
        page = self.page(None, '/a/' + slug)
        link = tag_of(page, 'article-cta-link-%d' % article_id)
        self.assertRegex(attribute_of(link, 'href'),
                         r'^/c/%d/[\w-]+$' % article_id)
        self.assertNotIn(CTA['url'], page)
        self.assertIn('nofollow', link)
        self.assertIn('Try it', page)
        with self.app.app_context():
            domains.remove_domain(self.user('boss'), 'example.com')
        page = self.page(None, '/a/' + slug)
        self.assertNotIn('article-cta-%d' % article_id, testids(page))
        self.assertNotIn(CTA['url'], page)

    def test_the_report_link_goes_to_the_companion_post(self):
        article_id, slug = self.make('published')
        companion = self.row(article_id)['companion']
        for viewer in (None, 'reader'):
            page = self.page(viewer, '/a/' + slug)
            link = tag_of(page, 'report-article-%d' % article_id)
            self.assertEqual(attribute_of(link, 'href'),
                             '/post/%d/report' % companion)
        self.assertNotIn('report-article-%d' % article_id,
                         testids(self.page('writer', '/a/' + slug)))

    def test_an_edited_article_says_it_was_updated(self):
        article_id, slug = self.make('published')
        self.assertNotIn('article-updated',
                         testids(self.page(None, '/a/' + slug)))
        with self.app.app_context():
            article = db.session.get(Article, article_id)
            service.update_article(
                self.user('writer'), article, body_md='Changed words.')
            article.updated_at = utcnow() + timedelta(days=1)
            db.session.commit()
        self.assertIn('article-updated',
                      testids(self.page(None, '/a/' + slug)))

    def test_only_the_author_sees_an_article_that_is_not_published(self):
        for status in ('draft', 'scheduled', 'unpublished'):
            article_id, slug = self.make(status, title='Is ' + status)
            for viewer in (None, 'reader'):
                self.assertEqual(
                    self.get(viewer, '/a/' + slug).status_code, 404,
                    (status, viewer))
            page = self.page('writer', '/a/' + slug)
            self.assertIn('data-testid="article-banner"', page)
            self.assertEqual(robots_of(page), 'noindex')
            self.assertIn('article-edit-link-%d' % article_id, testids(page))

    def test_an_unknown_slug_is_a_404(self):
        self.assertEqual(self.get(None, '/a/no-such-article').status_code,
                         404)

    def test_an_old_slug_redirects_to_the_current_one(self):
        article_id, first = self.make('published')
        with self.app.app_context():
            article = db.session.get(Article, article_id)
            service.set_slug(self.user('writer'), article, 'second name')
            service.set_slug(self.user('writer'), article, 'third name')
        for old in (first, 'second-name'):
            response = self.get(None, '/a/' + old)
            self.assertEqual(response.status_code, 301, old)
            self.assertEqual(path_of(response), '/a/third-name')
        self.assertEqual(self.count(ArticleSlug), 2)
        followed = self.get(None, '/a/' + first, follow_redirects=True)
        self.assertEqual(followed.status_code, 200)
        self.assertIn('A fine article', followed.get_data(as_text=True))

    def test_the_old_slug_of_a_draft_is_a_404_for_others(self):
        article_id, first = self.make()
        with self.app.app_context():
            article = db.session.get(Article, article_id)
            service.set_slug(self.user('writer'), article, 'renamed')
        self.assertEqual(self.get(None, '/a/' + first).status_code, 404)
        self.assertEqual(self.get('writer', '/a/' + first).status_code, 301)

    def test_a_hidden_companion_post_makes_the_page_a_404(self):
        article_id, slug = self.make('published')
        self.hide(article_id)
        for viewer in (None, 'reader', 'mod'):
            self.assertEqual(self.get(viewer, '/a/' + slug).status_code, 404)
        page = self.page('writer', '/a/' + slug)
        self.assertIn('Moderators have hidden or removed', page)

    def test_a_dismissal_of_the_reports_shows_the_page_again(self):
        article_id, slug = self.make('published')
        post_id = self.hide(article_id)
        with self.app.app_context():
            decide_reports(self.user('mod'), db.session.get(Post, post_id),
                           'dismiss')
        self.assertEqual(self.get(None, '/a/' + slug).status_code, 200)

    def test_a_removal_keeps_the_page_a_404_for_everyone_but_the_author(self):
        article_id, slug = self.make('published')
        post_id = self.hide(article_id)
        with self.app.app_context():
            decide_reports(self.user('mod'), db.session.get(Post, post_id),
                           'remove', reason='spam')
        for viewer in (None, 'reader', 'mod'):
            self.assertEqual(self.get(viewer, '/a/' + slug).status_code, 404)
        self.assertEqual(self.get('writer', '/a/' + slug).status_code, 200)


class ListingTests(ArticlesWebCase):
    def sitemap(self):
        response = self.get(None, '/sitemap.xml')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.content_type.startswith('application/xml'))
        return ET.fromstring(response.get_data())

    def test_the_sitemap_lists_only_published_articles(self):
        _id, published = self.make('published', title='Out there')
        self.make('draft', title='Only a draft')
        self.make('scheduled', title='Not yet')
        self.make('unpublished', title='Taken down')
        hidden_id, _hidden = self.make('published', title='Held back')
        self.hide(hidden_id)
        locations = [node.text for node in
                     self.sitemap().findall('s:url/s:loc', SITEMAP_NS)]
        self.assertEqual(locations, ['%s/a/%s' % (BASE, published)])

    def test_each_sitemap_entry_has_a_last_modified_time(self):
        self.make('published')
        stamp = self.sitemap().find('s:url/s:lastmod', SITEMAP_NS).text
        self.assertRegex(stamp, r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')

    def test_the_sitemap_of_a_site_without_articles_is_empty(self):
        self.make('draft')
        root = self.sitemap()
        self.assertEqual(root.findall('s:url', SITEMAP_NS), [])

    def feed(self, username):
        response = self.get(None, '/authors/%s/rss.xml' % username)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response.content_type.startswith('application/rss+xml'))
        return ET.fromstring(response.get_data()).find('channel')

    def test_the_feed_has_the_authors_published_articles_newest_first(self):
        first_id, first = self.make(
            'published', title='First out', tags=['one'])
        _id, second = self.make('published', title='Second out')
        self.make('draft', title='A draft')
        self.make('unpublished', title='Taken down')
        self.make('published', author='reader', title='Someone elses')
        channel = self.feed('writer')
        self.assertEqual(channel.find('title').text, 'Articles by writer')
        self.assertEqual(channel.find('link').text, BASE + '/user/writer')
        items = channel.findall('item')
        self.assertEqual([item.find('link').text for item in items],
                         ['%s/a/%s' % (BASE, second),
                          '%s/a/%s' % (BASE, first)])
        oldest = items[1]
        self.assertEqual(oldest.find('title').text, 'First out')
        guid = oldest.find('guid')
        self.assertEqual(guid.text, 'article-%d@blog.example.com' % first_id)
        self.assertEqual(guid.get('isPermaLink'), 'false')
        self.assertEqual(oldest.find('description').text, 'Some bold words.')
        self.assertEqual([c.text for c in oldest.findall('category')],
                         ['one'])
        self.assertIsNotNone(parsedate_to_datetime(
            oldest.find('pubDate').text))

    def test_the_feed_leaves_out_an_article_moderators_hid(self):
        hidden_id, _slug = self.make('published', title='Held back')
        self.hide(hidden_id)
        self.assertEqual(self.feed('writer').findall('item'), [])

    def test_an_author_without_articles_has_an_empty_feed(self):
        self.assertEqual(self.feed('reader').findall('item'), [])

    def test_an_unknown_author_is_a_404(self):
        self.assertEqual(
            self.get(None, '/authors/nobody/rss.xml').status_code, 404)

    def test_a_title_with_a_control_character_keeps_the_xml_valid(self):
        self.make('published', title='Bell\x07 ring')
        self.assertEqual(
            self.feed('writer').find('item/title').text, 'Bell ring')
        self.assertEqual(
            len(self.sitemap().findall('s:url', SITEMAP_NS)), 1)


class TimelineCardTests(ArticlesWebCase):
    def test_a_published_articles_post_links_to_the_article(self):
        article_id, slug = self.make('published')
        companion = self.row(article_id)['companion']
        page = self.page('reader', '/explore')
        self.assertIn('article-badge-%d' % companion, testids(page))
        link = tag_of(page, 'article-link-%d' % article_id)
        self.assertEqual(attribute_of(link, 'href'), '/a/' + slug)

    def test_an_unpublished_articles_post_has_no_card(self):
        article_id, _slug = self.make('unpublished')
        page = self.page('writer', '/explore')
        self.assertNotIn('article-link-%d' % article_id, testids(page))

    def test_a_plain_post_has_no_card(self):
        with self.app.app_context():
            db.session.add(
                Post(body='Just a post', user_id=self.ids['writer']))
            db.session.commit()
        page = self.page('reader', '/explore')
        self.assertIn('Just a post', page)
        self.assertFalse(
            [name for name in testids(page) if name.startswith('article-')])


class DomainPageTests(ArticlesWebCase):
    def test_only_an_admin_reaches_the_page(self):
        response = self.get(None, '/admin/cta-domains')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/auth/login', response.headers['Location'])
        for viewer in ('writer', 'mod'):
            self.assertEqual(
                self.get(viewer, '/admin/cta-domains').status_code, 403)
            self.assertEqual(self.post(
                viewer, '/admin/cta-domains', {'domain': 'evil.com'}
            ).status_code, 403)
            self.assertEqual(self.post(
                viewer, '/admin/cta-domains/example.com/remove'
            ).status_code, 403)
        self.assertEqual(self.listed(), ['example.com'])

    def listed(self):
        with self.app.app_context():
            return [row.domain for row in domains.list_domains()]

    def test_the_page_lists_the_domains_with_a_remove_button(self):
        page = self.page('boss', '/admin/cta-domains')
        self.assertIn('cta-domain-example.com', testids(page))
        self.assertIn('cta-domain-remove-example.com', testids(page))

    def test_adding_a_domain_is_audited(self):
        response = self.post('boss', '/admin/cta-domains',
                             {'domain': ' Shop.Example.org '}, follow=True)
        page = response.get_data(as_text=True)
        self.assertIn('shop.example.org was added.', page)
        self.assertIn('cta-domain-shop.example.org', testids(page))
        with self.app.app_context():
            entry = db.session.scalar(
                sa.select(AuditLog).where(
                    AuditLog.action == 'cta_domain_added'))
            self.assertEqual(entry.actor_id, self.ids['boss'])
            self.assertEqual(json.loads(entry.detail_json),
                             {'domain': 'shop.example.org'})

    def test_a_domain_already_listed_is_refused(self):
        response = self.post('boss', '/admin/cta-domains',
                             {'domain': 'EXAMPLE.com'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('already on the list', response.get_data(as_text=True))
        self.assertEqual(self.count(AuditLog,
                                    AuditLog.action == 'cta_domain_added'), 0)

    def test_a_bad_domain_is_refused(self):
        for value in ('', 'not a domain', 'https://evil.com/path',
                      '1.2.3.4', 'localhost', 'a..b.com'):
            response = self.post('boss', '/admin/cta-domains',
                                 {'domain': value})
            self.assertIn('Enter a domain such as example.com.',
                          response.get_data(as_text=True), value)
        self.assertEqual(self.count(CtaDomain), 1)

    def test_removing_a_domain_is_audited(self):
        response = self.post('boss', '/admin/cta-domains/example.com/remove',
                             follow=True)
        self.assertIn('example.com was removed.',
                      response.get_data(as_text=True))
        self.assertEqual(self.count(CtaDomain), 0)
        with self.app.app_context():
            entry = db.session.scalar(
                sa.select(AuditLog).where(
                    AuditLog.action == 'cta_domain_removed'))
            self.assertEqual(entry.actor_id, self.ids['boss'])

    def test_removing_an_unlisted_domain_is_said_on_the_page(self):
        response = self.post('boss', '/admin/cta-domains/other.com/remove',
                             follow=True)
        self.assertIn('That domain is not on the list.',
                      response.get_data(as_text=True))

    def test_an_article_cannot_go_out_with_a_link_that_left_the_list(self):
        article_id, _slug = self.make(cta=CTA)
        self.post('boss', '/admin/cta-domains/example.com/remove')
        response = self.post(
            'writer', '/articles/%d/publish' % article_id, follow=True)
        self.assertIn('allowed domains', response.get_data(as_text=True))
        self.assertEqual(self.row(article_id)['status'], 'draft')

    def test_the_service_refuses_a_non_admin_too(self):
        with self.app.app_context():
            with self.assertRaises(ArticleError) as raised:
                domains.add_domain(self.user('writer'), 'evil.com')
            self.assertEqual(raised.exception.status, 403)


class ArticleApiTests(ArticlesWebCase):
    def call(self, method, url, user='writer', **kwargs):
        headers = {}
        if user is not None:
            headers['Authorization'] = 'Bearer ' + self.tokens[user]
        return getattr(self.app.test_client(), method)(
            url, headers=headers, **kwargs)

    def made(self, status='draft', **kwargs):
        return self.make(status, **kwargs)[0]

    def test_every_endpoint_needs_a_token(self):
        article_id = self.made()
        for method, url in (
                ('get', '/api/articles'), ('post', '/api/articles'),
                ('get', '/api/articles/%d' % article_id),
                ('put', '/api/articles/%d' % article_id),
                ('delete', '/api/articles/%d' % article_id),
                ('post', '/api/articles/%d/publish' % article_id),
                ('get', '/api/articles/%d/revisions' % article_id)):
            self.assertEqual(
                self.call(method, url, user=None).status_code, 401, url)

    def test_create_makes_a_draft(self):
        response = self.call('post', '/api/articles', json={
            'title': 'API article', 'body_md': '## Heading\n\nBody',
            'tags': ['One', 'two'], 'cover_gif_url': COVER, 'cta': CTA})
        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        self.assertEqual(set(data), ITEM_KEYS)
        self.assertEqual(data['status'], 'draft')
        self.assertEqual(data['slug'], 'api-article')
        self.assertEqual(data['tags'], ['one', 'two'])
        self.assertEqual(data['cta'], CTA)
        self.assertEqual(data['username'], 'writer')
        self.assertIn('<h2>Heading</h2>', data['body_html'])
        self.assertNotIn('cta_token', json.dumps(data))

    def test_a_link_off_the_list_is_a_400(self):
        response = self.call('post', '/api/articles', json={
            'title': 'Off list', 'body_md': 'Body',
            'cta': dict(CTA, url='https://not-on-the-list.example.net/x')})
        self.assertEqual(response.status_code, 400)
        self.assertIn('allowed domains', response.get_json()['error'])
        self.assertEqual(self.count(Article), 0)

    def test_a_bad_body_is_a_400(self):
        for kwargs in ({'json': {'body_md': 'No title'}},
                       {'json': {'title': 'T', 'bogus': 1}},
                       {'json': ['title']}, {'json': 'title'},
                       {'data': 'title=T'}, {}):
            response = self.call('post', '/api/articles', **kwargs)
            self.assertEqual(response.status_code, 400, kwargs)
            self.assertIn('error', response.get_json())
        self.assertEqual(self.count(Article), 0)

    def test_the_list_is_the_authors_own_and_paged(self):
        ids = [self.made(title='Article %d' % number) for number in range(3)]
        self.made(author='reader', title='Not mine')
        response = self.call('get', '/api/articles?per_page=2')
        data = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data['_meta']['total_items'], 3)
        self.assertEqual(data['_meta']['total_pages'], 2)
        self.assertEqual(len(data['items']), 2)
        self.assertIsNotNone(data['_links']['next'])
        self.assertIsNone(data['_links']['prev'])
        everything = self.call('get', '/api/articles').get_json()['items']
        self.assertEqual({item['id'] for item in everything}, set(ids))

    def test_the_list_can_be_filtered_by_status(self):
        self.made('draft')
        published = self.made('published', title='Out')
        items = self.call(
            'get', '/api/articles?status=published').get_json()['items']
        self.assertEqual([item['id'] for item in items], [published])
        self.assertEqual(self.call(
            'get', '/api/articles?status=bogus').status_code, 400)

    def test_get_is_for_the_author_only(self):
        article_id = self.made()
        mine = self.call('get', '/api/articles/%d' % article_id)
        self.assertEqual(mine.status_code, 200)
        self.assertEqual(mine.get_json()['id'], article_id)
        self.assertEqual(self.call(
            'get', '/api/articles/%d' % article_id, user='reader'
        ).status_code, 404)

    def test_an_unknown_or_oversize_id_is_a_404(self):
        for article_id in (999999, 0, 2 ** 63, 2 ** 70):
            for method, suffix in (('get', ''), ('put', ''), ('delete', ''),
                                   ('post', '/publish'),
                                   ('get', '/revisions')):
                response = self.call(
                    method, '/api/articles/%d%s' % (article_id, suffix),
                    json={})
                self.assertEqual(response.status_code, 404,
                                 (method, article_id, suffix))

    def test_put_changes_only_the_fields_sent(self):
        article_id = self.made(tags=['keep'])
        response = self.call('put', '/api/articles/%d' % article_id,
                             json={'body_md': 'Changed words.'})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['body_md'], 'Changed words.')
        self.assertEqual(data['title'], 'A fine article')
        self.assertEqual(data['tags'], ['keep'])
        patched = self.call('patch', '/api/articles/%d' % article_id,
                            json={'title': 'Patched'})
        self.assertEqual(patched.get_json()['title'], 'Patched')

    def test_put_can_remove_the_call_to_action_and_the_cover(self):
        article_id = self.made(cta=CTA, cover_gif_url=COVER)
        data = self.call('put', '/api/articles/%d' % article_id,
                         json={'cta': None, 'cover_gif_url': None}
                         ).get_json()
        self.assertIsNone(data['cta'])
        self.assertIsNone(data['cover_gif_url'])

    def test_put_refuses_an_unknown_field_and_a_bad_value(self):
        article_id = self.made()
        for body in ({'status': 'published'}, {'title': ''},
                     {'cta': {'label': 'Go', 'url': 'https://evil.net/'}}):
            response = self.call('put', '/api/articles/%d' % article_id,
                                 json=body)
            self.assertEqual(response.status_code, 400, body)
        self.assertEqual(self.row(article_id)['status'], 'draft')

    def test_put_can_change_the_slug_and_a_taken_slug_is_a_409(self):
        _first, taken = self.make(title='First one')
        article_id, old = self.make(title='Second one')
        refused = self.call('put', '/api/articles/%d' % article_id,
                            json={'title': 'Changed', 'slug': taken})
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(self.row(article_id)['title'], 'Second one')
        changed = self.call('put', '/api/articles/%d' % article_id,
                            json={'slug': 'A New Name'})
        self.assertEqual(changed.get_json()['slug'], 'a-new-name')
        with self.app.app_context():
            self.assertIsNotNone(db.session.get(ArticleSlug, old))

    def test_someone_elses_article_cannot_be_changed(self):
        article_id = self.made()
        for method, suffix, body in (
                ('put', '', {'title': 'Mine now'}), ('delete', '', None),
                ('post', '/publish', None), ('post', '/unpublish', None),
                ('post', '/unschedule', None),
                ('post', '/schedule', {'publish_at': future().isoformat()})):
            response = self.call(
                method, '/api/articles/%d%s' % (article_id, suffix),
                user='reader', json=body)
            self.assertEqual(response.status_code, 404, (method, suffix))
        self.assertEqual(self.row(article_id)['title'], 'A fine article')

    def test_delete_removes_a_draft_and_refuses_a_published_article(self):
        draft = self.made()
        self.assertEqual(self.call(
            'delete', '/api/articles/%d' % draft).status_code, 204)
        self.assertEqual(self.count(Article), 0)
        published = self.made('published')
        self.assertEqual(self.call(
            'delete', '/api/articles/%d' % published).status_code, 409)
        self.assertEqual(self.count(Article), 1)

    def test_publish_and_unpublish(self):
        article_id = self.made()
        url = '/api/articles/%d' % article_id
        published = self.call('post', url + '/publish')
        self.assertEqual(published.status_code, 200)
        self.assertEqual(published.get_json()['status'], 'published')
        self.assertIsNotNone(published.get_json()['companion_post_id'])
        self.assertEqual(self.call('post', url + '/publish').status_code, 409)
        unpublished = self.call('post', url + '/unpublish')
        self.assertEqual(unpublished.get_json()['status'], 'unpublished')
        self.assertEqual(
            self.call('post', url + '/unpublish').status_code, 409)
        again = self.call('post', url + '/publish')
        self.assertEqual(again.get_json()['status'], 'published')

    def test_an_empty_article_cannot_be_published(self):
        article_id = self.made(body='')
        self.assertEqual(self.call(
            'post', '/api/articles/%d/publish' % article_id
        ).status_code, 400)

    def test_schedule_and_unschedule(self):
        article_id = self.made()
        url = '/api/articles/%d' % article_id
        when = future(3).replace(microsecond=0)
        scheduled = self.call('post', url + '/schedule', json={
            'publish_at': when.isoformat() + 'Z'})
        self.assertEqual(scheduled.status_code, 200)
        data = scheduled.get_json()
        self.assertEqual(data['status'], 'scheduled')
        self.assertEqual(data['scheduled_for'], when.isoformat() + 'Z')
        self.assertEqual(self.call('post', url + '/schedule', json={
            'publish_at': when.isoformat()}).status_code, 409)
        back = self.call('post', url + '/unschedule')
        self.assertEqual(back.get_json()['status'], 'draft')
        self.assertIsNone(back.get_json()['scheduled_for'])

    def test_schedule_refuses_a_past_or_missing_time(self):
        article_id = self.made()
        url = '/api/articles/%d/schedule' % article_id
        past = (utcnow() - timedelta(hours=1)).isoformat()
        for body in ({'publish_at': past}, {'publish_at': 'tomorrow'},
                     {'publish_at': 5}, {}, {'other': 'x'}):
            self.assertEqual(
                self.call('post', url, json=body).status_code, 400, body)
        self.assertEqual(
            self.call('post', url, data='publish_at=x').status_code, 400)
        self.assertEqual(self.row(article_id)['status'], 'draft')

    def test_revisions_are_listed_newest_first(self):
        article_id = self.made('published', title='First title')
        url = '/api/articles/%d' % article_id
        self.call('put', url, json={'title': 'Second title'})
        response = self.call('get', url + '/revisions')
        self.assertEqual(response.status_code, 200)
        items = response.get_json()['items']
        self.assertEqual([item['number'] for item in items], [2, 1])
        self.assertEqual([item['title'] for item in items],
                         ['Second title', 'First title'])
        draft = self.made(title='A draft')
        self.assertEqual(self.call(
            'get', '/api/articles/%d/revisions' % draft
        ).get_json()['items'], [])



def nth_sunday(year, month, number):
    """The `number`-th Sunday of `month`, at midnight."""
    first = datetime(year, month, 1)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (number - 1))


def upcoming(make):
    """The first of `make(year)` that is more than two days away."""
    now = utcnow()
    for year in range(now.year, now.year + 3):
        moment = make(year)
        if moment > now + timedelta(days=2):
            return moment


def form_value(moment):
    return moment.strftime('%Y-%m-%dT%H:%M')


class SurrogateApiTests(ArticlesWebCase):
    """A JSON body can carry a lone surrogate, which no database driver can
    store: it is a 400, not a 500."""

    def send(self, method, url, body):
        return getattr(self.app.test_client(), method)(
            url, data=json.dumps(body), content_type='application/json',
            headers={'Authorization': 'Bearer ' + self.tokens['writer']})

    def bad_fields(self):
        link = CTA['url']
        yield 'title', {'title': 'a\ud800b'}
        yield 'body', {'body_md': 'a\udfffb'}
        yield 'a tag in a list', {'tags': ['fine', 'a\ud800']}
        yield 'tags in a string', {'tags': 'one \ud800'}
        yield 'cta heading', {'cta': dict(CTA, heading='a\ud800')}
        yield 'cta text', {'cta': dict(CTA, text='\udbffa')}
        yield 'cta label', {'cta': dict(CTA, label='G\udc00o')}
        yield 'cta url', {'cta': dict(CTA, url=link + '/\ud800')}

    def test_create_refuses_a_lone_surrogate(self):
        for name, fields in self.bad_fields():
            body = dict({'title': 'Fine', 'body_md': 'Fine'}, **fields)
            response = self.send('post', '/api/articles', body)
            self.assertEqual(response.status_code, 400, name)
            self.assertIn('error', response.get_json(), name)
        self.assertEqual(self.count(Article), 0)

    def test_update_refuses_a_lone_surrogate_and_keeps_the_article(self):
        article_id = self.make(tags=['keep'], cta=CTA)[0]
        for name, fields in self.bad_fields():
            response = self.send(
                'put', '/api/articles/%d' % article_id, fields)
            self.assertEqual(response.status_code, 400, name)
        row = self.row(article_id)
        self.assertEqual(row['title'], 'A fine article')
        self.assertEqual(row['body_md'], 'Some **bold** words.')
        with self.app.app_context():
            article = db.session.get(Article, article_id)
            self.assertEqual(service.tag_names_of(article), ['keep'])
            self.assertEqual(service.current_cta(article), CTA)

    def test_the_answer_names_the_problem(self):
        response = self.send('post', '/api/articles',
                             {'title': 'a\ud800b', 'body_md': 'Fine'})
        self.assertIn('surrogate', response.get_json()['error'])

    def test_a_surrogate_pair_is_one_character_and_is_accepted(self):
        emoji = '\U0001F600'
        response = self.send('post', '/api/articles', {
            'title': 'Grin ' + emoji, 'body_md': 'Body ' + emoji,
            'tags': ['fine']})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()['title'], 'Grin ' + emoji)


class StatementTests(ArticlesWebCase):
    def statements_of(self, run):
        """The SQL statements `run()` sends to the database."""
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        with self.app.app_context():
            engine = db.engine
        sa.event.listen(engine, 'before_cursor_execute', record)
        try:
            run()
        finally:
            sa.event.remove(engine, 'before_cursor_execute', record)
        return statements

    def test_the_sitemap_reads_three_columns_and_no_article_text(self):
        self.make('published', title='In the sitemap', body='x' * 5000)
        statements = self.statements_of(
            lambda: self.get(None, '/sitemap.xml'))
        articles = [statement for statement in statements
                    if re.search(r'\bFROM article\b', statement)]
        self.assertEqual(len(articles), 1)
        for column in ('slug', 'updated_at', 'published_at'):
            self.assertIn('article.' + column, articles[0])
        self.assertNotIn('body_md', articles[0])
        self.assertFalse([statement for statement in statements
                          if 'body_md' in statement])

    def test_the_sitemap_still_lists_what_it_selects(self):
        _id, slug = self.make('published', title='In the sitemap')
        response = self.get(None, '/sitemap.xml')
        root = ET.fromstring(response.get_data())
        self.assertEqual(
            [node.text for node in root.findall('s:url/s:loc', SITEMAP_NS)],
            ['%s/a/%s' % (BASE, slug)])

    def test_a_timeline_asks_for_its_articles_in_one_query(self):
        def card_queries():
            statements = self.statements_of(
                lambda: self.page('reader', '/explore'))
            return [statement for statement in statements
                    if re.search(r'SELECT article\.id, article\.slug\s+FROM '
                                 r'article\b', statement)]

        with self.app.app_context():
            db.session.add(
                Post(body='Just a post', user_id=self.ids['writer']))
            db.session.commit()
        self.assertEqual(card_queries(), [])
        self.make('published', title='Card 0')
        self.assertEqual(len(card_queries()), 1)
        for number in range(1, 6):
            self.make('published', title='Card %d' % number)
        queries = card_queries()
        self.assertEqual(len(queries), 1)
        self.assertNotIn('body_md', queries[0])
        page = self.page('reader', '/explore')
        links = [name for name in testids(page)
                 if name.startswith('article-link-')]
        self.assertEqual(len(links), 6)

    def card_html(self, article_id):
        """The article badge of the companion post of `article_id` rendered
        without the page having loaded the cards of its posts."""
        with self.app.test_request_context('/'):
            post = db.session.get(Post, self.row(article_id)['companion'])
            return render_template_string(
                "{% include 'post/badges/_article.html' %}", post=post)

    def test_a_post_the_page_did_not_list_still_gets_its_card(self):
        article_id, slug = self.make('published')
        html = self.card_html(article_id)
        self.assertIn('data-testid="article-link-%d"' % article_id, html)
        self.assertIn('href="/a/%s"' % slug, html)

    def test_the_post_of_an_unpublished_article_gets_no_card(self):
        article_id, _slug = self.make('unpublished')
        self.assertEqual(self.card_html(article_id).strip(), '')


class CacheHeaderTests(ArticlesWebCase):
    SHARED = 'public, max-age=300'

    def test_the_authors_preview_of_a_draft_is_private_and_not_indexed(self):
        for status in ('draft', 'scheduled', 'unpublished'):
            _id, slug = self.make(status, title='Is ' + status)
            response = self.get('writer', '/a/' + slug)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['Cache-Control'],
                             'private, no-store', status)
            self.assertEqual(response.headers['X-Robots-Tag'], 'noindex')
            self.assertEqual(
                robots_of(response.get_data(as_text=True)), 'noindex')
            self.assertNotIn('ETag', response.headers)

    def test_a_published_article_held_by_moderators_is_not_indexed(self):
        article_id, slug = self.make('published')
        self.hide(article_id)
        response = self.get('writer', '/a/' + slug)
        self.assertEqual(response.status_code, 200)
        page = response.get_data(as_text=True)
        self.assertIn('data-testid="article-banner"', page)
        self.assertEqual(robots_of(page), 'noindex')
        self.assertEqual(response.headers['Cache-Control'],
                         'private, no-store')
        self.assertEqual(response.headers['X-Robots-Tag'], 'noindex')

    def test_the_meta_tag_follows_the_banner_not_the_status(self):
        _id, slug = self.make('published')
        response = self.get('writer', '/a/' + slug)
        page = response.get_data(as_text=True)
        self.assertNotIn('article-banner', testids(page))
        self.assertIsNone(meta_content(page, name='robots'))
        self.assertNotIn('X-Robots-Tag', response.headers)

    def test_a_public_page_can_be_cached_and_revalidated(self):
        _id, slug = self.make('published')
        response = self.get(None, '/a/' + slug)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], self.SHARED)
        self.assertNotIn('X-Robots-Tag', response.headers)
        self.assertIsNone(meta_content(
            response.get_data(as_text=True), name='robots'))
        etag = response.headers['ETag']
        again = self.get(None, '/a/' + slug,
                         headers={'If-None-Match': etag})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.get_data(), b'')
        self.assertEqual(again.headers['ETag'], etag)
        other = self.get(None, '/a/' + slug,
                         headers={'If-None-Match': '"something-else"'})
        self.assertEqual(other.status_code, 200)

    def test_an_edit_changes_the_etag(self):
        article_id, slug = self.make('published')
        before = self.get(None, '/a/' + slug).headers['ETag']
        with self.app.app_context():
            service.update_article(
                self.user('writer'), db.session.get(Article, article_id),
                body_md='Different words.')
        response = self.get(None, '/a/' + slug,
                            headers={'If-None-Match': before})
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers['ETag'], before)

    def test_a_signed_in_reader_gets_a_page_only_their_browser_keeps(self):
        _id, slug = self.make('published')
        for viewer in ('reader', 'writer'):
            response = self.get(viewer, '/a/' + slug)
            self.assertEqual(response.headers['Cache-Control'],
                             'private, no-cache', viewer)
            self.assertIn('ETag', response.headers)

    def test_the_sitemap_can_be_cached_and_revalidated(self):
        self.make('published')
        response = self.get(None, '/sitemap.xml')
        self.assertEqual(response.headers['Cache-Control'], self.SHARED)
        again = self.get(None, '/sitemap.xml',
                         headers={'If-None-Match': response.headers['ETag']})
        self.assertEqual(again.status_code, 304)
        self.make('published', title='Another one')
        changed = self.get(None, '/sitemap.xml',
                           headers={'If-None-Match': response.headers['ETag']})
        self.assertEqual(changed.status_code, 200)

    def test_the_feed_can_be_cached_and_revalidated(self):
        self.make('published')
        url = '/authors/writer/rss.xml'
        response = self.get(None, url)
        self.assertEqual(response.headers['Cache-Control'], self.SHARED)
        again = self.get(None, url,
                         headers={'If-None-Match': response.headers['ETag']})
        self.assertEqual(again.status_code, 304)

    def test_the_translated_page_and_feed_vary_on_the_language(self):
        _id, slug = self.make('published')
        for url in ('/a/' + slug, '/authors/writer/rss.xml'):
            response = self.get(None, url, headers={'Accept-Language': 'es'})
            self.assertEqual(response.status_code, 200, url)
            self.assertIn('Accept-Language', response.vary, url)
            again = self.get(None, url, headers={
                'Accept-Language': 'es',
                'If-None-Match': response.headers['ETag']})
            self.assertEqual(again.status_code, 304, url)
            self.assertIn('Accept-Language', again.vary, url)

    def test_the_page_of_a_signed_in_reader_varies_on_the_language_too(self):
        _id, slug = self.make('published')
        response = self.get('reader', '/a/' + slug)
        self.assertIn('Accept-Language', response.vary)

    def test_the_sitemap_has_no_translated_text_and_does_not_vary(self):
        self.make('published')
        response = self.get(None, '/sitemap.xml')
        self.assertNotIn('Accept-Language', response.vary)

    def flashed_client(self, message):
        """An anonymous client whose session holds `message` as a flash that
        no page has shown yet."""
        client = self.app.test_client()
        with client.session_transaction() as session:
            session['_flashes'] = [('message', message)]
        return client

    def test_a_page_that_shows_a_flash_is_not_cached_publicly(self):
        _id, slug = self.make('published')
        client = self.flashed_client('Pending note for this visitor')
        response = client.get('/a/' + slug)
        self.assertEqual(response.status_code, 200)
        self.assertIn('Pending note for this visitor',
                      response.get_data(as_text=True))
        self.assertEqual(response.headers['Cache-Control'],
                         'private, no-store')
        self.assertNotIn('ETag', response.headers)
        self.assertNotIn('X-Robots-Tag', response.headers)

    def test_the_page_is_public_again_once_the_flash_was_shown(self):
        _id, slug = self.make('published')
        client = self.flashed_client('Pending note for this visitor')
        client.get('/a/' + slug)
        response = client.get('/a/' + slug)
        self.assertNotIn('Pending note for this visitor',
                         response.get_data(as_text=True))
        self.assertEqual(response.headers['Cache-Control'], self.SHARED)
        self.assertIn('ETag', response.headers)


class RobotsHelperTests(unittest.TestCase):
    def test_the_tag_is_read_whatever_its_formatting(self):
        for tag in ('<meta name="robots" content="noindex">',
                    '<meta content="noindex" name="robots"/>',
                    "<meta  name='robots'  content='noindex' />"):
            self.assertEqual(
                robots_of('<head>%s</head>' % tag), 'noindex', tag)

    def test_a_page_without_the_tag_fails_instead_of_giving_none(self):
        with self.assertRaises(AssertionError):
            robots_of('<head><meta name="description" content="x"></head>')
        self.assertIsNone(meta_content(
            '<head><meta name="description" content="x"></head>',
            name='robots'))


class ScheduleZoneTests(ArticlesWebCase):
    ZONE = 'America/New_York'

    def setUp(self):
        super().setUp()
        with self.app.app_context():
            self.user('writer').timezone = self.ZONE
            db.session.commit()

    def schedule(self, article_id, moment, follow=True):
        return self.post(
            'writer', '/articles/%d/schedule' % article_id,
            {'publish_at': form_value(moment)}, follow=follow)

    def test_the_field_is_labelled_with_the_zone_name(self):
        article_id, _slug = self.make()
        page = self.page('writer', '/articles/%d/edit' % article_id)
        self.assertIn('Publish at (America/New_York)', page)
        self.assertNotIn('Publish at (UTC)', page)

    def test_an_author_without_a_zone_is_asked_in_utc(self):
        article_id, _slug = self.make(author='reader')
        page = self.page('reader', '/articles/%d/edit' % article_id)
        self.assertIn('Publish at (UTC)', page)

    def test_the_time_typed_is_read_in_the_authors_zone(self):
        moment = upcoming(lambda year: datetime(year, 1, 15, 12, 0))
        article_id, _slug = self.make()
        page = self.schedule(article_id, moment).get_data(as_text=True)
        self.assertIn('Article scheduled.', page)
        self.assertEqual(self.row(article_id)['scheduled_for'],
                         moment + timedelta(hours=5))
        self.assertEqual(
            text_of(page, 'article-scheduled'),
            'Goes out %s UTC-05:00' % moment.strftime('%Y-%m-%d %H:%M'))

    def test_the_list_shows_times_in_that_zone(self):
        moment = upcoming(lambda year: datetime(year, 7, 15, 12, 0))
        article_id, _slug = self.make()
        self.schedule(article_id, moment)
        stamp = moment.strftime('%Y-%m-%d %H:%M')
        self.assertEqual(self.row(article_id)['scheduled_for'],
                         moment + timedelta(hours=4))
        listing = self.page('writer', '/articles')
        self.assertEqual(text_of(listing, 'article-scheduled-%d' % article_id),
                         'Goes out %s UTC-04:00' % stamp)
        self.assertRegex(
            text_of(listing, 'article-updated-%d' % article_id),
            r'^Updated \d{4}-\d\d-\d\d \d\d:\d\d UTC[+-]\d\d:\d\d$')

    def test_a_utc_author_sees_the_utc_offset(self):
        article_id, _slug = self.make(author='reader')
        page = self.page('reader', '/articles/%d/edit' % article_id)
        self.assertRegex(text_of(page, 'article-updated'),
                         r'^Updated \d{4}-\d\d-\d\d \d\d:\d\d UTC\+00:00$')

    def test_a_time_the_clocks_skip_is_a_400_that_says_so(self):
        moment = upcoming(lambda year: nth_sunday(year, 3, 2).replace(
            hour=2, minute=30))
        article_id, _slug = self.make()
        page = self.schedule(article_id, moment).get_data(as_text=True)
        self.assertIn('does not exist in America/New_York', page)
        self.assertIn(moment.strftime('%Y-%m-%d %H:%M'), page)
        self.assertEqual(self.row(article_id)['status'], 'draft')
        self.assertIsNone(self.row(article_id)['scheduled_for'])

    def test_the_minute_after_the_gap_is_accepted(self):
        moment = upcoming(lambda year: nth_sunday(year, 3, 2).replace(
            hour=3, minute=0))
        article_id, _slug = self.make()
        self.schedule(article_id, moment)
        self.assertEqual(self.row(article_id)['scheduled_for'],
                         moment + timedelta(hours=4))

    def test_a_time_shown_twice_is_the_first_one(self):
        moment = upcoming(lambda year: nth_sunday(year, 11, 1).replace(
            hour=1, minute=30))
        article_id, _slug = self.make()
        page = self.schedule(article_id, moment).get_data(as_text=True)
        self.assertEqual(self.row(article_id)['scheduled_for'],
                         moment + timedelta(hours=4))
        self.assertIn('UTC-04:00', text_of(page, 'article-scheduled'))

    def test_a_time_already_past_in_the_zone_is_refused(self):
        article_id, _slug = self.make()
        past = utcnow() - timedelta(days=1)
        page = self.schedule(article_id, past).get_data(as_text=True)
        self.assertIn('Pick a time in the future.', page)
        self.assertEqual(self.row(article_id)['status'], 'draft')

    def test_a_date_at_the_edge_of_the_calendar_is_a_400_not_a_500(self):
        article_id, _slug = self.make()
        for value in ('0001-01-01T00:00', '9999-12-31T23:59'):
            response = self.post(
                'writer', '/articles/%d/schedule' % article_id,
                {'publish_at': value}, follow=True)
            self.assertEqual(response.status_code, 200, value)
            self.assertEqual(self.row(article_id)['status'], 'draft')

    def test_the_api_keeps_reading_a_time_without_an_offset_as_utc(self):
        article_id, _slug = self.make()
        when = future(3).replace(microsecond=0)
        response = self.app.test_client().post(
            '/api/articles/%d/schedule' % article_id,
            json={'publish_at': when.isoformat()},
            headers={'Authorization': 'Bearer ' + self.tokens['writer']})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.row(article_id)['scheduled_for'], when)


class DuplicateSubmitTests(ArticlesWebCase):
    FIELDS = {'title': 'Sent twice', 'body_md': 'The same words.',
              'tags': '', 'gif_url': '', 'cta_heading': '', 'cta_text': '',
              'cta_label': '', 'cta_url': ''}

    def test_a_form_sent_twice_saves_one_draft(self):
        first = self.post('writer', '/articles/new', self.FIELDS)
        second = self.post('writer', '/articles/new', self.FIELDS)
        self.assertEqual(self.count(Article), 1)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(path_of(first), path_of(second))
        with self.app.app_context():
            article = db.session.scalar(sa.select(Article))
            self.assertEqual(path_of(second),
                             '/articles/%d/edit' % article.id)

    def test_a_different_title_or_text_is_a_new_draft(self):
        self.post('writer', '/articles/new', self.FIELDS)
        self.post('writer', '/articles/new',
                  dict(self.FIELDS, title='Another title'))
        self.post('writer', '/articles/new',
                  dict(self.FIELDS, body_md='Other words.'))
        self.assertEqual(self.count(Article), 3)

    def test_different_tags_are_a_new_draft_that_keeps_them(self):
        self.post('writer', '/articles/new', dict(self.FIELDS, tags='one'))
        second = self.post('writer', '/articles/new',
                           dict(self.FIELDS, tags='one, two'))
        self.assertEqual(self.count(Article), 2)
        with self.app.app_context():
            newest = db.session.scalar(
                sa.select(Article).order_by(Article.id.desc()))
            self.assertEqual(path_of(second),
                             '/articles/%d/edit' % newest.id)
            self.assertEqual(service.tag_names_of(newest), ['one', 'two'])

    def test_the_same_tags_in_another_order_are_still_a_duplicate(self):
        self.post('writer', '/articles/new',
                  dict(self.FIELDS, tags='one, two'))
        self.post('writer', '/articles/new',
                  dict(self.FIELDS, tags='#Two one'))
        self.assertEqual(self.count(Article), 1)

    def test_a_different_cover_is_a_new_draft_that_keeps_it(self):
        self.post('writer', '/articles/new', self.FIELDS)
        self.post('writer', '/articles/new',
                  dict(self.FIELDS, gif_url=COVER))
        self.assertEqual(self.count(Article), 2)
        with self.app.app_context():
            newest = db.session.scalar(
                sa.select(Article).order_by(Article.id.desc()))
            self.assertEqual(newest.cover_gif_url, COVER)

    def test_the_same_cover_twice_is_one_draft(self):
        fields = dict(self.FIELDS, gif_url=COVER)
        self.post('writer', '/articles/new', fields)
        self.post('writer', '/articles/new', fields)
        self.assertEqual(self.count(Article), 1)

    def test_a_different_call_to_action_is_a_new_draft_that_keeps_it(self):
        cta = {'cta_heading': 'Try it', 'cta_text': 'A good offer',
               'cta_label': 'Go', 'cta_url': 'https://shop.example.com/a'}
        self.post('writer', '/articles/new', self.FIELDS)
        self.post('writer', '/articles/new', dict(self.FIELDS, **cta))
        self.assertEqual(self.count(Article), 2)
        self.post('writer', '/articles/new',
                  dict(self.FIELDS, **dict(cta, cta_label='Buy')))
        self.assertEqual(self.count(Article), 3)
        with self.app.app_context():
            newest = db.session.scalar(
                sa.select(Article).order_by(Article.id.desc()))
            self.assertEqual(newest.cta_label, 'Buy')
            self.assertEqual(newest.cta_url, cta['cta_url'])

    def test_the_same_call_to_action_twice_is_one_draft(self):
        fields = dict(self.FIELDS, cta_label='Go', cta_heading='Try it',
                      cta_url='https://shop.example.com/a')
        self.post('writer', '/articles/new', fields)
        self.post('writer', '/articles/new', fields)
        self.assertEqual(self.count(Article), 1)

    def test_a_link_off_the_list_is_refused_even_after_a_plain_draft(self):
        self.post('writer', '/articles/new', self.FIELDS)
        response = self.post('writer', '/articles/new', dict(
            self.FIELDS, cta_label='Go', cta_url='https://evil.example.org/'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('allowed domains', response.get_data(as_text=True))
        self.assertEqual(self.count(Article), 1)

    def test_another_author_with_the_same_text_has_their_own_draft(self):
        self.post('writer', '/articles/new', self.FIELDS)
        self.post('reader', '/articles/new', self.FIELDS)
        self.assertEqual(self.count(Article), 2)
        self.assertEqual(
            self.count(Article, Article.author_id == self.ids['reader']), 1)

    def test_the_same_text_after_ten_seconds_is_a_new_draft(self):
        self.post('writer', '/articles/new', self.FIELDS)
        with self.app.app_context():
            article = db.session.scalar(sa.select(Article))
            article.created_at = utcnow() - timedelta(seconds=11)
            db.session.commit()
        self.post('writer', '/articles/new', self.FIELDS)
        self.assertEqual(self.count(Article), 2)

    def test_a_draft_that_moved_on_is_not_taken_for_the_new_one(self):
        article_id, _slug = self.make(
            title=self.FIELDS['title'], body=self.FIELDS['body_md'])
        self.post('writer', '/articles/%d/publish' % article_id)
        self.post('writer', '/articles/new', self.FIELDS)
        self.assertEqual(self.count(Article), 2)

    def test_text_the_service_refuses_is_still_refused(self):
        response = self.post('writer', '/articles/new',
                             dict(self.FIELDS, title='a\x00b'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('NUL character', response.get_data(as_text=True))
        self.assertEqual(self.count(Article), 0)

    def test_the_form_turns_its_button_off_once_sent(self):
        page = self.page('writer', '/articles/new')
        form = tag_of(page, 'article-form')
        self.assertIn('data-submit-once', form)
        self.assertIn('src="/static/submit_once.js"', page)
        script = self.get(None, '/static/submit_once.js')
        self.assertEqual(script.status_code, 200)
        self.assertIn(b'disabled = true', script.get_data())
        script.close()


class CsrfTests(ArticlesWebCase):
    """Every form of the articles pages carries a token and refuses a post
    without one, the way the like button does: the editors show the form
    again with a message, the buttons go back to their page with one."""
    config = CsrfConfig
    SAVE_FAILED = 'The form could not be saved. Please try again.'
    BUTTON_FAILED = 'Your request could not be completed. Please try again.'
    FIELDS = {'title': 'Hello world', 'body_md': 'Body text', 'tags': '',
              'gif_url': '', 'cta_heading': '', 'cta_text': '',
              'cta_label': '', 'cta_url': '', 'slug': ''}

    def client_of(self, username):
        if username not in self.clients:
            client = self.app.test_client()
            html = client.get('/auth/login').get_data(as_text=True)
            response = client.post('/auth/login', data={
                'username': username, 'password': 'cat',
                'csrf_token': token_of(html)})
            self.assertEqual(response.status_code, 302)
            self.clients[username] = client
        return self.clients[username]

    def test_the_new_article_form_needs_its_token(self):
        response = self.post('writer', '/articles/new', self.FIELDS)
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.SAVE_FAILED, response.get_data(as_text=True))
        self.assertEqual(self.count(Article), 0)
        html = self.page('writer', '/articles/new')
        response = self.post('writer', '/articles/new', dict(
            self.FIELDS, csrf_token=token_of(form_of(html, '/articles/new'))))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(Article), 1)

    def test_the_editor_needs_its_token(self):
        article_id, _slug = self.make()
        url = '/articles/%d/edit' % article_id
        response = self.post('writer', url, dict(
            self.FIELDS, title='Changed'))
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.SAVE_FAILED, response.get_data(as_text=True))
        self.assertEqual(self.row(article_id)['title'], 'A fine article')
        html = self.page('writer', url)
        response = self.post('writer', url, dict(
            self.FIELDS, title='Changed',
            csrf_token=token_of(form_of(html, url))))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.row(article_id)['title'], 'Changed')

    def press(self, article_id, action, status, expected, data=None):
        """Post the button `action` of an article that is `status` without
        its token, then with the one the page carries."""
        url = '/articles/%d/%s' % (article_id, action)
        response = self.post('writer', url, data, follow=True)
        self.assertIn(self.BUTTON_FAILED, response.get_data(as_text=True),
                      action)
        self.assertEqual(self.row(article_id)['status'], status, action)
        html = self.page('writer', '/articles/%d/edit' % article_id)
        response = self.post('writer', url, dict(
            data or {}, csrf_token=token_of(form_of(html, url))))
        self.assertEqual(response.status_code, 302, action)
        self.assertEqual(self.row(article_id)['status'], expected, action)

    def test_the_state_buttons_need_their_token(self):
        when = form_value(future(3))
        draft, _slug = self.make()
        self.press(draft, 'schedule', 'draft', 'scheduled',
                   {'publish_at': when})
        self.press(draft, 'draft', 'scheduled', 'draft')
        self.press(draft, 'publish', 'draft', 'published')
        self.press(draft, 'unpublish', 'published', 'unpublished')

    def test_delete_needs_its_token_even_with_the_confirmation(self):
        article_id, _slug = self.make()
        url = '/articles/%d/delete' % article_id
        response = self.post('writer', url, {'confirm': 'yes'}, follow=True)
        self.assertIn(self.BUTTON_FAILED, response.get_data(as_text=True))
        self.assertEqual(self.count(Article), 1)
        html = self.page('writer', url)
        form = form_of(html, url)
        self.assertIn('name="confirm"', form)
        response = self.post('writer', url, {
            'confirm': 'yes', 'csrf_token': token_of(form)})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(Article), 0)

    def test_the_domain_forms_need_their_token(self):
        response = self.post('boss', '/admin/cta-domains',
                             {'domain': 'shop.example.org'})
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.SAVE_FAILED, response.get_data(as_text=True))
        self.assertEqual(self.count(CtaDomain), 1)
        html = self.page('boss', '/admin/cta-domains')
        response = self.post('boss', '/admin/cta-domains', {
            'domain': 'shop.example.org',
            'csrf_token': token_of(form_of(html, '/admin/cta-domains'))})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(CtaDomain), 2)

        remove = '/admin/cta-domains/shop.example.org/remove'
        response = self.post('boss', remove, follow=True)
        self.assertIn(self.BUTTON_FAILED, response.get_data(as_text=True))
        self.assertEqual(self.count(CtaDomain), 2)
        html = self.page('boss', '/admin/cta-domains')
        response = self.post('boss', remove, {
            'csrf_token': token_of(form_of(html, remove))})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.count(CtaDomain), 1)


class HostileInputTests(ArticlesWebCase):
    def test_markup_in_the_text_stays_inside_the_head_tags(self):
        title = 'Say "hi" <!-- & <i>x</i> ]]> end'
        body = ('Quote " and \' with <!-- and ]]> & <script>alert(1)'
                '</script>\u2028line')
        _id, slug = self.make('published', title=title, body=body)
        page = self.page(None, '/a/' + slug)
        self.assertEqual(
            meta_content(page, property='og:title'), title)
        description = meta_content(page, name='description')
        self.assertIn('Quote " and \' with <!-- and ]]> & ', description)
        self.assertEqual(
            meta_content(page, property='og:description'), description)
        self.assertEqual(
            meta_content(page, property='og:url'), '%s/a/%s' % (BASE, slug))
        outside = page.replace(json_ld_of(page), '')
        self.assertNotIn('<!-- and', outside)
        self.assertNotIn('<i>x</i>', outside)
        self.assertNotIn('<script>alert(1)', outside)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', page)

    def test_the_json_ld_survives_comment_and_line_separator_text(self):
        title = 'Look <!-- here </script> ]]> & "there"'
        body = 'First\u2028second\u2029third <!-- and </script> done'
        _id, slug = self.make('published', title=title, body=body)
        block = json_ld_of(self.page(None, '/a/' + slug))
        for text in ('<!--', '</', '\u2028', '\u2029'):
            self.assertNotIn(text, block, repr(text))
        data = json.loads(block)
        self.assertEqual(data['headline'], title)
        self.assertEqual(data['description'],
                         'First second third <!-- and </script> done')

    def test_a_script_a_javascript_link_and_a_foreign_image_are_inert(self):
        body = '\n\n'.join((
            '<script>alert(1)</script>',
            '[click](javascript:alert(2)) [data](data:text/html;base64,AAAA) '
            '[fine](https://example.com/x)',
            '![tracker](https://evil.example.net/pixel.png)',
            '![fun](%s)' % COVER))
        _id, slug = self.make('published', body=body)
        page = self.page(None, '/a/' + slug)
        outside = page.replace(json_ld_of(page), '')
        self.assertNotIn('<script>alert(1)', outside)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', page)
        self.assertNotIn('href="javascript:', page)
        self.assertNotIn('href="data:', page)
        self.assertIn('<a href="https://example.com/x" '
                      'rel="nofollow ugc noopener">fine</a>', page)
        self.assertNotIn('evil.example.net', page)
        self.assertIn('tracker', page)
        self.assertIn('<img src="%s" alt="fun"' % COVER, page)

    def test_the_feed_and_the_sitemap_escape_xml_markup(self):
        title = 'Fish & chips <b>x</b> ]]> end'
        body = 'Salt & <vinegar> ]]> too'
        _id, slug = self.make('published', title=title, body=body,
                              tags=['fish'])
        feed = self.get(None, '/authors/writer/rss.xml').get_data()
        item = ET.fromstring(feed).find('channel/item')
        self.assertEqual(item.find('title').text, title)
        self.assertIn('Salt & <vinegar> ]]> too',
                      item.find('description').text)
        for raw in (b'<b>x</b>', b'<vinegar>', b']]>'):
            self.assertNotIn(raw, feed)
        sitemap = self.get(None, '/sitemap.xml').get_data()
        locations = ET.fromstring(sitemap).findall('s:url/s:loc', SITEMAP_NS)
        self.assertEqual([node.text for node in locations],
                         ['%s/a/%s' % (BASE, slug)])
        self.assertRegex(slug, r'^[a-z0-9-]+$')
        for raw in (b'<b>', b'<vinegar>', b']]>'):
            self.assertNotIn(raw, sitemap)

    def test_the_old_slug_of_an_unpublished_article_is_a_404(self):
        article_id, first = self.make('published')
        with self.app.app_context():
            service.set_slug(self.user('writer'),
                             db.session.get(Article, article_id), 'renamed')
        self.post('writer', '/articles/%d/unpublish' % article_id)
        for viewer in (None, 'reader', 'mod'):
            for slug in (first, 'renamed'):
                response = self.get(viewer, '/a/' + slug)
                self.assertEqual(response.status_code, 404, (viewer, slug))
                self.assertNotIn('Location', response.headers)

    def test_the_old_slug_of_an_article_with_a_hidden_post_is_a_404(self):
        article_id, first = self.make('published')
        with self.app.app_context():
            service.set_slug(self.user('writer'),
                             db.session.get(Article, article_id), 'renamed')
        self.hide(article_id)
        for viewer in (None, 'reader', 'mod'):
            for slug in (first, 'renamed'):
                response = self.get(viewer, '/a/' + slug)
                self.assertEqual(response.status_code, 404, (viewer, slug))
                self.assertNotIn('Location', response.headers)


if __name__ == '__main__':
    unittest.main(verbosity=2)
