# Moderation

Readers can report a post, moderators decide on the reports, and an author can appeal a removal. Most steps leave an audit row, and the ones that matter to a user also send a notice. The `audit_log` and `notice` tables are the exact record of what was written, and the two tables below list which step writes which. The workflow lives in `app/moderation/`. The web pages and the JSON API are thin callers of its services, which raise `ModerationError(status, message)` for a refusal. The web routes turn it into a 403, a 404 or a flash message, and the API turns it into `error_response(status, message)`.

The AI scoring assistant that suggests an action for each reported post is described in `docs/ai-moderation.md`.

## Roles and workflow

There are three kinds of user. A reader can report posts, appeal the removal of their own posts and read their own notices. A moderator (`User.is_moderator`) can also work the queue and review appeals. An admin (`User.is_admin`) can do everything a moderator can, and in addition grants and revokes the moderator role, reads the audit log, decides escalated reports, and is told when a report is overdue. `User.can_moderate()` is true for both a moderator and an admin.

1. A signed-in user reports a post that is not their own, with a reason and an optional note. A user can report a post once. Only a `visible` or `restored` post that is not hidden can be reported.
2. When a post has `AUTO_HIDE_REPORTS` open reports it is hidden at once and waits as `hidden_pending`.
3. A moderator opens the queue, which lists the posts with open reports, oldest report first. The queue never shows who reported. It leaves out the moderator's own posts and, for a moderator who is not an admin, escalated posts.
4. The moderator decides on a post with one of three actions, and the decision closes every open report on it. `dismiss` takes no action. `remove` takes a reason and an optional note and removes the post. `warn` records a warning against the author. A moderator cannot decide on their own post, and only an admin can decide on an escalated one.
5. A warning counts toward a block: `WARN_LIMIT` warnings within `WARN_WINDOW_DAYS` days stop the author posting for `BLOCK_DAYS` days.
6. The author of a removed post can appeal once, within `APPEAL_WINDOW_DAYS` days of the removal, with a note.
7. A moderator or admin who is neither the author nor the one who removed the post reviews the appeal. `restore` brings the post back and `uphold` keeps it removed.

## Rules and constants

All of these are in `app/moderation/rules.py`.

| Name | Value | Meaning |
| --- | --- | --- |
| `REPORT_REASONS` | `spam`, `harassment`, `false_information`, `other` | The reasons a report can give. `REASON_LABELS` holds their display names. |
| `DECISION_ACTIONS` | `dismiss`, `remove`, `warn` | The decisions a moderator can take. |
| `APPEAL_OUTCOMES` | `restore`, `uphold` | The outcomes of an appeal. |
| `REPORT_NOTE_MAX` | 300 | Longest report or decision note, in characters. |
| `APPEAL_NOTE_MAX` | 500 | Longest appeal note. An appeal needs a note. |
| `AUTO_HIDE_REPORTS` | 3 | Open reports that hide a post. |
| `TARGET_HOURS` | 48 | Age at which an open report is overdue. |
| `ESCALATE_HOURS` | 96 | Age at which an open report is escalated to the admins. |
| `APPEAL_WINDOW_DAYS` | 7 | Days after a removal in which an appeal is accepted. |
| `WARN_LIMIT` | 3 | Warnings that trigger a posting block. |
| `WARN_WINDOW_DAYS` | 30 | Window in which warnings are counted. |
| `BLOCK_DAYS` | 7 | Length of a posting block. |

## States

| Thing | Field | Values |
| --- | --- | --- |
| Post | `moderation_status` | `visible` (the default), `hidden_pending`, `removed`, `restored` |
| Report | `status` | `open`, `dismissed`, `actioned` |
| Appeal | `status` | `open`, `restored`, `upheld` |

A post goes from `visible` to `hidden_pending` when the threshold is reached. A `dismiss` or a `warn` decision returns a `hidden_pending` post to `visible`, and a `remove` decision sets it to `removed`, hides it and records the decision as `Post.removal_decision`. A restored appeal sets `restored` and shows the post again. A `restored` post can be reported again by users who have not already reported it, because the reporter and post pair is unique for good. An upheld appeal leaves it `removed`. The `hidden` flag stays set for `hidden_pending` and `removed`.

