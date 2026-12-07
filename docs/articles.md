# Articles: pages and API

The services are in `app/articles/` and are described in their docstrings (`service.py` has the moves between draft, scheduled, published and unpublished, and the companion post that carries a published article through moderation). This page covers the web pages and the API on top of them.

## Author pages (sign-in required)

| Path | What it does |
| --- | --- |
| `GET /articles` | The author's own articles, newest change first, each with its status and its updated date. An admin also sees a link to the domains page. |
| `GET`, `POST /articles/new` | The editor for a new article. Saving makes a draft and opens `/articles/<id>/edit`. A form sent twice (a double click) saves one draft: the same author sending the same title, text, tags, cover GIF and call to action within 10 seconds gets the draft that already exists. A form that differs in any of those fields is a new draft, and its call to action is checked like any other. The form also turns its button off once it is sent (`static/submit_once.js`). |
| `GET`, `POST /articles/<id>/edit` | The editor: title, Markdown body, tags, a cover GIF from the GIF picker, the call to action (heading, text, button label and link) and the address (slug). A blank slug keeps the current one; a new one is checked before anything is saved, and the old one keeps redirecting. |
| `POST /articles/<id>/schedule`, `draft`, `publish`, `unpublish` | The state buttons. `schedule` takes `publish_at` (a `datetime-local` value, read in the author's time zone, see below), `draft` is the move from scheduled back to draft. A move the article cannot make (409), a text with nothing in it (400) and a blocked author (403) are flashed on the editor; an article of someone else is a 404. |
| `GET`, `POST /articles/<id>/delete` | Deleting is never one click. The editor's Delete link opens a page that says the delete is for good, and only the POST of that page (it carries `confirm=yes` and the CSRF token) deletes the draft or unpublished article. A POST without the confirmation deletes nothing and says so on the editor. The GET of an article that cannot be deleted goes back to the editor with the reason. |
| `GET /articles/<id>/revisions` | The versions that were live, newest first. A draft has none. |

The times on these pages are in the author's own time zone (`User.effective_timezone()`: the zone they chose, else the first zone of their country, else UTC), each with its offset from UTC, for example `2027-07-15 12:00 UTC-04:00`. The schedule field is labelled with the zone name, for example `Publish at (America/New_York)`. A time that the clocks skip when they go forward is a 400 that names the problem (`... does not exist in America/New_York ...`); a time they show twice when they go back is read as the first of the two. The API is not affected: its `publish_at` carries its own offset and a time without one is UTC.

## Public pages (no sign-in)

| Path | What it does |
| --- | --- |
| `GET /a/<slug>` | The article. The head has the title, the description, the canonical address (built on `PUBLIC_BASE_URL`), the Open Graph tags and the JSON-LD `Article` (`</` is escaped). It shows the call to action only while its domain is still on the allow-list, and a Report link to the companion post. An old slug answers a 301 to the current one. A draft, a scheduled or an unpublished article, and an article whose companion post is hidden or removed, are a 404 for everyone but the author. The author sees it under a banner, and a page with a banner is private: `Cache-Control: private, no-store`, `X-Robots-Tag: noindex` and a `robots` meta tag. The meta tag follows the banner, not the status, so a published article that moderators hold gets it too. |
| `GET /sitemap.xml` | Published articles with their last modified time. An article whose companion post is hidden is left out. It reads only the slug and the two dates of up to 50000 articles, never their text. |
| `GET /authors/<username>/rss.xml` | RSS 2.0 of the author's 50 newest published articles. Each item's `guid` is `article-<id>@<host>` with `isPermaLink="false"`, so a new slug does not make readers see a new item. |

The article page for an anonymous reader, the sitemap and the feed are answered with `Cache-Control: public, max-age=300` and an `ETag` of the body, so a request that sends it back in `If-None-Match` gets a 304. A signed-in reader's page carries their name and their forms, so it gets `Cache-Control: private, no-cache` and is kept by their browser alone.

Two more rules keep a shared cache from serving the wrong page. The article page and the feed are translated from the request's `Accept-Language`, so both send `Vary: Accept-Language` (the sitemap has no translated text and does not). An anonymous page that is about to show a flash message (the session has one that no page has shown yet) is answered with `Cache-Control: private, no-store` and no `ETag` instead of the public header, so the message is not served to the next reader.

### Takedowns and caches

A takedown is not instant for a reader whose cache still holds the page. When an author unpublishes an article, or moderators hide or remove its companion post, `/a/<slug>` answers 404 from the next request that reaches the server, but a browser or a shared cache that fetched the public page can keep showing it for up to 5 minutes (`max-age=300`). The sitemap and the feed can lag the same way. Only an `ETag` is sent, no `Last-Modified`, so a cache revalidates with `If-None-Match` alone.

A timeline shows the companion post of a published article with an "Article" badge and a link to the page (`post/badges/_article.html`). The articles of all the posts on a page are read in one query before it renders, as the like counts are.

### Known limit: moderators and a hidden article

A moderator gets a 404 for an article whose companion post is hidden or removed, like everyone but its author. The spec says so. Moderators work on the companion post (`/moderation`, `/moderation/post/<id>`), so there is no moderator view of the article page itself while it is held.

## Call to action domains (admin only)

`GET`, `POST /admin/cta-domains` lists and adds a domain and `POST /admin/cta-domains/<domain>/remove` takes one off. Both changes are audited (`cta_domain_added`, `cta_domain_removed`). A link may be on a listed domain or a subdomain of one. Taking a domain off does not change an article, but an article whose link is no longer allowed is not published (by hand or by the job) until the link is changed, and its page stops showing the button.

## API

Every endpoint needs a bearer token and works on the signed-in author's own articles; someone else's article, an unknown id and an id past the database range are a 404. Errors are `{"error": message}`. The body of a write is a JSON object and a field that is not named below is a 400. Text the database cannot store, a NUL character or a lone surrogate (which does not encode to UTF-8), in the title, the body, a tag or a call to action field is a 400 as well.

| Endpoint | Body | Answer |
| --- | --- | --- |
| `GET /api/articles?status=&page=&per_page=` | | `{items, _meta, _links}`. |
| `POST /api/articles` | `title`, `body_md`, `tags`, `cover_gif_url`, `cta` | 201 and the article. |
| `GET /api/articles/<id>` | | The article. |
| `PUT`, `PATCH /api/articles/<id>` | any of the fields above, and `slug` | The article. Only the fields sent change; `cta: null` and `cover_gif_url: null` remove them. |
| `DELETE /api/articles/<id>` | | 204 for a draft or an unpublished article, else 409. |
| `POST /api/articles/<id>/schedule` | `publish_at` (ISO 8601, naive means UTC) | The article, scheduled. |
| `POST /api/articles/<id>/unschedule`, `publish`, `unpublish` | | The article. An illegal move is a 409. |
| `GET /api/articles/<id>/revisions` | | `{items}`, newest first. |

An article is `{id, title, slug, url, status, body_md, body_html, cover_gif_url, tags, cta, author_id, username, scheduled_for, published_at, created_at, updated_at, companion_post_id}`; the click token of the call to action is never part of it. A call to action that is not on an allowed domain is a 400.
