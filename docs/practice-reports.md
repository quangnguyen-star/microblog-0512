# Practice interview rooms: scoring, reports, sharing and the quota

This page covers the second half of `app/practice/`: what happens to a room once it is completed. The first half (opening a room, the turns, the plan and the bank) is in `docs/practice-rooms.md`. The modules here are `scoring.py`, `report.py`, `share.py`, `quota.py`, `summary.py` and `jobs.py`. Like the engine they have no web route: the pages and the API call these functions, and every function that writes commits once and raises `PracticeError` (a `ServiceError`: a `status` and a lazy `message`; str() a message only inside a request).

## The report

Completing a room adds a `practice_report` row, `pending`. The row has a unique room, so a room has one report, however often the job runs. `report.get_report(user, room_id)` is the owner's view of it: a dict with `status`, `message`, `overall`, `skills`, `strengths`, `improvements`, `answers`, `retryable` and the versions. A room that is not the caller's is a 404, an administrator's included; an id that cannot be a room (not an integer, 0, over 2^63 - 1) is a 404 too. An open room is a 409 ("finish the room first") and an abandoned one a 404: it never gets a report.

| `status` | Meaning | `message` |
| --- | --- | --- |
| `pending` | Waiting for the job, or being retried | "Your report is being prepared." |
| `ok` | Scored | none |
| `unavailable` | There was no Gemini key when the job ran | "AI scoring unavailable" |
| `failed` | 3 attempts got no usable answer | "This report could not be scored. You can try again." |

For every status `answers` holds the candidate's own answers grouped by skill, in the order the skills were chosen: `[{skill, label, answers: [{number, question, text, follow_up}]}]`. An `unavailable` report is exactly that: the message and the answers. `retryable` is true for `failed` and `unavailable`.

An `ok` report has, for each skill, `{skill, label, score, rationale, evidence, note}`: a score of 1 to 5 with a rationale and the numbers of the answers it rests on, or no score and `note` "Not enough evidence" when none of the turns Gemini cited is an answer of the room. `strengths` and `improvements` are lists of `{text, turns}`. `overall` is the mean of the scored skills with one decimal, or `None` when no skill was scored.

`practice_report.overall` is an integer column and a second migration is not allowed, so it holds the mean in tenths (3.7 is 37, `report.OVERALL_SCALE`, rounded half up); `get_report` and the other views give the number with one decimal. `skills_json` holds `{skill, score or null, rationale or null, evidence}` for every skill of the room, `strengths_json` and `improvements_json` hold `{text, turns}`. `plan_version` is the room's; `prompt_version` is the scoring prompt's (`s1`) once the report is scored. A `gemini_call` row of the scoring (feature `practice_score`) has timing, token counts and the outcome, never text.

## Scoring

`scoring.score_pending(now=None, clock=None, seconds=240)` is the scoring half of the job and returns the counts of the run: `recovered`, `scored`, `unavailable`, `failed`, `retry`, `capped`, `deferred`, `lost` and `errors`. It takes the pending reports one at a time, oldest first (20 a run):