A decision closes the post's open reports as `dismissed` (for `dismiss`) or `actioned` (for `remove` and `warn`), and stamps `decided_at` and `decision_id` on them. Two moderators deciding at once cannot both win: the second finds no open report and is refused with 409. An appeal is decided the same way, once. The sweep sets `overdue_flagged_at` and `escalated_at` on open reports.

## Reported direct messages

A direct message is reported and decided separately from a post, in `app/messaging/reports.py`. The post flow above is not changed by it.

Only the other person in a conversation can report a message: the sender gets 403, so does anyone outside the conversation, and a deleted message is 404. The reason is one of `MESSAGE_REPORT_REASONS` (`spam`, `harassment`, `other`) and the note is at most `REPORT_NOTE_MAX` characters. A user reports a message once, and a second report is 409. Reports never hide a message and there is no overdue sweep or escalation for them.

Only an admin handles message reports. `can_handle_message_reports(user)` is the one place that decides it, and a moderator who is not an admin gets 403 on both message pages and sees no message section in `/moderation`. An admin never sees a report about a message they wrote.

The admin sees a list with one row per reported message: the sender, the reasons, the number of open reports and the age of the oldest. The list never shows message text or who reported. The admin reads the message itself on its own page, and only while it has an open report. The page shows that one message and never the conversation around it.

The admin decides with the same three actions as for a post, and the decision closes every open report on the message at once. A second decision is refused with 409.

- `dismiss` takes no action. The reporters get `message_report_dismissed`.
- `remove` takes a reason from `MESSAGE_REPORT_REASONS` and an optional note. It marks the message deleted (`deleted_at`, `deleted_by_id` set to the admin) but leaves its content in place until the retention purge. The sender gets `message_removed` and the reporters `message_report_actioned`.
- `warn` records a `Warning` for the sender, with no decision attached. The sender gets `message_warned` and the reporters `message_report_actioned`. A warning counts toward the same `WARN_LIMIT` in `WARN_WINDOW_DAYS` days as a post warning does, and reaching it sets the existing posting block. The block does not stop the user from sending messages.

A decision writes `message_decision_dismiss`, `message_decision_remove` or `message_decision_warn`, and a warning also writes `warning_issued`. No notice, flash or page names a reporter. The audit log does show the actor of `message_report_filed`, as it does for `report_filed`.

## Notices and audit

A notice (`Notice`) is a row for one user with a `kind`, an optional post and a small JSON `data` object. The notice kinds are in `NOTICE_KINDS`.

| Kind | Goes to | Data |
| --- | --- | --- |
| `post_removed` | The author, on a `remove` decision | `reason`, `note` |
| `user_warned` | The author, on a `warn` decision | none |
| `posting_blocked` | The author, when the warning limit is reached | `until`, a naive UTC isoformat string with no offset |
| `posting_unblocked` | The user, when the sweep ends a block | none |
| `report_actioned` | Each reporter, after a `remove` or `warn` decision | none |
| `report_dismissed` | Each reporter, after a `dismiss` decision | none |
| `post_restored` | The author, when an appeal is restored | none |
| `appeal_upheld` | The author, when an appeal is upheld | none |
| `report_overdue` | Every admin, once per overdue episode, from the sweep | none |
| `message_removed` | The sender, on a `remove` decision about a message | `reason`, `note` |
| `message_warned` | The sender, on a `warn` decision about a message | none |
| `message_report_actioned` | Each reporter, after a `remove` or `warn` decision about a message | none |
| `message_report_dismissed` | Each reporter, after a `dismiss` decision about a message | none |

Most steps write an `AuditLog` row through `AuditLog.record(actor, action, post, target, **detail)`. A system step has no actor. The audit actions are in `AUDIT_ACTIONS`. The overdue flag sends `report_overdue` notices and writes no audit row. A report filed, an auto-hide, an appeal filed, an escalation and a moderator grant or revoke write an audit row and send no notice.

