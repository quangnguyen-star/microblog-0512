# Content plans, cadence and article stats: pages and API

This is the web and API side of `app/articles/planner.py`, `cadence.py` and
`analytics.py`. The services own the rules; the routes in
`app/main/plan_routes.py`, `app/main/analytics_routes.py`,
`app/api/content_plans.py` and `app/api/article_stats.py` only call them and
show what they say.

## Pages

| Page | Who | What |
| --- | --- | --- |
| `/plan` | signed in | Ask for a plan (`brief`, at most 500 characters), your plans newest first, and the posting cadence. |
| `/plan/<id>` | the plan's author (404 for anyone else) | The 4 to 8 ideas of a plan. Keep, edit or discard each open idea; schedule the drafts you kept. |
| `/plan/<id>/ideas/<n>/edit` | the plan's author | Edit an open idea: title, angle, target keyword, outline (one heading a line) and tags. |
| `POST /plan/cadence` | signed in | Save 1 to 3 articles a week on exactly that many weekdays. `next` names the page to come back to. |
| `/analytics` | signed in | Your last 7 days: a row for each published article with activity, and the totals. |
| `/admin/article-stats` | admin (403 for anyone else) | The last 30 days across the site: the 20 most viewed articles and the 20 call-to-action domains with the most clicks. |
| `/c/<article id>/<token>` | anyone | Counts a click on the call to action and redirects (302) to its link. |
| `POST /a/<article id>/read` | anyone | The read beacon, with the `X-CSRFToken` of the reader's session. Always 204, whether or not it counted. |

An idea has its own number `n`, 1 to 8, which is never renumbered: discarding
idea 2 leaves idea 3 as 3. The test ids of the plan page use it with the plan
id (`idea-<plan id>-<n>`, `idea-keep-<plan id>-<n>`, `idea-edit-...`,
`idea-discard-...`, `idea-state-...`, `idea-draft-...`).

A refusal of the service is shown on the page it came from: a 400, 429 or 503
on the plan form is the page again with the message in `plan-error` and that
status; any other refusal is a flashed message after a redirect. A plan or an
idea that is not the author's, or does not exist, is a 404.

### Asking for a plan takes a while

Gemini answers in 30 to 50 seconds. `static/content_plan.js` sends the form
with `fetch`, shows the working state (`plan-working`, the button off) and goes
to the plan on success. It gives up after 130 seconds (`data-timeout-ms`,
`PLAN_TIMEOUT_MS`): the Gemini client allows 60 seconds a call and asks once
more for an answer of the wrong shape, so the page outlasts both. Without
JavaScript the form is an ordinary POST and the browser waits.

The proxy has to wait as long. nginx's default `proxy_read_timeout` is 60
seconds, which would answer 504 for a call that needs the repair retry while
the plan may still be saved and the day's quota is spent.
`deployment/nginx/microblog` has a location for `/plan` and
`/api/content-plans` with `proxy_read_timeout 130s;`. Keep its other proxy
lines the same as `location /`.

Gunicorn's default `--timeout` is 30 seconds. That only matters for the
supervisor command in `deployment/supervisor/microblog.conf` (the one nginx
proxies to), which runs `-w 4` sync workers: there the timeout is the longest
a worker may take on one request, so the default would kill a plan call
whatever nginx waits for. The command therefore sets `--timeout 135`. The worst
case of a plan is two Gemini calls of 60 seconds, 120 seconds, so 135 leaves 15
seconds of margin over it and 5 over nginx's 130, which answers first.

`boot.sh`, `Procfile` and `fleet.conf` run `--workers 1 --threads 16`, which
is the gthread worker. There `--timeout` is not tied to how long a request
takes: a thread busy on a slow request does not stop the worker from
heartbeating, so a plan call is not killed by it. `boot.sh` still sets
`--timeout 135`, the same as the supervisor command, and `Procfile` and
`fleet.conf` (not behind this nginx) keep their 120. Keep the timeout of
`boot.sh` and of the supervisor command in step with each other, and above the
worst case if the number of calls or their time changes.

A refusal for the day's quota (429, the sixth plan) carries `Retry-After`:
the seconds until the UTC day rolls over, on the page and on the API alike.

A brief, an idea and an edit may not hold a control character (C0, DEL or C1)
other than the tab and the newline (400, before the quota is spent). A browser
submits a line break of a textarea as `\r\n`; the plan form and the edit form
turn it into `\n` first, and an API client sends `\n`. Gemini's answer is not
held to that: each run of whitespace in it, a `\r\n` included, becomes one
space before it is checked, and only a control character that is no
whitespace (a bell, a DEL) makes it a wrong shape.

With no `GEMINI_API_KEY` the page shows "The content planner is not available
right now." (`plan-unavailable`), asking for a plan answers 503 with the same
message and sends nothing. Ideas already made, drafts, the cadence and
scheduling all still work.

### Scheduling

"Schedule my kept drafts" (`POST /plan/<id>/schedule`) puts the drafts kept from
the plan, in the order of the ideas, on the next free slots of the cadence: 09:00
on a chosen weekday in the author's time zone. It says how many were scheduled
and how many the article service refused; a refused draft keeps its slot open.
With no cadence set it says "Choose how often you publish first."

