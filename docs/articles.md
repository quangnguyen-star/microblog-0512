# Articles: pages and API

The services are in `app/articles/` and are described in their docstrings (`service.py` has the moves between draft, scheduled, published and unpublished, and the companion post that carries a published article through moderation). This page covers the web pages and the API on top of them.

## Author pages (sign-in required)

| Path | What it does |
| --- | --- |
| `GET /articles` | The author's own articles, newest change first, each with its status and its updated date. An admin also sees a link to the domains page. |
| `GET`, `POST /articles/new` | The editor for a new article. Saving makes a draft and opens `/articles/<id>/edit`. |
| `GET`, `POST /articles/<id>/edit` | The editor: title, Markdown body, tags, a cover GIF from the GIF picker, the call to action (heading, text, button label and link) and the address (slug). A blank slug keeps the current one; a new one is checked before anything is saved, and the old one keeps redirecting. |
| `POST /articles/<id>/schedule`, `draft`, `publish`, `unpublish`, `delete` | The state buttons. `schedule` takes `publish_at` (a `datetime-local` value, read as UTC), `draft` is the move from scheduled back to draft. A move the article cannot make (409), a text with nothing in it (400) and a blocked author (403) are flashed on the editor; an article of someone else is a 404. |
| `GET /articles/<id>/revisions` | The versions that were live, newest first. A draft has none. |

## Public pages (no sign-in)

| Path | What it does |
| --- | --- |
| `GET /a/<slug>` | The article. The head has the title, the description, the canonical address (built on `PUBLIC_BASE_URL`), the Open Graph tags and the JSON-LD `Article` (`</` is escaped). It shows the call to action only while its domain is still on the allow-list, and a Report link to the companion post. An old slug answers a 301 to the current one. A draft, a scheduled or an unpublished article, and an article whose companion post is hidden or removed, are a 404 for everyone but the author, who sees it under a banner and with `noindex`. |
| `GET /sitemap.xml` | Published articles with their last modified time. An article whose companion post is hidden is left out. |
| `GET /authors/<username>/rss.xml` | RSS 2.0 of the author's 50 newest published articles. |

A timeline shows the companion post of a published article with an "Article" badge and a link to the page (`post/badges/_article.html`).

## Call to action domains (admin only)

`GET`, `POST /admin/cta-domains` lists and adds a domain and `POST /admin/cta-domains/<domain>/remove` takes one off. Both changes are audited (`cta_domain_added`, `cta_domain_removed`). A link may be on a listed domain or a subdomain of one. Taking a domain off does not change an article, but an article whose link is no longer allowed is not published (by hand or by the job) until the link is changed, and its page stops showing the button.

## API

Every endpoint needs a bearer token and works on the signed-in author's own articles; someone else's article, an unknown id and an id past the database range are a 404. Errors are `{"error": message}`. The body of a write is a JSON object and a field that is not named below is a 400.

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
