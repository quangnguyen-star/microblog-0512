# Architecture

Microblog is a Flask 3 application with SQLAlchemy 2 models. It serves server-rendered pages and a JSON API from one process, and keeps slow work (post export) on an `rq` queue. This document describes the code as it is today.

## Module map

| Piece | Where | What it does |
| --- | --- | --- |
| App factory and extensions | `app/__init__.py` | `create_app()` builds the app and wires the extensions `db`, `migrate`, `login`, `mail`, `moment` and `babel`. It also attaches `app.elasticsearch` (or `None` when `ELASTICSEARCH_URL` is unset), `app.redis` and `app.task_queue` (an `rq` queue named `microblog-tasks`), registers the blueprints and sets up error mail and logging when not in debug or testing. `get_locale()` picks the language from the `Accept-Language` header, out of `LANGUAGES`. |
| `errors` blueprint | `app/errors/handlers.py` | App-wide 404 and 500 handlers. They answer with the JSON error shape when `wants_json_response()` says the client prefers JSON, and with `errors/404.html` or `errors/500.html` otherwise. The 500 handler rolls the session back first. |
| `auth` blueprint | `app/auth/` | Mounted at `/auth`: login, logout, register, and the two password reset views. `forms.py` holds the forms and `email.py` has `send_password_reset_email`. Registration calls `User.claim_first_admin()`, which makes the very first user an admin. |
| `main` blueprint | `app/main/` | The web UI: home, explore, profiles, follow and unfollow, bookmarks, admin hide and unhide, search, messages, export, notifications, translate, and `GET /health`. `forms.py` holds `PostForm`, `EmptyForm`, `EditProfileForm`, `SearchForm` and `MessageForm`. |
| `api` blueprint | `app/api/` | Mounted at `/api`: `users.py`, `tokens.py`, `bookmarks.py` and `posts.py`, plus `auth.py` (authentication) and `errors.py` (`error_response`). |
| `cli` blueprint | `app/cli.py` | The `flask translate` group with `init`, `update` and `compile`, which wrap `pybabel`, and the `flask import-legacy` command, described under Legacy import. |
| Models | `app/models.py` | `User`, `Post`, `Bookmark`, `Message`, `Notification` and `Task`, the `followers` association table, and two mixins: `SearchableMixin` (Elasticsearch hooks) and `PaginatedAPIMixin` (`to_collection_dict`). `Post.visible_to(viewer)` is the one place that decides whether a hidden post may be seen: only an admin sees hidden posts. |
| Search | `app/search.py` | `add_to_index`, `remove_from_index` and `query_index` over the Elasticsearch client. All of them do nothing when `app.elasticsearch` is `None`. |
| Email and tasks | `app/email.py`, `app/tasks.py` | `send_email` sends on a background thread unless `sync=True`. `export_posts` is the one `rq` job. |
| Translate | `app/translate.py` | `translate()` calls the Microsoft Translator service named by `MS_TRANSLATOR_URL`, with a 10 second timeout. It returns a short error string when `MS_TRANSLATOR_KEY` is unset or the call fails. |
| Pagination | `app/pagination.py` | `requested_page()` reads and clamps `?page=`. `last_page_redirect()` sends a request for a page past the end to the last page. All paged web lists use both. |
| Config | `config.py` | `Config`, `StagingConfig` and `ProductionConfig`. `config_for_env()` maps `APP_ENV` to one of them and `validate_config()` raises `ConfigError` when a staging or production setting is unsafe. `create_app()` validates only when it resolved the class itself. |
| `microblog.py` | repo root | The WSGI entry point: `app = create_app()`, plus the `flask shell` context. |
| `boot.sh` | repo root | The container start script, described under Startup flow. |
| `seed.py` | repo root | Creates the test users `testuser` and `friend` with a few posts. |
| Migrations | `migrations/` | Alembic revisions in `migrations/versions/`, run through Flask-Migrate with `flask db upgrade`. |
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
2. Most views carry `@login_required`. An anonymous user is redirected to `auth.login`. `admin_required` adds a 403 for non-admins on the hide, unhide and make-admin views.
3. Views that change data build a Flask-WTF form and call `validate_on_submit()`, which checks the CSRF token. Buttons that only POST (follow, unfollow, bookmark, hide) use `EmptyForm`, which carries nothing but the token. An app-wide context processor, `inject_bookmark_form`, supplies `bookmark_form` and `admin_form` to every template.
4. Views read and write through `db.session` and the models. Lists use `db.paginate` with the page from `requested_page()`, then `last_page_redirect()`. Post lists filter with `Post.visible_to(current_user)` or `following_posts(include_hidden=...)`, so only an admin sees hidden posts.
5. Templates under `app/templates/` extend `base.html` and share the `_post.html` and `_pagination.html` partials. Text is translated by Flask-Babel from `app/translations/`.