| Action | Written when | Actor |
| --- | --- | --- |
| `report_filed` | A report is filed | The reporter |
| `post_auto_hidden` | The report threshold hides a post | System |
| `decision_dismiss`, `decision_remove`, `decision_warn` | A moderator decides | The moderator |
| `warning_issued` | A `warn` decision records a warning | The moderator |
| `posting_blocked` | The warning limit blocks an author | System |
| `posting_unblocked` | The sweep ends a block | System |
| `appeal_filed` | An author appeals | The author |
| `appeal_restored`, `appeal_upheld` | A moderator decides an appeal | The moderator |
| `report_escalated` | The sweep escalates a post's reports | System |
| `moderator_granted`, `moderator_revoked` | An admin changes the role | The admin |
| `message_report_filed` | A direct message is reported | The reporter |
| `message_decision_dismiss`, `message_decision_remove`, `message_decision_warn` | An admin decides on a reported message | The admin |

Audit immutability is enforced by ORM flush listeners and by having no edit or delete route, and nowhere else. `app/models.py` listens for `before_update` and `before_delete` on `AuditLog` and raises `ValueError`. There is no Postgres trigger, so a bulk SQL statement run through the session, or SQL run directly against the database, can still change a row.

## Web routes

| Endpoint | Method and path | What it does |
| --- | --- | --- |
| `main.report_post` | GET and POST `/post/<id>/report` | The report form for a signed-in user. |
| `main.appeal_post` | POST `/post/<id>/appeal` | Files an appeal for the author of a removed post. |
| `main.moderation_queue` | GET `/moderation` | The queue, for moderators, oldest report first or, with `?sort=score` (an unknown value means age), highest AI score first. Each row shows the AI suggestion. It also lists the appeals the viewer may review, and is the only web entry to appeals. For admins it ends with a "Message reports" section. |
| `main.moderation_post` | GET and POST `/moderation/post/<id>` | One reported post, its AI suggestion and the decision form. |
| `main.moderation_appeal` | GET and POST `/moderation/appeal/<id>` | One appeal and the outcome form. |
| `main.report_message` | GET and POST `/messages/message/<id>/report` | The report form for the recipient of a direct message. |
| `main.message_reports` | GET `/moderation/messages` | The reported messages, for admins only. |
| `main.moderation_message` | GET and POST `/moderation/message/<id>` | One reported message and the decision form, for admins only. |
| `main.notices` | GET `/inbox` | The signed-in user's notices, newest first. Opening it marks them read. |
| `main.user_list` | GET `/users` | All users, for admins, with the moderator buttons. |
| `main.grant_moderator`, `main.revoke_moderator` | POST `/user/<username>/make_moderator` and `/remove_moderator` | Change the role. Admin only. |
| `main.audit_log` | GET `/audit` | The audit log with filters, for admins. |
| `main.transparency` | GET `/transparency` | Public monthly counts from `monthly_stats()`: reports by reason, decisions by outcome, share decided within `TARGET_HOURS`, median hours to a decision, appeals received and restored. It holds no names and no post text. |
| `main.ai_calibration` | GET `/admin/calibration` | Admins only. How often the AI suggestion matched the decisions made between two dates, from `calibration_report()`: scored and not scored counts, criteria dropped, agreement overall and per criterion, a grid of suggested against decided, and the 20 newest disagreements as links. `from`, `to`, `version` and `compare` are query fields; a chosen `compare` version is shown in a second column over the same decisions. A bad date or version re-renders the form with the message and status 400. It writes nothing and shows no post text and no names. |
| `main.ai_rubric` | GET and POST `/admin/rubric` | Admins only. The rubric page: the current version, one textarea per criterion, the version history and the re-score panel. A POST with the four texts publishes them (a form that sends only some criteria changes only those) and flashes "Rubric published as version N.", or "No changes to publish." when nothing differs. A blank or over-long text, or a version taken by a concurrent publish, flashes the reason and shows the page again. 200 for the page, 302 back to it after a POST, 403 for anyone who is not an admin. |
| `main.ai_rescore_start` | POST `/admin/rescore` | Admins only. Field `limit`. Starts a re-score and redirects to `/admin/rubric` with "Re-score started.", or "Nothing to re-score for this rubric version." when the batch is done at once. A limit that is not a whole number from 1 to 500 (400) or a batch that is already running or paused (409) flashes the message and redirects the same way. 403 for anyone who is not an admin. |
| `main.ai_rescore_status` | GET `/admin/rescore/<id>` | Admins only. The status of a batch as JSON, with the keys of `rescore_status()`, for `app/static/ai_rescore.js` to poll over the session. 200, 403 for anyone who is not an admin, 404 for a batch that does not exist (any id above 2147483647 included). |
| `main.ai_rescore_control` | POST `/admin/rescore/<id>` | Admins only. Field `action`, `pause` or `resume`. Redirects to `/admin/rubric` with "Re-score paused." or "Re-score resumed."; repeating the action changes nothing. A bad action (400) or a batch that is already done (409) flashes the message and redirects the same way. 403 for anyone who is not an admin, 404 for a batch that does not exist. |

