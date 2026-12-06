# Architecture

Microblog is a Flask 3 application with SQLAlchemy 2 models. It serves server-rendered pages and a JSON API from one process, and keeps slow work (post export) on an `rq` queue. Three optional features call outside services: Improve with AI, a GIF picker and a profile country. A moderation workflow (reports, decisions, appeals, notices and an audit log) runs on top of the posts and is described in `docs/moderation.md`. This document describes the code as it is today.

## Module map

| Piece | Where | What it does |
| --- | --- | --- |
| App factory and extensions | `app/__init__.py` | `create_app()` builds the app and wires the extensions `db`, `migrate`, `login`, `mail`, `moment` and `babel`. It also attaches `app.elasticsearch` (or `None` when `ELASTICSEARCH_URL` is unset), `app.redis` and `app.task_queue` (an `rq` queue named `microblog-tasks`), registers the blueprints and sets up error mail and logging when not in debug or testing. `get_locale()` picks the language from the `Accept-Language` header, out of `LANGUAGES`. |
| `errors` blueprint | `app/errors/handlers.py` | App-wide 404 and 500 handlers. They answer with the JSON error shape when `wants_json_response()` says the client prefers JSON, and with `errors/404.html` or `errors/500.html` otherwise. The 500 handler rolls the session back first. |
| `auth` blueprint | `app/auth/` | Mounted at `/auth`: login, logout, register, and the two password reset views. `forms.py` holds the forms and `email.py` has `send_password_reset_email`. Registration calls `User.claim_first_admin()`, which makes the very first user an admin. |
| `main` blueprint | `app/main/` | The web UI: home, explore, profiles, follow and unfollow, bookmarks, admin hide and unhide, search, messages, export, notifications, translate, and `GET /health`. The moderation pages are in `report_routes.py` (report and appeal), `moderation_routes.py` (the queue and the decision pages), `notice_routes.py` (`/inbox`), `admin_routes.py` (`/users`, the moderator role and `/audit`) and `transparency_routes.py` (`/transparency`). `forms.py` holds `PostForm` (with a hidden `gif_url`), `EmptyForm`, `EditProfileForm` (with a `country` select), `SearchForm`, `MessageForm`, `ReportForm` and `AppealForm`. `ai_routes.py` and `gif_routes.py` add `POST /ai/improve` and `GET /gifs/search` to the same blueprint. A context processor in `routes.py` gives every template `country_name` and `flag_emoji`. |
| `api` blueprint | `app/api/` | Mounted at `/api`: `users.py`, `tokens.py`, `bookmarks.py` and `posts.py`, plus `auth.py` (authentication) and `errors.py` (`error_response`, and the handler that turns a `ModerationError` into it). The moderation endpoints are in `reports.py` (report and appeal a post), `moderation.py` (the queue, decisions and appeal review) and `notices.py` (`GET /api/notifications`). |
| `cli` blueprint | `app/cli.py` | The `flask translate` group with `init`, `update` and `compile`, which wrap `pybabel`, the `flask import-legacy` command, described under Legacy import, and `flask moderation-sweep`, which runs the moderation sweep once. |
| Models | `app/models.py` | `User`, `Post`, `Bookmark`, `Message`, `Notification` and `Task`, the moderation models `Decision`, `Report`, `Warning`, `Appeal`, `Notice` and `AuditLog`, the `followers` association table, and two mixins: `SearchableMixin` (Elasticsearch hooks) and `PaginatedAPIMixin` (`to_collection_dict`). `User.country` holds a two-letter country code and `Post.gif_url` a Giphy URL, both `NULL` when unset. `User.is_moderator`, `User.can_moderate()` and `User.posting_blocked_until` carry the moderator role and a posting block, and `Post.moderation_status` and `Post.removal_decision_id` carry a post's moderation state. `Post.visible_to(viewer)` decides whether a hidden post may be seen in the lists: only an admin does. Two cases go around it. An author sees their own `hidden_pending` and `removed` posts on their own profile (the `user` view in `app/main/routes.py`, with `app/moderation/author.py`), and a post an admin hid by hand stays out of that view. Moderators see the reported or removed post on the moderation pages, which load it without `Post.visible_to`. `AuditLog` refuses updates and deletes in the ORM. |
| Moderation | `app/moderation/` | `__init__.py` has `ModerationError` and `utcnow()` (naive UTC datetimes). `rules.py` holds the constants, reasons, notice kinds and audit actions. `reports.py` has `report_post`, `queue_rows` and `QueueRow`, `decisions.py` has `decide_reports`, `appeals.py` has `file_appeal`, `can_review`, `reviewable_appeals` and `decide_appeal`, `author.py` has `ModerationView`, `moderation_views`, `MODERATED_STATUSES` and `appeal_window_open` for what an author sees of their own moderated posts, `sweep.py` has `run_sweep` and `start_scheduler`, and `stats.py` has `monthly_stats`. The web routes and the API call these services. |
| Events | `app/events/` | `__init__.py` has `EventError` (a `status` of 400, 403, 404 or 409 and a `message`, like `ModerationError`) and `effective_status()`, which calls a published event ended once its end has passed. `rules.py` holds the limits and the status names. `service.py` holds the services, each of which commits once and raises `EventError`: `create_event`, `update_event`, `publish_event`, `cancel_event`, `delete_event`, `set_rsvp` and `promote_waitlist`, and the reads `rsvp_counts`, `get_rsvp`, `waitlist_position`, `going_users`, `is_host`, `get_event_for`, `visible_events_query`, `my_drafts` and `linkable_events`. A `going` answer takes a place with a conditional UPDATE under a lock on the event row, so the going count never passes the capacity, and the waitlist is promoted in order inside the same commit. The models are `Event`, `EventRsvp` and the `event_cohost` table, and `Post.event_id` links a post to an event. `app/main/event_routes.py`, `app/main/event_page_routes.py` and `app/api/events.py` are stubs (the views answer 501) for the pages and endpoints built on top. The four notice kinds `event_reminder`, `event_cancelled`, `event_updated` and `event_waitlist_promoted` carry `{event_id, title, starts_at}` and show on `/inbox` with a link to the event. |
| Search | `app/search.py` | `add_to_index`, `remove_from_index` and `query_index` over the Elasticsearch client. All of them do nothing when `app.elasticsearch` is `None`. |
| Email and tasks | `app/email.py`, `app/tasks.py` | `send_email` sends on a background thread unless `sync=True`. `export_posts` is the one `rq` job. |
| Translate | `app/translate.py` | `translate()` calls the Microsoft Translator service named by `MS_TRANSLATOR_URL`, with a 10 second timeout. It returns a short error string when `MS_TRANSLATOR_KEY` is unset or the call fails. |
| Improve with AI | `app/ai.py`, `app/main/ai_routes.py`, `app/templates/_ai_improve.html`, `app/static/ai_improve.js` | `improve(text)` asks Google Gemini for a clearer rewrite. The route, the partial and the script add the post-box button. |
| GIF picker | `app/gifs.py`, `app/main/gif_routes.py`, `app/templates/_gif_picker.html`, `app/static/gif_picker.js` | `search(word)` asks Giphy for GIFs, and `is_giphy_url()` decides which URLs a post may carry. The route, the partial and the script add the picker. |
| Countries | `app/countries.py` | `get_countries()` returns the Nager.Date country list, and `country_name()` and `flag_emoji()` turn a stored code into display text. |
| TTL cache | `app/ttl_cache.py` | `TTLCache(ttl, max_entries=500)`, a thread-safe in-memory cache. An expired entry stays until evicted, so `get_stale` can still serve it. Used by `countries.py` and `gifs.py`. |
| Pagination | `app/pagination.py` | `requested_page()` reads and clamps `?page=`. `last_page_redirect()` sends a request for a page past the end to the last page. All paged web lists use both. |
| Config | `config.py` | `Config`, `StagingConfig` and `ProductionConfig`. `config_for_env()` maps `APP_ENV` to one of them and `validate_config()` raises `ConfigError` when a staging or production setting is unsafe. `create_app()` validates only when it resolved the class itself. `Config` also reads `MODERATION_SWEEP_SECONDS` (default 900), `GEMINI_API_KEY`, `GEMINI_MODEL` (default `gemini-flash-latest`), `GIPHY_API_KEY`, and the base URLs `GEMINI_API_URL`, `GIPHY_API_URL` and `NAGER_API_URL`, each with a public default. |
| `microblog.py` | repo root | The WSGI entry point: `app = create_app()`, plus the `flask shell` context. |
| `boot.sh` | repo root | The container start script, described under Startup flow. |
| `seed.py` | repo root | Creates the test users `testuser` and `friend` with a few posts. |
| Migrations | `migrations/` | Alembic revisions in `migrations/versions/`, run through Flask-Migrate with `flask db upgrade`. The head is `c2f6a9d83e15`, which adds the tables `event`, `event_cohost` and `event_rsvp` and the column `post.event_id`. It follows `b4e7c1d92f58`, which added the tables `decision`, `report`, `warning`, `appeal`, `notice` and `audit_log` and the columns `user.is_moderator`, `user.posting_blocked_until`, `post.moderation_status` and `post.removal_decision_id`, and that follows `d3f1a8b25c70`, which added `user.country` and `post.gif_url`. `test_admin_model.py` and `test_moderation_foundation.py` pin the head, and `test_admin_model.py` also pins the `to_dict` key sets (`country` on a user, `gif_url` on a bookmarked post), so a new revision or key means updating those tests on purpose. |
| Legacy import | `app/legacy_import.py` | `run_import(path, dry_run)` reads a CSV of users and posts and reports what it created, skipped or rejected. The `flask import-legacy` command in `app/cli.py` runs it, as a dry run with `--dry-run` and as a real run otherwise. No other code in the app calls it. |

