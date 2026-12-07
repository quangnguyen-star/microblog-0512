# Environments

The app runs in one of three environments, chosen by the `APP_ENV` variable. `config.py` resolves it to a config class, and `create_app()` uses that class when it is called without one.

| `APP_ENV` | Config class | Meaning |
| --- | --- | --- |
| unset, empty or `development` | `Config` | Today's behaviour, unchanged. |
| `staging` or `beta` | `StagingConfig` | Staging. `beta` is the fleet's name for it and is an alias. |
| `production` | `ProductionConfig` | Production. |

The value is not case sensitive. Any other value raises `ConfigError`, and the message lists the allowed values.

**This change does not set `APP_ENV` anywhere.** Nothing in `compose.yaml`, `fleet.conf`, the `Dockerfile` or `boot.sh` names it, so the app keeps running as `Config` until an operator sets `APP_ENV`. A deploy passes every active key of the workspace app `.env` into the container, so setting it there is enough.

## What staging and production change

Both:

- `DATABASE_URL`, `SECRET_KEY` and the absence of `SERVER_NAME` are checked at start, as described below.
- Logging goes to stdout: `LOG_TO_STDOUT` defaults to `1`. As in development, any non-empty value means stdout, so it cannot be switched off here.

Production only:

- A truthy `SEED_TEST_USER` (`1`, `true`, `yes` or `on`, in any case) is a `ConfigError`.
- `seed.py` exits non-zero and writes nothing.
- The session and remember cookies are `Secure` and `SameSite=Lax`.

Staging allows `SEED_TEST_USER=1`, and its cookies are not forced to `Secure`.

## Required keys

`env.staging.example` and `env.production.example` list each environment's keys. They hold placeholders only. `SECRET_KEY` and `DATABASE_URL` are empty on purpose, so a copy that nobody edited is refused rather than started.

| Key | Rule |
| --- | --- |
| `SECRET_KEY` | Required. Unset, empty or equal to the development default (`you-will-never-guess`) is refused. |
| `DATABASE_URL` | Required. Staging and production have no SQLite fallback. |
| `SERVER_NAME` | Must not be set, even empty. Flask would answer only that host name and return 404 for every other one, health checks included. |
| `SEED_TEST_USER` | Production only: must not be truthy. |
| `COOKIE_SECURE` | Production only, optional. See below. |

## Keys of the AI moderation assistant

These are optional in every environment. The assistant is off while `GEMINI_API_KEY` is empty: nothing is scored and no call is made. `docs/ai-moderation.md` describes what they control.

| Key | Default | Meaning |
| --- | --- | --- |
| `GEMINI_API_KEY` | unset | The Gemini key. Set it only as a secret of the deployment, never in a committed file. |
| `GEMINI_MODEL` | `gemini-flash-latest` | The model name. |
| `GEMINI_API_URL` | the Google models endpoint, as in `.env.example` | The base URL of the models API. QA overrides it to point at a stub. |
| `AI_DAILY_CALL_CAP` | 300 | Most Gemini calls per UTC day, shared by scoring, repair, retries and re-scoring. |
| `AI_SCORING_SECONDS` | 60 | Seconds between runs of the scoring job. 0 or less turns it off. |
| `AI_SCORING_TICK_LIMIT` | 10 | Most posts one run scores. |

## Start-up errors

`create_app()` validates the environment before it builds anything, and collects every problem into one `ConfigError`, so a single failed start tells you everything to fix:

```
config.ConfigError: Cannot start in production:
  - SECRET_KEY is unset or the development default; set it to a long random value
  - DATABASE_URL is unset; production has no SQLite fallback
```

`boot.sh` runs `flask db upgrade` in a loop, and that command loads the app. So a `ConfigError` in a container shows as the same error repeating in the logs every 5 seconds, next to "Deploy command failed, retrying in 5 secs...". The server never starts, and the retries cannot succeed on their own, because the container's environment does not change between them. Fix the variable and redeploy.

Only a config resolved from `APP_ENV` is validated. `create_app(SomeConfig)` with an explicit class works exactly as before, which is how the tests build the app.

## Cookies and plain HTTP

Production sets `SESSION_COOKIE_SECURE` and `REMEMBER_COOKIE_SECURE` to true, with `SameSite=Lax`. Browsers then send the cookies only over HTTPS. If production is served over plain HTTP, nobody can stay signed in. Set `COOKIE_SECURE=0` (or `false`, `no`, `off`) to turn `Secure` off. `SameSite=Lax` stays.

## Feed and creator settings

These keys have a default, so none is required in any environment. They are read the same way in development, staging and production.