## API endpoints

All of these are under `/api` and need a bearer token from `POST /api/tokens`. A request without one gets 401. Errors have the shape `{"error": "<status text>"}`, with a `message` added when the service gave a reason. Timestamps are timezone-aware ISO 8601 strings, except `data.until` in a `posting_blocked` notice, which is a naive UTC string with no offset. A body that is not a JSON object is a 400 wherever a body is read. No response names a reporter.

| Endpoint | Success | Errors |
| --- | --- | --- |
| `POST /api/posts/<id>/report` with `{reason, note?}` | 201 `{id, post_id, reason, note, status, created_at}` | 400 bad reason or note, 403 own post, 404 missing or not reportable, 409 already reported |
| `GET /api/moderation/queue` with `?sort=age` (default) or `?sort=score` | 200 paged items `{post_id, body, author {id, username}, moderation_status, report_count, reasons {reason: count}, oldest_report_at, age_hours, overdue, escalated, ai}`, where `ai` is the score view below. The sort is applied before paging | 400 any other sort, 403 not a moderator |
| `GET /api/moderation/scores/<id>` | 200 `{post_id, status, rubric_version, prompt_version, scored_at, suggestion, max_score, criteria}`. `status` is `not_scored` (also for every post while `GEMINI_API_KEY` is unset), `queued` or `scored`; `criteria` has `spam`, `harassment`, `false_information` and `adult_content`, each `{status, score, rationale, evidence [{start, end}], reason}` | 403 not a moderator, the moderator's own post, or an escalated post when the caller is not an admin (as on the decision page), 404 |
| `POST /api/moderation/posts/<id>/decision` with `{action, reason?, note?}` | 200 `{post_id, action, post_status, reports_closed}` | 400 bad input, 403 not a moderator, own post, or escalated for a non-admin, 404, 409 no open reports |
| `POST /api/posts/<id>/appeal` with `{note}` | 201 `{id, post_id, status, created_at}` | 400 empty or too long note, 403 not the author, 404, 409 not removed, already appealed or window closed |
| `GET /api/moderation/appeals` | 200 paged open appeals the caller may review, items `{id, post_id, body, note, created_at, removal_reason, removal_note}` | 403 not a moderator |
| `POST /api/moderation/appeals/<id>/decision` with `{outcome}` | 200 `{id, status, post_status}` | 400 bad outcome, 403 the remover, the appellant or a non-moderator, 404, 409 already decided |
| `GET /api/notifications` | 200 paged notices of the caller, newest first, items `{id, kind, post_id, data, created_at, read}` | |
| `GET /api/admin/calibration?from=&to=&version=` (dates `YYYY-MM-DD`) | 200 `{version, from, to, decisions, scored, not_scored, criteria_dropped {total, <criterion>}, agreement {overall, per_criterion {<criterion>}} with each entry as {agreed, total, rate}, confusion {suggested: {decided: n}}, recent_disagreements [{decision_id, post_id, suggested, decided, decided_at, url}]}`. Both dates are included, in UTC; the defaults are today and 29 days before, and the current version. `rate` is rounded to 2 places and null when `total` is 0 | 400 bad date, reversed range or unknown version, 403 not an admin |
| `GET /api/admin/rubric` | 200 `{version, created_at, criteria {spam, harassment, false_information, adult_content}, history [{version, created_at, created_by}]}`, where `created_by` is the username or `null` for the default version | 403 not an admin |
| `PUT /api/admin/rubric` with `{criteria {<criterion>: text}}` | Any subset of the four criteria. 201 the new version, in the shape above, when a text changed; 200 the current version when nothing changed. Line breaks of `\r\n` count as `\n`, as in the web form, so text saved unchanged from the page is not a change | 400 an unknown criterion, a blank, non-string or over-long text, or a `criteria` that is not an object, 403 not an admin, 409 a concurrent publish took the version |
| `POST /api/admin/rescore` with `{limit}` | 201 `{id, status, rubric_version, requested_limit, total, skipped, done, failed, created_at}`, the same shape as the status | 400 a limit that is not an integer from 1 to 500, 403 not an admin, 409 a batch is running or paused, or another start was in progress and the lock or a deadlock refused this one |
| `GET /api/admin/rescore/<id>` | 200 the status of the batch, in the shape above | 403 not an admin, 404 no such batch |
| `POST /api/admin/rescore/<id>` with `{action}` (`pause` or `resume`) | 200 the status; repeating the action changes nothing | 400 any other action, 403 not an admin, 404 no such batch, 409 the batch is done |

