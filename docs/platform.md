# Platform runtime of the creator economy

The creator economy features (audio rooms, subscriptions and tips, sponsored posts, creator analytics, lists and collections) run on the platform that `docs/ai-platform.md` describes: the one Gemini client in `app/gemini.py`, the usage counters in `app/usage.py` and the job registry and scheduler in `app/jobs.py`. None of that is built a second time. This page covers what the creator economy adds to it: file storage in `app/storage.py`, the eleven jobs it registers, and how it uses Gemini and the counters. Everything here has no web routes of its own.

## Stored files

`app/storage.py` keeps files for a user, such as a finished analytics export. The bytes live in the `stored_file` table as a `LargeBinary`, the way the image of a direct message does, together with the kind of file, its owner, its filename, its content type, its size in bytes and when it was stored. When a user is deleted their files go with them.

`put(kind, owner_id, filename, content_type, data)` stores `data` and returns the `StoredFile` row, flushed so that it already has its id. It raises `ValueError`, and stages nothing, for an argument no row can hold: a kind longer than 32 characters, a filename longer than 255, a content type longer than 100 or one without a slash, any of those three blank or holding a control character (a filename ends up in a response header), an owner that is not a positive integer, or data that is not bytes (`bytearray` and `memoryview` are accepted and stored as bytes). `get(id)` returns the row or `None`. `delete(id)` removes the row without loading its bytes and returns `True`, or returns `False` when there was no such file.

`put` checks only the shape of its arguments. It does not check that the owner exists: a missing owner is not refused by `put` itself but by the foreign key, which raises `IntegrityError` at the flush `put` makes (on Postgres; sqlite does not enforce foreign keys unless asked to), so callers pass the id of the signed-in user, or of a user they just loaded. It also sets no cap on the size of `data`, so the caller caps it before calling `put`.

`put` and `delete` do not commit. The caller commits, in the same transaction as the row that points at the file, so a failed job leaves neither a file nobody points at nor a pointer to a file that is gone. This is the reverse of `gemini.call` and `usage.reserve`, which commit the caller's session.

An id that no row can have, which means anything but an integer from 1 to 2^63 - 1 (so also 0, a negative number, a bool, a string and a huge number that sqlite would raise on), finds no file: `get` gives `None` and `delete` gives `False`, never an error. A route that reads a file by an id from its URL answers 404 for those, like for a file that does not exist.

### Signed links

`signed_token(file_id, user_id, ttl=86400)` returns a URL-safe token that lets `user_id` read file `file_id` for `ttl` seconds, a day by default. `read_token(token, user_id)` returns `(file_id, user_id)` for a good token and `None` for every other thing. `user_id` is required: it is the signed-in user, and there is no way to read a token without saying who is reading. A token is refused when:

- it is not a token at all (not a string, empty, longer than 512 characters, or text that was never signed);
- its signature does not match, because it was changed or was signed with another `SECRET_KEY` or for another purpose;
- it has expired: the expiry is kept in whole seconds, rounded up, so a token is good for `ttl` seconds after it was made and, by the rounding, for less than a second more, never for less;
- the token was made for someone other than `user_id`;
- `user_id` is not an id (`None`, 0, a negative number, a bool, a string or a number beyond the database range), so a visitor who is not signed in never passes a token, valid or not.

`read_token` never raises on a bad token. The token carries its own expiry, so nothing is stored for it and nothing can be revoked before it runs out; deleting the file is how a link is ended, because the token does not say whether the file still exists. A download route must require login before it calls `read_token` (`login_required` on the view, so a visitor is sent to sign in and never reaches the token), then reads the token with the signed-in user's id as `user_id`, loads the file with `get`, and answers 404 for each refusal alike, so that a caller cannot tell a wrong user from an expired link or a missing file. The refusal of a missing `user_id` is the second line of defence, not the first. Never log a token or put one in an error message: it is a bearer credential until it expires. `signed_token` raises `ValueError` for an id no row can have and for a `ttl` below one second or one that is not a whole number.

## Jobs

The creator economy registers eleven jobs next to the six of the feed. Each runs `fn(now=None)`, returns a dict of counts and is safe to run again, as `docs/ai-platform.md` says of every job. The entry point is a dotted path, imported when the job runs, so a module that is not filled in yet or is broken cannot stop the app from starting.

| Job | Key (default seconds) | Entry point |
| --- | --- | --- |
| `rooms_tick` | `ROOMS_TICK_JOB_SECONDS` (60) | `app.rooms.jobs:rooms_tick` |
| `room_recaps` | `ROOM_RECAPS_JOB_SECONDS` (60) | `app.rooms.recap:room_recaps_job` |
| `chat_purge` | `CHAT_PURGE_JOB_SECONDS` (86400) | `app.rooms.chat:chat_purge_job` |
| `renewals` | `RENEWALS_JOB_SECONDS` (3600) | `app.creator.jobs:renewals_job` |
| `payouts` | `PAYOUTS_JOB_SECONDS` (300) | `app.creator.payouts:payouts_job` |
| `sponsor_offers` | `SPONSOR_OFFERS_JOB_SECONDS` (300) | `app.sponsor.offer_jobs:sponsor_offers_job` |
| `sponsor_pacing` | `SPONSOR_PACING_JOB_SECONDS` (300) | `app.sponsor.pacing:sponsor_pacing_job` |
| `analytics_rollup` | `ANALYTICS_ROLLUP_JOB_SECONDS` (900) | `app.analytics.rollup:rollup_job` |
| `analytics_purge` | `ANALYTICS_PURGE_JOB_SECONDS` (86400) | `app.analytics.jobs:purge_job` |
| `analytics_exports` | `ANALYTICS_EXPORTS_JOB_SECONDS` (60) | `app.analytics.exports:exports_job` |
| `analytics_insights` | `ANALYTICS_INSIGHTS_JOB_SECONDS` (3600) | `app.analytics.insights:insights_job` |

These names and entry points are fixed: the card that owns a module fills in the function that is already there and does not rename it. What each job does is described with the part that owns it, and `docs/environments.md` lists the keys. A key set to 0 or less turns its job off for the scheduler; `flask jobs run <name>` still runs it.

A job whose function is not filled in yet raises `NotImplementedError`. That is not a fault of the platform: the scheduler logs `background job <name> failed: NotImplementedError` once per interval, the job's `job_run` row shows the class in `last_error`, the other jobs run as usual, and the lease is released each time. The scheduler does not start under `TESTING`, so no test sees it.

## Gemini and usage counters

The creator economy has five Gemini features: `room_recap`, `tier_helper`, `sponsor_check`, `weekly_insights` and `list_suggest`, each called with `prompt_version='p1'`. The client does not keep a list of features: `feature` is a label of up to 32 characters that goes in the `gemini_call` row, so nothing has to be registered for a new one. A feature is called only through `gemini.call` or `gemini.generate_json`, never with a client of its own.

Without a key (`GEMINI_API_KEY` unset or blank) `gemini.call` and `gemini.generate_json` raise `GeminiUnavailable` before any request is made, so a feature checks `gemini_enabled()` first and shows its fallback. The log names only an exception class, an outcome and a status: the key and the prompt are never in it, nor in any `gemini_call` row. A feature that is paid for per use reserves a slot with `usage.reserve(scope, subject_id, cap, window)` before it calls Gemini; the scope is at most 32 characters and the window is `hour`, `day` or `month`.