Two endpoints that the pages call from script live in the `main` blueprint and answer with JSON: `POST /translate` and `GET /notifications`. The first runs `translate()`. The second returns the current user's `Notification` rows newer than `?since=`.

## JSON API flow

Every API view is under `/api` and needs a token, except `POST /api/users` (sign-up, which also calls `claim_first_admin()`) and `POST /api/tokens` (which takes the username and password instead).

1. `POST /api/tokens` is guarded by `basic_auth`. `verify_password` in `app/api/auth.py` looks the user up and calls `check_password`. The view returns `User.get_token()`.
2. Every other view is guarded by `token_auth`. `verify_token` calls `User.check_token`, which returns the user only when the token exists and has not expired. `DELETE /api/tokens` calls `revoke_token`.
3. The handler loads rows and returns a dict. Single users come back from `User.to_dict()`, and bookmarks from `Bookmark.to_dict()`. Lists go through `PaginatedAPIMixin.to_collection_dict`, which wraps `items`, `_meta` and `_links` and caps `per_page` at 100 in the handler.
4. Failures use `error_response` in `app/api/errors.py`. The blueprint's `handle_exception` turns any `HTTPException` into the same JSON shape, and `bad_request` is the 400 shortcut.
5. Admin-only API calls (`/api/posts/<id>/hide` and `/unhide`) check `is_admin` in the handler and abort with 403. Creating a bookmark on a hidden post answers 404 unless the caller is an admin, and the bookmark list filters hidden posts with `Post.visible_to`.

## Background and search side flows

**Post export.** `GET /export_posts` calls `User.launch_task('export_posts', ...)`. That enqueues `app.tasks.export_posts` on `app.task_queue` and adds a `Task` row whose id is the `rq` job id. A separate worker process runs the job: the `Procfile` defines it as `rq worker microblog-tasks`, and `boot.sh` starts no worker. `app/tasks.py` calls `create_app()` and pushes an app context when it is imported. `export_posts` walks the user's posts, and `_set_task_progress` after each one saves the percentage on the job, replaces the user's `task_progress` `Notification` and marks the `Task` complete at 100. When the loop ends it emails `posts.json` through `send_email(..., sync=True)`. The page polls `/notifications` every 10 seconds and updates the progress text.

**Search indexing.** `Post` uses `SearchableMixin`. Two listeners on `db.session`, registered in `app/models.py`, do the work. `before_commit` records the new, changed and deleted objects, and `after_commit` calls `add_to_index` or `remove_from_index` for each searchable one. The indexed document holds the `__searchable__` fields (`body` for `Post`) and a `hidden` flag. `Post.search` goes through `query_index` and `search_page` with a `multi_match` query that excludes `hidden` posts unless `include_hidden` is set, which the `/search` view does for admins. It then loads the matching rows from SQL in the order Elasticsearch ranked them. A failed Elasticsearch call is logged and read as no results. `SearchableMixin.reindex` re-adds every row, and nothing calls it automatically.

## Startup flow

`boot.sh` is the container entry point (`ENTRYPOINT ["./boot.sh"]` in the `Dockerfile`):

1. `flask db upgrade` runs in a loop, and a failure waits 5 seconds and tries again. The command loads the app, so a `ConfigError` also shows up here as a repeating failure.
2. If `SEED_TEST_USER` is `1` or `true`, `python seed.py` runs. It refuses to run, and writes nothing, when `config_for_env()` is `ProductionConfig`. A seeding failure is reported and the boot goes on.
3. `exec gunicorn` binds `0.0.0.0` on `$PORT` (default 5000) with one worker, 16 threads and a 120 second timeout (so a slow upstream call neither hits the default 30 second kill nor blocks the site), and access and error logs on stdout, and serves `microblog:app`.

The `Procfile` web process takes a shorter path: `flask db upgrade; flask translate compile; gunicorn --workers 1 --threads 16 --timeout 120 microblog:app`. The `Dockerfile` runs `flask translate compile` at build time instead.

See also: `docs/legacy-import.md` (the importer: columns, rules, dry-run-then-real procedure) and `docs/environments.md` (staging and production configuration).