The paged lists have the usual `items`, `_meta` and `_links`, with `per_page` defaulting to 10 and capped at 100. The queue and the appeal list are paged in Python over the service's list, the notices in SQL. `GET /api/notifications` does not mark notices read.

`POST /api/posts/<id>/unhide` answers 409 for a post whose `moderation_status` is `hidden_pending` or `removed`, because only a decision or an appeal may bring such a post back. Hide, and unhide of any other post, are unchanged. The web unhide (`POST /post/<id>/unhide`) has the same guard but no 409: for such a post it flashes "This post is under moderation and cannot be unhidden." and redirects.

## The sweep

`run_sweep()` in `app/moderation/sweep.py` does three things and commits once. It clears posting blocks that have run out, sending `posting_unblocked`. It flags open reports older than `TARGET_HOURS` and sends `report_overdue` to every admin, once per overdue episode: a post that is decided and later reported again can notify again. It escalates open reports older than `ESCALATE_HOURS`, with one `report_escalated` audit row per post, after which only an admin can decide on that post.

Every change is a conditional update that touches only rows still in the old state, so running the sweep twice, or from two processes at once, does the work once. That is why the scheduler can safely run in more than one process.

`create_app()` calls `start_scheduler(app)`, which starts one daemon thread per process that runs the sweep every `MODERATION_SWEEP_SECONDS` seconds. The setting defaults to 900, which is 15 minutes. The thread sleeps one interval before its first sweep. A value of 0 or less, or `TESTING`, turns it off, and a second start in the same process does nothing. A short-lived command such as `flask db upgrade` exits before the first sweep. An `rq worker` does not sweep in practice either: `app/tasks.py` calls `create_app()` when imported, but rq 1.15 imports it only inside the forked work-horse child that runs a job, never in the long-lived worker process, so the thread starts in each job's child and dies with it before its first sweep (a job would have to outlast the interval). That is harmless. A failed sweep is logged by exception class name only and the loop carries on. `flask moderation-sweep` runs the sweep once from the command line and prints the three counts `unblocked`, `overdue_posts` and `escalated_reports`.

## AI suggestions in the queue