| Key | Default | Meaning |
| --- | --- | --- |
| `PUBLIC_BASE_URL` | `http://localhost:5000` | The origin that links in digests and other emails are built from when there is no request to read it from. Set it to the public address in staging and production. `SERVER_NAME` stays unset. |
| `TRENDING_JOB_SECONDS` | 300 | Seconds between runs of the trending tags job. |
| `FOR_YOU_JOB_SECONDS` | 600 | Seconds between runs of the For you job. |
| `DIGEST_JOB_SECONDS` | 60 | Seconds between runs of the weekly digest job. |
| `ARTICLES_JOB_SECONDS` | 60 | Seconds between runs of the scheduled articles job. |
| `AGENTS_JOB_SECONDS` | 60 | Seconds between runs of the agent drafting job. |
| `PRACTICE_JOB_SECONDS` | 60 | Seconds between runs of the practice interview job. |
| `ROOMS_TICK_JOB_SECONDS` | 60 | Seconds between runs of the `rooms_tick` job, which cancels scheduled audio rooms 30 minutes late and ends live rooms that had no host or co-host for 5 minutes. |
| `ROOM_RECAPS_JOB_SECONDS` | 60 | Seconds between runs of the `room_recaps` job (one recap per ended room). |
| `ROOM_ICE_SERVERS` | empty | STUN or TURN server URLs, separated by commas, that the audio room pages give to WebRTC (`app/static/webrtc.js`). With none, only browsers that can reach each other directly (the same network) hear each other, so audio over the internet needs this set: `.env.example` has a public STUN server as an example. `webrtc.js` passes the URLs and nothing else, so a TURN server that needs a username and password cannot be used yet. |
| `CHAT_PURGE_JOB_SECONDS` | 86400 | Seconds between runs of the `chat_purge` job, which deletes room chat older than 30 days. |
| `RENEWALS_JOB_SECONDS` | 3600 | Seconds between runs of the `renewals` job, which charges due subscription periods once each. |
| `PAYOUTS_JOB_SECONDS` | 300 | Seconds between runs of the `payouts` job. A run pays only when the payout is due: Monday 06:00 UTC, once per ISO week. |
| `SPONSOR_OFFERS_JOB_SECONDS` | 300 | Seconds between runs of the `sponsor_offers` job, which expires sent offers after 72 hours. |
| `SPONSOR_PACING_JOB_SECONDS` | 300 | Seconds between runs of the `sponsor_pacing` job: it creates pacing slots, completes campaigns and returns unspent funds. |
| `ANALYTICS_ROLLUP_JOB_SECONDS` | 900 | Seconds between runs of the `analytics_rollup` job, which recomputes the rollups of every changed creator and day. |
| `ANALYTICS_PURGE_JOB_SECONDS` | 86400 | Seconds between runs of the `analytics_purge` job, which deletes raw events older than 90 days (the rollups stay). |
| `ANALYTICS_EXPORTS_JOB_SECONDS` | 60 | Seconds between runs of the `analytics_exports` job, which builds queued exports and expires them after 7 days. |
| `ANALYTICS_INSIGHTS_JOB_SECONDS` | 3600 | Seconds between runs of the `analytics_insights` job. A run writes insights only on Monday, once per creator and ISO week. |
| `ARTICLE_TRUST_PROXY` | off | Article analytics count a unique visitor per article and day from a hash of the client address and user agent. Behind the nginx in `deployment/nginx/microblog` every request reaches the app from `127.0.0.1`, so unique visitors would shrink to unique user agents. Set it to `1`, `true`, `yes` or `on` to use the rightmost `X-Forwarded-For` entry, the one the trusted nginx appended with `$proxy_add_x_forwarded_for`. A blank or malformed entry, or no header, falls back to the connection address. Leave it off when the app can be reached without that proxy, because a client could then write the header itself. |

A job whose value is 0 or less does not run on its own, and no job runs under `TESTING`. `flask jobs list` shows the registered jobs and `flask jobs run <name>` runs one once, whatever its interval. `docs/ai-platform.md` describes the scheduler.

## After a deploy

**Run `flask reindex-posts` once after the deploy that brought subscriber-only posts, and after any later deploy that changes what a post's search document holds.** It MUST run: the search keeps a post only when its document says who may read it, so until the command has run, search returns nothing for every post indexed before the deploy. It needs `ELASTICSEARCH_URL` (it exits 1 without it), prints `posts_reindexed: <count>` of the documents it actually wrote, and works in batches of 500. An Elasticsearch error stops only the batch it met: the other batches are still written, each failed batch is listed on stderr and the exit code is 1. Run it again until it exits 0; a repeat rewrites the same documents under the same ids. See [subscriber-posts.md](subscriber-posts.md).

## Seeding

`SEED_TEST_USER` defaults to `1` in `compose.yaml` and in the process runtime (`fleet.conf`), because those run against throwaway databases. With `APP_ENV=production` that default is a `ConfigError`, so set `SEED_TEST_USER=0` explicitly when you start production through either of them. The cluster image does not set it, so it is already off there.