## Web request flow

gunicorn serves `microblog:app`, which Flask dispatches to a view in the `main` or `auth` blueprint.

```mermaid
sequenceDiagram
    participant B as Browser
    participant G as gunicorn
    participant F as Flask app
    participant H as before_request
    participant R as Route
    participant D as db.session
    participant T as Template
    B->>G: HTTP request
    G->>F: microblog:app
    F->>H: before_app_request
    H->>D: set last_seen and commit (signed-in user)
    H-->>F: g.locale and g.search_form set
    F->>R: view function (login_required)
    R->>R: validate_on_submit checks the CSRF token on POST
    R->>D: read or write through the models
    D-->>R: rows
    R->>T: render_template
    T-->>B: HTML, or a redirect after a POST
```

1. `before_request` in `app/main/routes.py` is registered with `before_app_request`, so it runs for every request, whatever blueprint handles it. For a signed-in user it sets `last_seen`, commits, and puts a `SearchForm` on `g.search_form`. For everyone it sets `g.locale` from `get_locale()`.
2. Most views carry `@login_required`. An anonymous user is redirected to `auth.login`. `admin_required` adds a 403 for non-admins on the hide, unhide, make-admin, `/users`, make-moderator, remove-moderator and `/audit` views. The moderation pages use `moderator_required` in `app/main/moderation_routes.py`, which lets in anyone for whom `can_moderate()` is true.
3. Views that change data build a Flask-WTF form and call `validate_on_submit()`, which checks the CSRF token. Buttons that only POST (follow, unfollow, bookmark, hide) use `EmptyForm`, which carries nothing but the token. An app-wide context processor, `inject_bookmark_form`, supplies `bookmark_form` and `admin_form` to every template.
4. Views read and write through `db.session` and the models. Lists use `db.paginate` with the page from `requested_page()`, then `last_page_redirect()`. Post lists filter with `Post.visible_to(current_user)` or `following_posts(include_hidden=...)`, so only an admin sees hidden posts there, apart from the two exceptions described in the module map for `Post.visible_to`.
5. Templates under `app/templates/` extend `base.html` and share the `_post.html` and `_pagination.html` partials. `index.html` also includes `_ai_improve.html` and `_gif_picker.html` under the post box. Text is translated by Flask-Babel from `app/translations/`.