The queue and the post page show what the scoring assistant suggested, and nothing more: a score never hides, removes or warns, and `decide_reports` does the same with and without one. `score_view()` in `app/moderation/scores.py` is the one shape shown, and `queue_rows()` reads the scores of the whole queue with a single `scores_for_posts()` call.

`queue_rows(viewer, sort)` takes `age` (oldest report first, the default) or `score`; anything else is a `ModerationError` 400. The score order puts the highest scored criterion first, breaks ties by the suggestion (remove, warn, dismiss, none) and then by the oldest open report, and puts every post that is not scored, queued or shown as not scored while the key is unset, after the scored ones in age order. A scored row whose every criterion was dropped has no score to sort by, so it sorts with the unscored rows.

When `decide_reports` runs with scoring on and the post's row of the highest rubric version (`score_for_post()`) is `scored`, the new decision keeps `ai_score_id`, `ai_suggestion` and `ai_agreed` (true or false when there was a suggestion, `NULL` when the suggestion was empty). With the key unset, no row or a row that is not scored, all three stay `NULL`.

`app/templates/moderation/_ai_score.html` is the partial both pages share. The status line is `ai-status-<post id>`; a scored post adds one chip button per criterion (`ai-chip-<post id>-<criterion>`), the text cut by `highlight_segments()` with a `mark` per highlighted segment (`ai-evidence-<post id>-<criterion>`) and each rationale (`ai-rationale-<post id>-<criterion>`). Without JavaScript every rationale is visible; `app/static/moderation_scores.js` then lets one chip at a time highlight its evidence and show its rationale. Rationales and text are always escaped.

## The AI rubric and re-scoring

An admin edits the rubric at `/admin/rubric` or with `PUT /api/admin/rubric`. `publish_rubric()` merges the texts over the current version and, when something differs, writes the next version and one `rubric_published` audit entry in one commit; texts that change nothing write nothing. Both the page and the API count `\r\n` as `\n` before the comparison, so text saved unchanged from the page is not a new version.

`start_rescore(admin, limit)` takes the posts of the last `limit` decisions (1 to `RESCORE_LIMIT_MAX`), newest decision first and each post once, and queues a `ModerationScore` row (source `rescore`, the current rubric version) for every post that has no row at that version yet; the others are counted as skipped. A re-score writes only those rows, the `RescoreBatch` and its audit entries (`rescore_started`, `rescore_paused`, `rescore_resumed`): never a decision, a report, a post, a warning or a notice. The scoring engine claims the rows and does not look at the batch; `rescore_status()` counts the batch's rows (`scored` is done, `not_scored` is failed, `queued` and `scoring` are pending) and marks the batch done once none is pending. A batch that is `running` or `paused` is active, and only one can be.

Starts line up on a transaction-level Postgres advisory lock (`pg_advisory_xact_lock` on the fixed key `START_LOCK_KEY`, taken by `lock_starts()` with `SET LOCAL lock_timeout` of five seconds). Under the lock a start reads the current rubric version, checks for an active batch and commits the new batch, and the commit releases the lock, so the second of two concurrent starts finds the first one's batch and answers 409. The lock is not a row, so it stays put when a new version is published in between, and it conflicts with no row lock: the scoring engine's inserts take FOR KEY SHARE on the version row and never wait for a start. The first call on an empty table creates version 1 and commits, so `start_rescore` makes that call before it takes the lock. The database runs at its default READ COMMITTED level, which is what lets the check after the lock see a batch committed while the start waited. A lock timeout, a deadlock or a serialization failure rolls the start back and answers 409 "The re-score could not be started just now. Try again in a moment.": nothing was written, and the admin presses the button again. SQLite has one writer at a time, so `lock_starts()` does nothing there.

`app/static/ai_rescore.js` polls `GET /admin/rescore/<id>` every three seconds while the batch is running or paused and rewrites the status, progress and skipped texts and the one control button: Pause while the batch runs, Resume while it is paused, so another admin's change leaves a control. It stops when the batch is done and when the poll cannot succeed by asking again: a 403, a 404, or an answer that is not JSON (the login page after a session ends). A failed request or a 5xx is tried again.
