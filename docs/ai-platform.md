# AI platform

Three small modules are shared by every feed and creator feature that calls Gemini or runs in the background: `app/gemini.py`, the one Gemini client, `app/usage.py`, atomic usage counters, and `app/jobs.py`, a job registry with a scheduler. They have no web routes. `app/ai.py` (Improve with AI) and `app/moderation/gemini.py` (the moderation scorer) are separate and stay as they are.

## The Gemini client

`gemini_enabled()` is true when `GEMINI_API_KEY` is set to something other than blanks.

`call(prompt, *, feature, user_id=None, json_mode=False, timeout=60, prompt_version=None)` sends one request and returns a `GeminiResult` with the `text`, the `http_status` and the `prompt_tokens` and `output_tokens` the answer reported (or `None`). The request is `POST <GEMINI_API_URL>/<GEMINI_MODEL>:generateContent` with the key in the `X-goog-api-key` header and the body `{"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"thinkingConfig": {"thinkingBudget": 0}}}`. In JSON mode `generationConfig` also has `"responseMimeType": "application/json"`. The text is read from `candidates[0].content.parts[0].text`. A redirect is not followed, so the key never goes to another host. Gemini can take 30 to 50 seconds, so a caller that waits on it in a web request needs a working state and a client timeout above the 60 seconds of the default.

Without a key `call` raises `GeminiUnavailable` and sends nothing. Every other failure is a `GeminiError` whose `outcome` says what happened, with the upstream status in `http_status` when there was one:

| Outcome | When |
| --- | --- |
| `timeout` | The call ran out of time. |
| `http_error` | A connection failure, any status other than 200 (a redirect included) or any other exception while calling, such as a key that cannot go in a header (characters outside Latin-1, a control character). |
| `bad_body` | A 200 with no text at `candidates[0].content.parts[0].text`: not JSON, a missing path, a text that is not a string or a blank one, or a body that cannot be read at all (one nested too deeply to parse, for instance). |
| `bad_schema` | Only from `generate_json`, see below. |

