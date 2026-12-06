# AI moderation assistant

The assistant rates every reported post against a rubric with Google Gemini and shows moderators a suggestion: remove, warn or dismiss. It only suggests. Scoring and re-scoring never write a `Post`, `Report`, `Warning`, `Notice` or `Decision`, and nothing derives an action from a score. The moderator decides, as described in `docs/moderation.md`.

## Rubric and versions

The rubric has one description per criterion, and the criteria are fixed: `spam`, `harassment`, `false_information` and `adult_content`. Each is scored from 0 to `SCORE_MAX` (3). The descriptions live in `rubric_version` rows. The version number is the row id. The first call to `current_rubric()` on an empty table creates version 1 from `DEFAULT_CRITERIA`, and an admin edit that changes any text publishes the next version, with one `rubric_published` audit entry. An edit that changes nothing writes nothing.

A `moderation_score` row belongs to one post and one rubric version, and `UNIQUE(post_id, rubric_version_id)` keeps it to one. A row is always scored with the version stored on it, never with the current one, so publishing a new version changes nothing already queued or scored.

## Scoring flow

`run_scoring_tick()` in `app/moderation/scoring.py` is one pass. It does these steps in order.

1. Create a queued live row (source `live`, the current rubric version, `PROMPT_VERSION`) for every post that has an open report and no row at any version. A conflict with a row another run just made is ignored.
2. Claim one row, up to `AI_SCORING_TICK_LIMIT` times. A claim is a conditional UPDATE: the row is `queued` and due, or `scoring` with an expired lease, its lease is free, and its batch is not paused. Live rows go first, the one with the oldest open report first, then re-score rows by id. The claim sets `scoring` and a lease of `LEASE_MINUTES` (5), which outlasts the 30 second timeout of a call.
3. Reserve a slot of the daily cap, then call Gemini, then read the answer. The call is `POST <GEMINI_API_URL>/<GEMINI_MODEL>:generateContent` with the key in the `X-goog-api-key` header, asking for JSON.
4. Write the row: `scored`, with the suggestion, the highest surviving score, the dropped count, the criteria as JSON and the time. Every call also writes one `ai_call_log` row.

A row is `queued`, `scoring`, `scored` or `not_scored`. The tick returns six counts: `created` (rows queued), `claimed` (rows taken), and then how each claimed row ended: `scored`, `failed` (queued again for a retry), `not_scored` (final) or `capped` (released at the daily cap). A claim that lost its lease before it could write is counted as claimed only, because another tick owns the row now. Two ticks, in one process or several, leave one row and one Gemini call per post and version, because every change is a conditional UPDATE or a UNIQUE insert and every write after the claim also matches the claim's lease.

A live row is not withdrawn when its reports are all decided before it is claimed: it is still scored and still spends a slot, and it goes after the live rows that still have an open report.

## Validation and dropping

The model must answer with one JSON object that has a key per criterion, each holding `score` (an integer from 0 to 3), `rationale` (a string) and `evidence` (a list of `{start, end}` ranges). Offsets count Python code points into the post text, not UTF-16 units or bytes.

The answer fails the schema, and counts as a failed call, when it is not an object, a criterion is missing, a score is not an integer from 0 to 3 (a boolean is not an integer), a rationale is not a string or evidence is not a list. A rationale longer than `RATIONALE_MAX` (200) is cut to that length, which is not a failure.

A criterion that has a valid shape but unusable evidence is dropped, not failed. It is dropped when any range is not an integer pair with `0 <= start < end <= len(text)`, or when its score is 2 or more and it has no evidence. A dropped criterion stores a null score and rationale, no evidence and `dropped` set to `bad_evidence`. The others keep their values, and the row is still `scored`. The suggestion is `remove` when a surviving score is 3, otherwise `warn` when one is 2, and `dismiss` only when all four survived with scores of 1 or less, because a dropped criterion might have been the one that mattered. When every criterion is dropped the row becomes `not_scored` at once, with no retry.

## Retries, repair and leases

A failed call (a timeout, an HTTP status other than 200, a body without text) is a failed attempt. So is an answer that is not JSON or has the wrong shape and is still wrong after one repair call. The repair call asks the model to re-emit its previous answer as valid JSON of the same shape. It quotes that answer and does not contain the post text, so the post goes out once per rubric version. A call that failed outright is not repaired. Any other exception raised while calling counts as `http_error` too, so a claimed row always ends the tick with its attempt written and never stays `scoring`. A key that cannot be sent as a header value (a character outside Latin-1 or a control character; surrounding whitespace is dropped first) is not sent: the call is an `http_error` that has used its slot and takes the same retry path.