Four endpoints that the pages call from script live in the `main` blueprint and answer with JSON: `POST /translate`, `GET /notifications`, `POST /ai/improve` and `GET /gifs/search`. The first runs `translate()`. The second returns the current user's `Notification` rows newer than `?since=`. The last two are described under Optional outside services.

## JSON API flow

Every API view is under `/api` and needs a token, except `POST /api/users` (sign-up, which also calls `claim_first_admin()`) and `POST /api/tokens` (which takes the username and password instead).

1. `POST /api/tokens` is guarded by `basic_auth`. `verify_password` in `app/api/auth.py` looks the user up and calls `check_password`. The view returns `User.get_token()`.
2. Every other view is guarded by `token_auth`. `verify_token` calls `User.check_token`, which returns the user only when the token exists and has not expired. `DELETE /api/tokens` calls `revoke_token`.
3. The handler loads rows and returns a dict. Single users come back from `User.to_dict()`, and bookmarks from `Bookmark.to_dict()`. Lists go through `PaginatedAPIMixin.to_collection_dict`, which wraps `items`, `_meta` and `_links` and caps `per_page` at 100 in the handler.
4. Failures use `error_response` in `app/api/errors.py`. The blueprint's `handle_exception` turns any `HTTPException` into the same JSON shape, and `bad_request` is the 400 shortcut. A `ModerationError` raised by a moderation service is turned into the same shape by `handle_moderation_error`, with the service's status and message.
5. Admin-only API calls (`/api/posts/<id>/hide` and `/unhide`) check `is_admin` in the handler and abort with 403. Creating a bookmark on a hidden post answers 404 unless the caller is an admin, and the bookmark list filters hidden posts with `Post.visible_to`. Unhide answers 409 for a post whose `moderation_status` is `hidden_pending` or `removed`. The web unhide view has the same guard: it flashes "This post is under moderation and cannot be unhidden." and redirects.
6. The moderation endpoints check `can_moderate()` in the handler or in the service and raise a `ModerationError` for a refusal. The queue and the appeal list are paged by hand over a Python list, in the same `items`, `_meta` and `_links` shape. The full list of endpoints is in `docs/moderation.md`.