`generate_json(prompt, validate, *, feature, user_id=None, timeout=60, prompt_version=None, repair=True)` calls in JSON mode and returns what `validate(parsed_json)` returns. `validate` returns the cleaned object or raises `ValueError`; any other exception it raises (a `TypeError` or `KeyError` from indexing a model answer that is a list or a string) counts the same, so a validator does not have to guard every access. A ```` ```json ```` fence around the answer is stripped before it is parsed. When the answer is not JSON, or `validate` refuses its shape, one repair call is made with the same prompt and a note asking for only the JSON; if that answer is bad too, `GeminiError('bad_schema')` is raised. A valid first answer makes exactly one call. With `repair=False` there is no second call. A timeout, an HTTP error or a bad body is never repaired and goes straight to the caller.

Every call that reaches the network writes one `gemini_call` row: the feature, the user, the prompt version, how long it took, the token counts, the status and the outcome (`ok`, or one of the outcomes above; the call whose answer failed validation is `bad_schema`). There is no column for the prompt or the answer. `call` and `generate_json` commit the caller's session, on every path: the row is committed at once, together with whatever else the session holds, so call before staging changes you may still drop. The row is written under a savepoint, so a row that cannot be written is logged by class name, never fails the call and never takes the caller's staged work with it.

The log names only an exception class, an outcome and a status. An exception's message and the upstream body can repeat the request URL and with it the key, so neither is logged, stored or put in a `GeminiError`.

## Usage counters

`reserve(scope, subject_id, cap, window)` counts one use of `scope` by `subject_id` in the current window and returns `True`, or returns `False` without counting when `cap` is already reached. `used(scope, subject_id, window)` says how many uses the current window has. A scope with no subject of its own passes 0. The window is `hour`, `day` or `month`, and it rolls over at the UTC boundary: the counter of a window is the row of its bucket (`hour:2026-12-06T10`, `day:2026-12-06`, `month:2026-12`), so a new window starts at 0 and nothing needs resetting. An unknown window raises `ValueError`, and so does a blank or missing scope, a scope longer than 32 characters or a subject that is not an integer; all of that is checked before the session is touched. A `cap` below 1 always answers `False`.

A reserve creates the counter row with `INSERT ... ON CONFLICT DO NOTHING` and then takes the slot with one conditional UPDATE (`count < cap`), so two callers racing for the last slot cannot both get it, in one process or several. `reserve` commits the caller's session, with whatever the caller has staged in it, on every path that returns: when it counts, when the cap is reached and when the cap is below 1 alike. The slot is therefore taken for good even when the caller later fails, so reserve before the work it pays for and before staging changes you may still drop. Nothing is ever rolled back by `reserve`: after a database error the session is left as it is for the caller to roll back. Old buckets stay in `usage_counter`.

## Background jobs

`register_job(name, fn, seconds)` registers a job: `fn(now=None)` returns a dict of counts or `None`. It commits itself and must be safe to repeat, through conditional UPDATEs or UNIQUE keys: what the registry guarantees (below) is no overlap and about one run per interval, not exactly one. `fn` can also be a dotted path `module:attr`, imported when the job runs, and `seconds` can also be the name of a config key. The scheduler reads that key on every poll, so a change takes effect without a restart; it reads it once more at start to decide whether there is a job to run and how often to poll. Registering a name again replaces the job. A name is at most 32 characters, the width of `job_run.name`.

Six jobs of the feed are registered, each with its interval key and entry point (the eleven jobs of the creator economy are in `docs/platform.md`):

| Job | Key (default seconds) | Entry point |
| --- | --- | --- |
| `trending` | `TRENDING_JOB_SECONDS` (300) | `app.feed.trending:trending_job` |
| `for_you` | `FOR_YOU_JOB_SECONDS` (600) | `app.feed.for_you:for_you_job` |
| `digest` | `DIGEST_JOB_SECONDS` (60) | `app.digest.jobs:digest_tick` |
| `articles` | `ARTICLES_JOB_SECONDS` (60) | `app.articles.publish:articles_job` |
| `agents` | `AGENTS_JOB_SECONDS` (60) | `app.agents.drafting:agents_tick` |
| `practice` | `PRACTICE_JOB_SECONDS` (60) | `app.practice.jobs:practice_job` |

`run_job(name, now=None)` runs one job once and returns what it returned. It first takes the lease of the job in its `job_run` row with one conditional UPDATE, and returns `None` without running when another runner holds it. The lease lasts 10 minutes, so a runner that died frees the job by itself, and it is released when the job ends, on every path: the session is rolled back first (a job commits what it means to keep, and one that left the session failed, on Postgres after a swallowed integrity error, cannot hold the lease), and a job that raises, even with `SystemExit`, releases it too. Two runs one after the other both run. The row also keeps when the job last started and finished and, after a failed run, the exception class name in `last_error` (never the message). A job that raises gives up its lease and the exception reaches the caller. An unknown name raises `KeyError`; `list_jobs()` has the names, in the order they were registered.

`start_job_scheduler(app)` is called by `create_app()`. It starts one daemon thread per process that wakes every few seconds (at most 5) and runs each job whose interval has passed, one after the other, inside an app context. A job first runs one interval after the thread first saw it. A job whose interval is 0 or less does not run on its own, and the thread does not start under `TESTING`, when no job has an interval above 0, or when this process already runs one. A failed job is logged by exception class name only and the loop goes on.

Several processes each run a thread (gunicorn workers, or the web process and a `flask jobs run`), each with its own timer. What is guaranteed: no overlap, because only the holder of the lease runs a job, and at most about one run per interval across all processes, because the scheduler takes the lease only when the job's `last_started_at` in `job_run` is at least one interval old, a second less so that a clock a hair behind does not cost a whole interval. Both are decided in the one conditional UPDATE that claims the lease, so two processes cannot both pass. What is not guaranteed: that a job runs exactly once, or that a due job runs on time (a process that skips it tries again one interval later). Jobs must still be idempotent. As with the other schedulers, a long running command such as `flask db upgrade` can outlast the first interval, so do not count on a job not having run.

`flask jobs list` prints one line per registered job: its name, `interval=` in seconds (0 means it does not run on its own), `last_started=` and `last_finished=` in UTC from its `job_run` row and `last_error=` with the class name of the last failure, each `-` when there is none.

`flask jobs run <name>` runs one job once, whatever its interval and without looking at its last start: only a held lease stops it. It prints the job's counts; `<name>: done, it returned no counts` when the job returned nothing; `<name>: not run, another runner holds it` when it did not run (exit 0 for both); and `<name>: failed (<ClassName>)` with exit status 1 when the job raised, with no traceback (the lease is released and `last_error` is noted). A name that is not registered exits with 2. In code, `attempt_job(name, now=None, interval=None)` returns `(ran, result)`, which is how the command tells those cases apart; `run_job` returns only the result.