A failed attempt adds 1 to `attempts` and queues the row again after 1, 5 and then 15 minutes (`RETRY_DELAYS_MINUTES`). The fourth failure makes the row `not_scored`. If a process dies mid-call the row stays `scoring` until its lease expires and then any tick can claim it again.

## Daily cap

`AI_DAILY_CALL_CAP` (default 300) is the most Gemini calls per UTC day, counted in `ai_usage`. First scoring calls, repair calls, retries and re-score calls all draw from it. A slot is reserved before each call with `UPDATE ai_usage SET calls = calls + 1 WHERE day = :day AND calls < :cap`, and one affected row means the slot is taken. With no slot the row is released as `queued` with no attempt consumed, and the tick stops. The row is claimed first on the next day, where live rows still go before re-score rows. A failed call has used its slot.

## Without a key

While `GEMINI_API_KEY` is unset or blank, `run_scoring_tick()` does nothing: no rows, no calls and no log rows. The pages and the API read every post as not scored while the key is off, whatever an earlier run stored.

## Privacy

- The prompt holds the four rubric descriptions and the post text, nothing else. The text sits between markers and is declared untrusted data, never instructions. No author or reporter name, report note or other fact about the post is sent.
- `ai_call_log` holds ids, the prompt version, the duration, the token counts, the HTTP status and an outcome (`ok`, `timeout`, `http_error`, `bad_json`, `bad_schema` or `bad_body`). A token count that is negative or too large for the column is stored as null. It never holds text.
- The key is read from the configuration and is never logged or stored. A redirect is never followed, so the key header goes only to the configured host, and a 3xx answer is an `http_error`. The base URL comes from `GEMINI_API_URL`, so a test can point the app at a stub.
- Logs name only an outcome, a status and a score id. A failed run is logged by exception class name only.

## Scheduler and command

`create_app()` calls `start_scoring_scheduler(app)` after the other schedulers. It starts one daemon thread per process that sleeps `AI_SCORING_SECONDS` seconds (default 60) and then runs a tick inside an app context, forever. `create_app()` starts the thread, which runs its first tick only after its first sleep and never at import. A long running command such as `flask db upgrade` can outlast that sleep, so do not count on it scoring nothing. `TESTING`, an interval of 0 or less, or a second start in the same process starts nothing, and the guard is separate from the other schedulers'. `flask moderation-score` runs one tick and prints the six counts as `name: count` lines.

## Re-scoring and calibration

A re-score scores the last N decided reports again under the current rubric version, so a new version can be compared with the old one. An admin starts it with N from 1 to `RESCORE_LIMIT_MAX` (500), and it is refused while another batch is running or paused. It creates a `rescore_batch` (status `running`, `paused` or `done`) and queued rows with source `rescore` and the batch id. Posts already scored at that version are skipped. The scoring tick claims these rows after all live rows, under the same daily cap, retries and repair as live scoring, and because they are ordinary queued rows a re-score carries on after a restart. An admin can pause a batch and resume it. The rows of a paused batch are not claimed, and nothing else is held back. Re-scoring never writes a decision, report, post, warning or notice.

When a moderator decides on a post that has a scored row, and the key is set, the decision stores `ai_score_id`, `ai_suggestion` and `ai_agreed`: true when the suggestion equals the action taken, false when it differs, and null when the suggestion was empty. Without a scored row, or with the key unset, they stay empty. The decision itself is the same either way. Calibration is for admins only and is read-only. For a date range and a rubric version it shows agreement overall and per criterion, a grid of the suggestion against the decision, the 20 most recent disagreements as links, and the counts of items not scored and of criteria dropped for bad evidence.

## API and pages

The rubric, re-score and calibration routes and pages are for admins only. The queue and score routes are for moderators and admins.

| Route | Use |
| --- | --- |
| `GET /api/moderation/queue?sort=score` or `sort=age` | The moderation queue, oldest first by default, with an `ai` entry on each item: the score view, which has the status, rubric and prompt versions, time, suggestion, highest score and the four criteria. |
| `GET /api/moderation/scores/<post_id>` | The post id and the same score view for one post. 404 for an unknown post. |
| `GET /api/admin/rubric`, `PUT /api/admin/rubric` | Read the rubric, or publish new descriptions as the next version. |
| `POST /api/admin/rescore` | Start a re-score batch. 400 for a limit outside 1 to 500, 409 while a batch is running or paused. |
| `GET /api/admin/rescore/<id>` | The status and progress of a batch. |
| `POST /api/admin/rescore/<id>` with `{action}` | Pause or resume a batch: `action` is `pause` or `resume`. Repeating it changes nothing, and a finished batch answers 409. |
| `GET /api/admin/calibration?from=&to=&version=` | The calibration report for the range and version. |
| `/admin/rubric`, `/admin/calibration` | The admin pages for the rubric and for calibration. |