## Background and search side flows

**Post export.** `GET /export_posts` calls `User.launch_task('export_posts', ...)`. That enqueues `app.tasks.export_posts` on `app.task_queue` and adds a `Task` row whose id is the `rq` job id. A separate worker process runs the job: the `Procfile` defines it as `rq worker microblog-tasks`, and `boot.sh` starts no worker. `app/tasks.py` calls `create_app()` and pushes an app context when it is imported. `export_posts` walks the user's posts, and `_set_task_progress` after each one saves the percentage on the job, replaces the user's `task_progress` `Notification` and marks the `Task` complete at 100. When the loop ends it emails `posts.json` through `send_email(..., sync=True)`. The page polls `/notifications` every 10 seconds and updates the progress text.

**Search indexing.** `Post` uses `SearchableMixin`. Two listeners on `db.session`, registered in `app/models.py`, do the work. `before_commit` records the new, changed and deleted objects, and `after_commit` calls `add_to_index` or `remove_from_index` for each searchable one. The indexed document holds the `__searchable__` fields (`body` for `Post`) and a `hidden` flag. `Post.search` goes through `query_index` and `search_page` with a `multi_match` query that excludes `hidden` posts unless `include_hidden` is set, which the `/search` view does for admins. It then loads the matching rows from SQL in the order Elasticsearch ranked them. A failed Elasticsearch call is logged and read as no results. `SearchableMixin.reindex` re-adds every row, and nothing calls it automatically.

## Optional outside services

Improve with AI (Google Gemini), the GIF picker (Giphy) and the profile country list (Nager.Date) call outside HTTP APIs with `requests`. Each base URL comes from `config.py` (`GEMINI_API_URL`, `GIPHY_API_URL`, `NAGER_API_URL`), so a test or a stub can stand in. The app runs with any or all of the keys unset, and a failed call is never a 500. A logged failure names only the exception class or the HTTP status, because the exception text or the upstream body can repeat the request URL and with it a key.

| Feature | Needs | Without it |
| --- | --- | --- |
| Improve with AI | `GEMINI_API_KEY` | `POST /ai/improve` answers 503 and the browser shows "AI help is unavailable right now". |
| GIF picker | `GIPHY_API_KEY` | `GET /gifs/search` answers 503 and the picker shows "GIFs unavailable right now". |
| Profile country | No key | When the Nager list cannot be fetched and none is cached, the edit page shows "Country list unavailable right now" and the saved country is kept. |

**Improve with AI.** The post box has an Improve with AI button, enabled while the box holds text. It sends `{"text": ...}` to `POST /ai/improve`, which needs a signed-in user (an anonymous request is redirected to `auth.login`). It answers 200 with `{"text": ...}`, 400 with `{"error": "empty"}` when the body is not a JSON object or `text` is missing, not a string or blank, and 503 with `{"error": "unavailable"}` when `improve()` returns `None`. `improve()` sends the first 1000 characters of the draft to Gemini's `generateContent` for `GEMINI_MODEL` (key in the `X-goog-api-key` header, 60 second timeout) and returns the answer cut to 140 characters, the post limit. It returns `None` without a key, on a non-200 status and on a malformed or blank answer. The suggestion has Use this and Discard buttons and never creates a post. The script gives up after 70 seconds and shows the same unavailable text.