The plan page then lists each refused draft by the title of its idea
(`plan-refused-<plan id>-<n>`) with a reason from the status of the refusal, and
marks its card (`idea-refused-<plan id>-<n>`, "Not scheduled"). 400 reads "Its
time is in the past, its text is blank or its call-to-action link is not on the
allowed list."; 409 reads "It was changed while it was being scheduled." The
list is shown once, after the redirect, like a flashed message; the drafts
stay kept, so scheduling again takes them once they are fixed.

Each kept idea links to its draft: the article editor (`main.article_edit`,
parameter `article_id`, as the articles web registers it), and the list of the
author's articles (`main.articles`) if that endpoint cannot be built.

## What is counted, and where

`app/articles/analytics.py` decides what counts (see its docstring). The routes
call it from three places:

- **View.** An `after_app_request` hook counts a view when the article page
  (`main.article_page`) answered a GET with 200 or 304. It looks the article up
  by the slug in the URL. A failure to count is logged by its class and never
  reaches the reader.
- **Read.** `static/article_read.js` finds the element with
  `data-read-endpoint` and sends `POST /a/<article id>/read` once, when the
  reader has scrolled 60% of the way through it (at once for an article that
  fits the window). A read counts only for a reader who viewed the article the
  same day.
- **Click.** The call-to-action button links to `/c/<article id>/<token>`
  (template global `cta_click_url(article)`), never straight to the link. The
  route counts the click and redirects only to the link the service hands back,
  which is on the allow-list of domains; a wrong token, an article that is not
  published and a link whose domain has left the list are a 404 and count
  nothing. A HEAD request and a prefetch (`Purpose` or `Sec-Purpose:
  prefetch`) get the same 302 and `Location` a click gets, so a link checker or
  a browser warming the link sees a link that works, but nothing is written; a
  bad token is a 404 for them too. The answer carries `Cache-Control:
  no-store`.
- **A failure to count never blocks the reader.** The click builds its redirect
  first and then commits: if the commit fails it is rolled back, the class of
  the error is logged, and the reader is sent on all the same. The read beacon
  answers 204 whatever happens.

### What the article page carries

`templates/articles/show.html` (`main.article_page` at `/a/<slug>`, the page of
the articles web, M0N-116) carries the three hooks, so a reader's scroll and
click are counted:

- the `<article>` element has
  `data-read-endpoint="{{ url_for('main.article_read', article_id=article.id) }}"`;
  the beacon measures how much of that element has come up past the bottom of
  the window, so it wraps the article and nothing else;
- the same element has `data-token-endpoint="{{ url_for('main.public_csrf_token_json') }}"`:
  the page is cached for every anonymous reader, so it cannot hold a CSRF token,
  and the beacon asks `GET /csrf-token/public` (`no-store`) for the token of the
  reader's own session just before it posts, and sends it as `X-CSRFToken`. A
  beacon without a good token is a 400, which the script ignores;
- the page loads the beacon with
  `<script src="{{ url_for('static', filename='article_read.js') }}" defer></script>`
  in `{% block head %}` (`base.html` has no scripts block); `defer` keeps it from
  running before the article is in the page, and it starts on
  `DOMContentLoaded`;
- the call-to-action button's `href` is `{{ cta_click_url(article) or cta.url }}`:
  the click route, with the link itself only as the fallback for a row that has
  no token (the service makes a token whenever it saves a call to action). The
  click route redirects only to an allow-listed link, so a link that has left
  the list is a 404 there and is not shown by `visible_cta` either.

`test_articles_planner_web.py` (`ArticlePageWiringTests`) renders the real page
and follows the link it shows.

## API

All routes take a bearer token. Errors are `{"error": message}` with the
service's status; an id out of the database range is a 404.

| Route | What |
| --- | --- |
| `GET /api/content-plans` | `{items: [plan]}`, your 20 newest plans. |
| `POST /api/content-plans` | Body `{brief}`. 201 and the plan; 400 for a blank or over-long brief, 429 for the sixth plan in a day, 503 when the planner is off or failed (nothing is saved). Allow it a minute or two. |
| `GET /api/content-plans/<id>` | The plan. 404 unless it is yours. |
| `POST /api/content-plans/<id>/ideas/<n>/keep` | Turns idea `n` into a draft article. The body may carry `edits`, an object of idea fields to change first. 201 and `{article, plan}`; 409 for an idea that is kept or discarded. |
| `GET /api/articles/<id>/stats` | `{views, reads, cta_clicks, read_rate, cta_click_rate}` of an article of yours; 404 for anyone else's. `cta_click_rate` can pass 1, because a reader who clicks twice counts twice while their views count once a day. |

A plan is `{id, brief, status, created_at, ideas}`; `status` is `ready` while an
idea is open and `done` after. An idea is `{n, state, article_id, title, angle,
target_keyword, outline, suggested_tags}` with `state` one of `open`, `kept`
and `discarded`.

## Tests

`test_articles_planner_web.py`. The two scripts are run under `node` against
stand-ins for the page and for `fetch` (skipped where `node` is missing); a
test that reads `static/article_read.js` as text and checks the 60% threshold,
the once-only guard and the absence of `innerHTML` runs everywhere, so the check
does not vanish with `node`.