1. **No key** (`gemini_enabled()` is false): the report becomes `unavailable`. No attempt is used and no usage slot is spent.
2. **Claim**: one conditional UPDATE, `attempts = attempts + 1 WHERE status = 'pending' AND attempts = <the value just read>`, committed. Only one runner wins an attempt, and a report has 3 at most.
3. **Nothing to judge**: when no answer of the room has content (every one is "(no answer: time ran out)"), the report is `ok` with every skill unscored and Gemini is not asked.
4. **Ask**: the prompt (`Task: practice scoring.`) quotes the role and the transcript as JSON data and names the skills of the room. Each call needs time in the run's budget and a slot of the user's allowance (`SCORE_CALLS_PER_DAY`, 12 a day, counted with `usage.reserve` under the scope `practice_score`). No transaction is open while a call is out: the transcript is read as plain values first and the session is rolled back right before the call (`usage.reserve` and `gemini.generate_json` commit the caller's session).
5. **Validate** (`validate_scores`), described below. An answer that is not of the shape asked for gets **one** repair call (the same prompt and `gemini.REPAIR_NOTE`), which needs its own time and slot.
6. **Write**: one conditional UPDATE that only applies while the row is still that pending attempt. A run that lost the row (a retry or a recovery moved it meanwhile) writes nothing and counts `lost`. A scored report notifies its owner (`practice_report_ready`, `{room_id}`).

An attempt that got no usable answer (a failed call, or an answer that is still bad after the repair) leaves the report `pending` for the next run, and the third one makes it `failed`: it is never dropped. A report that finds the user's daily allowance spent, or the run out of time before its first call, gives the attempt back (`capped`, `deferred`) and waits. A repair that cannot be made for the same reasons counts as a failed attempt, since the first call was made.

**The run's budget.** A run counts `seconds` of wall-clock time on `clock` (a monotonic clock a test can inject; `app.practice.budget.Budget`). Each call gets the time left up to 60 seconds; a report that has less than 5 seconds left is deferred with the rest. The job lease is 600 seconds, so a run never outlives its lease.

**Recovery.** Every run starts with `recover(now)`: a completed room that has no report gets one (`INSERT ... ON CONFLICT DO NOTHING` on the unique room), and a `pending` report with all 3 attempts used, which a run that died on its last attempt leaves, becomes `failed`. That is safe because a run holds the job lease and is shorter than it, so no other run is scoring when one starts. A report that raises is logged by class name and counted as an `error`: its attempt is spent, so one that always raises ends `failed`, and it never stops the ones behind it.

**Validation.** Gemini answers `{"skills": [{skill, score, rationale, evidence}], "strengths": [{text, turns}], "improvements": [{text, turns}]}`. The answer is refused (and repaired once) when it is not JSON of that shape, names a skill the room did not choose, scores a skill twice or leaves one out, or gives a score that is not a whole number from 1 to 5 or a rationale that is blank, longer than 500 characters or has a link, for a skill that has evidence. Text has NUL, invisible and control characters taken out and is one line. A link is a scheme (`https://`, `ftp://`), `www.`, `mailto:`, `javascript:` or `data:`. What is dropped, not refused:

- A **turn that is not citeable** is removed from a skill's `evidence`: only the numbers of the candidate's answers that have content can be cited (not a question, not a turn that does not exist, not "(no answer: time ran out)"). A skill left with no evidence has no score and a note "Not enough evidence", and is left out of the overall; its score and rationale are not even read.
- A **strength or improvement that cites a missing turn, or none**, is dropped whole, as is one whose text is blank, over 300 characters or has a link. The first 3 that survive are kept.

## Retrying

`scoring.retry_scoring(user, room_id)` queues a `failed` report again with 3 fresh attempts, or an `unavailable` one once there is a key, and returns the pending report; the job takes it from there. Anything else is a 409. A failed report does not count toward the quota and a retry makes it count again, so a retry that would go over the quota is a 429.

## Sharing

`share.create_share(user, room)`, `revoke_share(user, room)`, `get_share(user, room)` and `share_as_post(user, room)` take the room or its id and look it up as its owner's (404 for anyone else, an administrator included). Only an `ok` report with an overall score can be shared (409).

A share is a `practice_share` row with a token from `secrets.token_urlsafe(32)` (256 bits, 43 characters) and the link `PUBLIC_BASE_URL + share.PUBLIC_PATH % token`, that is `/practice/shared/<token>`: the web card serves that path. A room has one live link: sharing twice returns the same one, and the room's row is locked (`SELECT ... FOR UPDATE`) while it is checked and inserted. Revoking sets `revoked_at` with one conditional UPDATE and makes the link a 404 for good (revoking a link that is not live is a 404); sharing again after a revoke issues a new token.

`share.get_public_report(token)` is what a visitor sees, or `None` (a 404) for a token that is not a token, is unknown or was revoked, or whose report is not `ok`. It holds `role`, `level`, `overall`, `skills` (`skill`, `label`, `score`, `note`) and `strengths` (their text), and never an answer, a question, a turn number, a rationale, an improvement or the owner.

`share_as_post` shares the report and posts, as the user, `My practice interview report: <role> <overall>/5 <url>` (`share.post_body`), at most 140 characters. When the role does not fit it is the role that is cut, with an ellipsis, or left out: never the link. The body carries the token, so a second call gives the same post, and sharing again after a revoke posts the new link. A user who may not post (`is_posting_blocked`) gets a 403 and no share is made.

## The quota

`quota.quota_status(user, now=None)` returns `{limit, used, remaining, month, resets_at}` and `quota.check_quota(user, now=None)` raises a 429 with the quota message when `used >= limit`. `create_room` does not look at the quota: the caller checks first. The two are not one transaction, so two rooms opened at the same moment can both pass the check.

The limit is 3 a month (`quota.DEFAULT_QUOTA`); `User.practice_quota` overrides it and 0 closes the door. A month is a calendar month in UTC and a room belongs to the month it was opened in. These count: an open room that was active in the last 30 minutes; a completed room whose report is not `failed` (pending, scored, or completed without AI, `unavailable`, and a completed room with no report row). An abandoned room does not count, and neither does a room that failed to score.

`quota.set_quota(admin, user, limit)` sets `User.practice_quota` (a whole number from 0 to 1,000, as a number or its digits, or `None` for the default) and audits `practice_quota_set` with `{limit, previous}`. Only an administrator may (403); a user that does not exist is a 404; a bad limit is a 400.

## The numbers for the pages

`summary.practice_summary(user, now=None, limit=50)` is the Practice page: the `quota` status, the user's newest `rooms` (id, role, level, status, language, length, created_at, report status, overall) and `scores`, one entry per skill with its `points` over time (`room_id`, `at`, `score`), oldest first. `summary.admin_counts(now=None, users_shown=50)` is the administrators' view and holds counts only: `rooms` and `reports` by state, the live `shares`, and for the users who used most of this month's rooms `{user_id, username, used, limit}`. It reads no answer, question, role or report text.

## The job

`jobs.practice_job(now=None, clock=None)` is the registered `practice` job (`PRACTICE_JOB_SECONDS`, 60): it runs `rooms.sweep_idle` and then `scoring.score_pending` and returns both sets of counts in one dict. The halves do not depend on each other: one that raises is logged by class name and does not stop the other, and the first error is raised once both have run, so the `job_run` row notes it.

## Tests

`test_practice_report.py` covers the above with a fake Gemini (`app.gemini.requests.post` patched), a `Clock` for `utcnow` and a `Ticker` for the monotonic clock. Rooms are opened with no key (so they come from the bank) and scored with the key set.