**GIF picker.** The GIF button next to the post box opens a search field. `GET /gifs/search?q=...` needs a signed-in user and has no 400: it answers 200 with `{"gifs": [{"id", "url", "title"}, ...]}`, at most 8 items, or 503 with `{"error": "unavailable"}`. `search()` lower-cases the word and collapses its whitespace. It answers `{"gifs": []}` for a blank word without calling Giphy, and otherwise asks Giphy for rating `g` results (key in the query string, 5 second timeout) and keeps only URLs that pass `is_giphy_url()`. Results are cached per word for 10 minutes, and failures are not cached. A 429 pauses every search, cached words included, for 60 seconds. A missing key, a failed call, an unusable answer and a pause all give the 503. Choosing a GIF fills the hidden `gif_url` field of `PostForm`, which must be empty or an `https` URL on `giphy.com` or a subdomain, at most 512 characters with no whitespace. Anything else is a form error and no post is created. `index()` stores it as `Post.gif_url`, `_post.html` shows it under the text, and the browser loads the image from Giphy. `Bookmark.to_dict()` includes it in its `post` object.

**Country.** `get_countries()` returns the `(code, name)` pairs from `NAGER_API_URL` sorted by name, or `None` when there is no list. The call has a 5 second timeout. A good list is cached for 24 hours, and a lock makes concurrent requests share one fetch. After a failure the upstream is left alone for 60 seconds, and the expired list is served meanwhile if there is one. The `country` select on the edit page offers a blank choice, which clears the country, and then the names, and it keeps a saved code that is missing from the list. When the list is `None` the field is dropped from the form, the notice takes its place, and saving the rest of the form leaves the saved country alone. A profile shows the flag and the name beside the username, with the code standing in for an unknown name. `User.to_dict()` includes `country`.

## Startup flow

`boot.sh` is the container entry point (`ENTRYPOINT ["./boot.sh"]` in the `Dockerfile`):

1. `flask db upgrade` runs in a loop, and a failure waits 5 seconds and tries again. The command loads the app, so a `ConfigError` also shows up here as a repeating failure.
2. If `SEED_TEST_USER` is `1` or `true`, `python seed.py` runs. It refuses to run, and writes nothing, when `config_for_env()` is `ProductionConfig`. A seeding failure is reported and the boot goes on.
3. `exec gunicorn` binds `0.0.0.0` on `$PORT` (default 5000) with one worker, 16 threads and a 120 second timeout (so a slow upstream call neither hits the default 30 second kill nor blocks the site), and access and error logs on stdout, and serves `microblog:app`.

The `Procfile` web process takes a shorter path: `flask db upgrade; flask translate compile; gunicorn --workers 1 --threads 16 --timeout 120 microblog:app`. The `Dockerfile` runs `flask translate compile` at build time instead. `START_CMD` in `fleet.conf`, which `FLEET_RUNTIME=process ./run` uses, starts gunicorn with the same three flags.

Improve with AI can wait up to 60 seconds on Gemini, past gunicorn's default 30 second worker timeout, so every start path raises the timeout to 120 seconds and runs 16 threads so one slow call does not block the others. The TTL caches (country list, GIF results, GIF rate-limit pause) live in the memory of one process, so more processes or replicas multiply the upstream calls to Nager.Date and Giphy.

Every process that calls `create_app()` also calls `start_scheduler(app)` at the end of it, which starts the moderation sweep as a daemon thread that runs every `MODERATION_SWEEP_SECONDS` seconds (default 900). The thread sleeps one interval before its first sweep. A value of `0` or less, or `TESTING`, turns it off, and a second start in the same process does nothing. The gunicorn worker runs it. A short-lived command such as `flask db upgrade` starts the thread but exits before its first sweep. An `rq worker` never sweeps in practice: `app/tasks.py` calls `create_app()` when it is imported, but rq 1.15 imports it only inside the forked work-horse child that runs a job, never in the long-lived worker process, so the thread starts in each job's child and dies with it before its first sweep. That is harmless, and two sweeps in two processes are harmless too, because the sweep only changes rows that are still in the old state.

See also: `docs/legacy-import.md` (the importer: columns, rules, dry-run-then-real procedure), `docs/environments.md` (staging and production configuration) and `docs/moderation.md` (reports, decisions, appeals, notices, the audit log and the sweep).
