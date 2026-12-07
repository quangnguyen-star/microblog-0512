# Welcome to Microblog!

This is an example application featured in my [Flask Mega-Tutorial](https://blog.miguelgrinberg.com/post/the-flask-mega-tutorial-part-i-hello-world). See the tutorial for instructions on how to work with it.

The version of the application featured in this repository corresponds to the 2024 edition of the Flask Mega-Tutorial. You can find the 2018 and 2021 versions of the code [here](https://github.com/miguelgrinberg/microblog-2018). And if for any strange reason you are interested in the original code, dating back to 2012, that is [here](https://github.com/miguelgrinberg/microblog-2012).

## Running it here

This section describes how this copy of Microblog is built, started and configured on the fleet. It adds no features to the app.

### Environment keys

`.env.example` lists every key the app reads. The uncommented ones are required, and the commented ones are optional.

| Key | Purpose |
| --- | --- |
| `DATABASE_URL` | Postgres connection string. The fleet injects it. Without it the app falls back to a local SQLite file. |
| `PORT` | Port gunicorn listens on. The fleet injects it, and it defaults to 5000. |
| `SECRET_KEY` | Signs sessions and password-reset tokens. |
| `MAIL_SERVER`, `MAIL_PORT`, `MAIL_USE_TLS`, `MAIL_USERNAME`, `MAIL_PASSWORD` | SMTP for password-reset email and error reports. Leave `MAIL_SERVER` unset unless you have an SMTP server: setting it attaches an SMTP error handler. |
| `ELASTICSEARCH_URL` | Elasticsearch address for post search. |
| `REDIS_URL` | Redis address for the rq task queue. |
| `MS_TRANSLATOR_KEY` | Microsoft Translator key for the Translate link. |
| `GEMINI_API_KEY`, `GEMINI_MODEL` | Google Gemini key and model name (`gemini-flash-latest` when empty) for the post improver. The feature is off without the key. |
| `GIPHY_API_KEY` | Giphy key for the GIF picker. The feature is off without it. |
| `GEMINI_API_URL`, `GIPHY_API_URL`, `NAGER_API_URL`, `NAGER_HOLIDAYS_URL` | Optional overrides of the upstream base URLs, so a test or stub can stand in. `NAGER_HOLIDAYS_URL` defaults to `https://date.nager.at/api/v3/PublicHolidays`, and the app appends `/<year>/<country code>`. |
| `EVENTS_JOB_SECONDS` | Seconds between runs of the events background job. Defaults to 300. |
| `PUBLIC_BASE_URL` | Origin that links in digests are built from outside a request. Defaults to `http://localhost:5000`. |
| `TRENDING_JOB_SECONDS`, `FOR_YOU_JOB_SECONDS`, `DIGEST_JOB_SECONDS`, `ARTICLES_JOB_SECONDS`, `AGENTS_JOB_SECONDS`, `PRACTICE_JOB_SECONDS` | Seconds between runs of each feed and creator background job. Default to 300, 600, 60, 60, 60 and 60. |
| `ROOMS_TICK_JOB_SECONDS`, `ROOM_RECAPS_JOB_SECONDS`, `CHAT_PURGE_JOB_SECONDS`, `RENEWALS_JOB_SECONDS`, `PAYOUTS_JOB_SECONDS`, `SPONSOR_OFFERS_JOB_SECONDS`, `SPONSOR_PACING_JOB_SECONDS`, `ANALYTICS_ROLLUP_JOB_SECONDS`, `ANALYTICS_PURGE_JOB_SECONDS`, `ANALYTICS_EXPORTS_JOB_SECONDS`, `ANALYTICS_INSIGHTS_JOB_SECONDS` | Seconds between runs of each creator and live background job (audio rooms, subscriptions, payouts, sponsored posts, analytics). Default to 60, 60, 86400, 3600, 300, 300, 300, 900, 86400, 60 and 3600. |
| `MESSAGE_PURGE_HOUR_UTC` | Hour of the day (0 to 23, UTC) when the nightly job purges direct messages that both sides deleted more than 30 days ago. Defaults to 3. A negative number turns the job off. |
| `AI_DAILY_CALL_CAP`, `AI_SCORING_SECONDS`, `AI_SCORING_TICK_LIMIT` | Limits of the moderation scoring assistant, which also needs `GEMINI_API_KEY`: the most Gemini calls per UTC day (300), the seconds between scoring runs (60) and the most posts scored per run (10). |
| `LOG_TO_STDOUT` | Any value logs to stdout instead of a file. |
| `SEED_TEST_USER`, `SEED_USERNAME`, `SEED_EMAIL`, `SEED_PASSWORD` | Test-user seeding, described below. |

Never set `SERVER_NAME`. Flask would then answer only requests for that exact host name, and the fleet's health check and browser would get 404.

`SECRET_KEY` must be set to a real random value in beta and production. The `change-me` in `.env.example` is a placeholder.

### How it starts

**Run app and QA (compose).** The fleet runs the app through its container runtime, using the `DOCKER_*` lines in `fleet.conf`: `docker compose build`, then `docker compose up --remove-orphans` in the foreground. `compose.yaml` defines one service, `app`, built from the repo `Dockerfile`, and publishes `${PORT:-5000}:${PORT:-5000}`. The container starts through `boot.sh`, which retries `flask db upgrade` until the database accepts it, runs `python seed.py` only if `SEED_TEST_USER` is `1` or `true`, and then starts gunicorn on `0.0.0.0:${PORT:-5000}`. Run app and QA use throwaway databases, so **compose defaults `SEED_TEST_USER` to `1`**.

The variables named in `compose.yaml` always pass through: `PORT`, `SEED_TEST_USER` (defaulting to `1`), and the fleet's own `FLEET_APP_HOST`, `FLEET_APP_URL`, `SECRET_KEY`, `DATABASE_URL`, `PGHOST`, `PGPORT`, `PGUSER`, `PGPASSWORD`, `PGDATABASE`, `REDIS_URL`, `S3_ENDPOINT`, `S3_BUCKET`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `SMTP_HOST`, `SMTP_PORT` and `SMTP_URL` (the fleet's own only when the fleet sets them). A deploy also passes every active key of the workspace's app `.env` (Project settings, Environment) into the service, for any variable `compose.yaml` does not already name. So the other keys in `.env.example` (`MAIL_*`, `ELASTICSEARCH_URL`, `MS_TRANSLATOR_KEY`, `LOG_TO_STDOUT`, `SEED_USERNAME`, `SEED_EMAIL`, `SEED_PASSWORD`) reach the container only when they are set in that app `.env`. Otherwise the app and `seed.py` use their defaults.

**Cluster (container image).** The same `Dockerfile` is built and run on its own, without compose. The entrypoint is still `boot.sh`, but nothing sets `SEED_TEST_USER`, so **the image defaults it to off**: no test users exist unless you set `SEED_TEST_USER=1` on the deployment.

**Without containers (`FLEET_RUNTIME=process ./run`).** For local work. It installs the dependencies into `.venv`, builds with `flask translate compile`, `flask db upgrade` and `python seed.py`, and starts gunicorn in the foreground on `0.0.0.0:$PORT`, with one JSON access-log line per request. The commands are in `fleet.conf`. As with compose, `SEED_TEST_USER` defaults to `1` here; set it to `0` to skip seeding.

On every path the server only listens after the database is migrated.

### Seeded test users

`seed.py` is idempotent, so running it again changes nothing. It creates two users:

| Username | Email | Password |
| --- | --- | --- |
| `testuser` | `testuser@example.com` | `testpass123` |
| `friend` | `friend@example.com` | `testpass123` |

`friend` has three posts, `testuser` has one, and `testuser` follows `friend`, so the home page has content on first sign-in. Sign in with the username, not the email.

`SEED_USERNAME` and `SEED_EMAIL` override the values for `testuser`, and `SEED_PASSWORD` sets the password for both users. They default to the values above. On the run-app and QA path they reach the container only when they are set in the workspace app `.env`, because `compose.yaml` does not name them; on the cluster image and in the process runtime they are read from the environment there. On every start path `SEED_TEST_USER` gates the whole step: unless it is `1` or `true`, no users are seeded.

These credentials are public. Set `SEED_TEST_USER=1` on throwaway and beta databases only, never on one that holds real accounts.

### Health check

`GET /auth/login` returns 200 once the app is ready. It stays the fleet's readiness path (`HEALTH_PATH` in `fleet.conf`).

`GET /health` is the liveness and dependency check. It needs no sign-in, never redirects, and sends `Cache-Control: no-store`. It accepts `GET` and `HEAD` only, and answers any other method with 405. It runs `SELECT 1` against the database and returns JSON:

| Database | Status | Body |
| --- | --- | --- |
| Reachable | 200 | `{"status": "ok", "app": "up", "database": "up"}` |
| Unreachable | 503 | `{"status": "error", "app": "up", "database": "down"}` |

The body never carries exception text. Redis, Elasticsearch and SMTP are optional services and are not checked.

### Browser requirements

The browser needs outbound internet access. The pages load Bootstrap and moment.js from CDNs, and avatars come from Gravatar. Without access the pages still render, but unstyled and without relative timestamps or avatars.

### Known limits

- `/export_posts` returns 500 without Redis and an rq worker. Set `REDIS_URL` and run `rq worker microblog-tasks`.
- Search returns no results without Elasticsearch (`ELASTICSEARCH_URL`).
- `flask reindex-posts` MUST run once after deploying the release that brought subscriber-only posts, and after any later change to what a post's search document holds, or search returns nothing for every post indexed before it. It prints `posts_reindexed: <count>` of the documents it actually wrote, works in batches of 500, and exits 1 listing any batch an Elasticsearch error stopped; run it again to write those (see [docs/subscriber-posts.md](docs/subscriber-posts.md)).
- Password-reset email is never delivered without SMTP, although the page tells the user to check their email.
- Translate shows "Error: the translation service is not configured." without `MS_TRANSLATOR_KEY`.
- Improve with AI needs `GEMINI_API_KEY`. Without it, and whenever the Gemini call fails, `POST /ai/improve` answers 503 and the post box shows "AI help is unavailable right now".
- The GIF picker needs `GIPHY_API_KEY`. Without it, and for a minute after Giphy answers 429, `GET /gifs/search` answers 503 and the picker shows "GIFs unavailable right now". A chosen GIF is loaded from Giphy by the browser, so it needs the outbound internet access described above.
- The profile country list comes from Nager.Date (`NAGER_API_URL`) and needs no key. When it cannot be fetched and no copy is cached, the edit-profile page shows "Country list unavailable right now" and the saved country is kept.
- Event times are UTC. Holiday warnings need Nager.Date (`NAGER_HOLIDAYS_URL`) and are simply absent when it does not answer: after a failed call the app leaves it alone for a minute.
- The app starts and runs with any or all of these keys unset: each feature is simply off, and nothing else changes.
- The country list and the GIF results are cached in memory, per process. Run one gunicorn process (the start commands use one worker with 16 threads and a 120 second timeout, so a slow Gemini call does not hit the default 30 second limit), because every extra process or replica makes its own upstream calls.
- Run a single replica. The migration and the seed step at boot are not locked, so two instances starting together can collide.
