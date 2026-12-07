# Practice interview rooms: the pages and the API

The engine, the scoring, the report, sharing and the quota are in `docs/practice-rooms.md` and `docs/practice-reports.md`. This page covers what sits on top of them: the pages in `app/main/practice_routes.py` (templates in `app/templates/practice/` and `app/templates/admin/practice.html`, script in `app/static/practice.js`) and the JSON API in `app/api/rooms.py` and `app/api/practice_admin.py`. Both only call the services of `app/practice/`; neither holds a rule of its own.

A room, a report and a share belong to their owner alone. For anyone else, an administrator included, they are a 404, so the answers of a room are never shown to anyone but the person who wrote them. The admin page shows counts and a quota form, nothing a user wrote.

## Pages

| Path | Who | What |
| --- | --- | --- |
| `GET /practice` | signed in | The quota left this month (with none left, "Start a practice room" is a disabled button), the scores of each skill over time and the user's rooms (an open room says "Resume", a finished one "View report"; each link's accessible name carries the room's role and date). |
| `GET, POST /practice/new` | signed in | The form: role, level, 3 to 6 skills, language, 5 or 10 questions. A refusal (400, or the quota's 429 with `Retry-After`) is said on the form with what was typed kept. A start redirects to the room. |
| `GET /practice/<id>` | owner | The room: one question at a time, the answer form, "Finish and get my report" once there is an answer, and "Pause and come back later". A finished room redirects to its report; an abandoned one says why it is closed. |
| `POST /practice/<id>/answer` | owner | Sends the answer with the number of the question it was written for (`number`), so a double post is a 409 and not the answer to the next question. A 400 is said on the room page with the text kept; a 409 is flashed on the room page. |
| `POST /practice/<id>/finish` | owner | Ends a room that has an answer and goes to its report. |
| `GET /practice/<id>/report` | owner | The report. An open room goes back to the room. |
| `POST /practice/<id>/share`, `/share/post`, `/share/revoke` | owner | "Share" (a link), "Share as post" and "Revoke link". Only a scored report can be shared. |
| `POST /practice/<id>/retry` | owner | "Try scoring again" for a failed report, or an unavailable one once a key is set. |
| `GET /r/<token>`, `GET /practice/shared/<token>` | anyone | The public page of a shared report. Two paths, one page: `share.share_url` builds the second one, and `/r/<token>` is the short one. |
| `GET /admin/practice` | admin (403 otherwise) | Counts of rooms and reports by state (named, not the raw keys), live links, the users who used most rooms this month. |
| `POST /admin/practice/quota` | admin | Sets a user's rooms a month by username (empty limit: the default of 3). |

### The room page

`interview.pending_question(room)` is the question to answer. A quick question (difficulty 1) shows a countdown of the seconds left (`interview.quick_seconds_left`, computed from the time it was asked, so leaving and coming back does not restart it); when it reaches zero the page says so, and the server stores an answer later than 60 seconds plus 5 of grace as "(no answer: time ran out)".

When the room is open and has no question, the interviewer is still working: the page shows a "working" state and looks again every 5 seconds (`data-reload-after`). The same happens after the report is queued: a pending report page looks again until it is scored. A look is a page reload, so `practice.js` keeps when the wait began in `sessionStorage` (per tab, under the page's path) and stops after `data-reload-cap` seconds (600, `RELOAD_CAP_SECONDS`): the working line is replaced by "Still working. Reload this page later ..." and nothing reloads until the user does. A page that is not waiting forgets the record, and one not looked at for a few looks starts a new wait.

The room and the report pages are sent `Cache-Control: private, no-store`: they hold what the user answered, so no browser or proxy keeps them.

Opening a room and answering can each wait on Gemini for 30 to 50 seconds a call, and up to three calls: the services stop asking after 75 seconds, gunicorn allows 120 seconds or more (`boot.sh`, `Procfile`, the supervisor file) and nginx waits 130 for the four paths that call Gemini (`deployment/nginx/microblog`: `/practice/new`, `/practice/<id>/answer`, `/api/rooms` and `/api/rooms/<id>/answer`), against 60 seconds for any other path. The two forms carry `data-working`, and `practice.js` shows a working message while the browser waits for the post; a browser waits for a form post far longer than that.

Known limit: the post that opens a room can take over a minute, and nothing ties a repeat of it to the first. A reload during that wait, or a post sent again after the browser gave up on the first, can open a second room that takes a second place in the month's quota. `data-submit-once` stops a second click on the same page, not a reload. Both rooms are on the Practice page, and the quota check still refuses a post once the month is used up.

Pause and resume is the 30 minute idle rule of the engine, not a state: leave the page, and open the room again from the Practice page within 30 minutes of the last answer. After that the room is abandoned and no answer is taken.

### The report page

- A scored report shows the overall score, each skill's score and rationale, strengths and improvements. Every answer a score or a point cites is a native disclosure (`<details>`) that opens on click and holds the question and the answer.
- A report that is not scored says why (`report.message`): "Your report is being prepared.", "AI scoring unavailable" (no key when the job ran) or "This report could not be scored. You can try again.". Whatever the status, "Your answers" lists the candidate's answers grouped by skill (open when the report is not scored).
- The share box: "Share" makes the link; once there is one the page shows it with "Share as post" and "Revoke link". Revoking makes the link a 404 for good, and sharing again issues a new token.
- The strengths on the public page are model prose written over the owner's private answers: the public page never reads an answer, but the model's sentence can repeat what the owner wrote. The share box says so (`share-warning`) right above the buttons, so the owner reads the strengths before sharing.
- A cited answer is rendered once per list (a skill's evidence, the strengths, the improvements). When two points of a list cite the same turn, the first one holds the disclosure and the next ones say "Answer N, opened above", so a test id is never on the page twice.

### The public page

Anonymous. It shows the role, the level, the overall score, each skill's score (or "Not enough evidence") and the text of the strengths: `share.get_public_report`, which never reads an answer, a question, a rationale, an improvement or the owner. A token that is not a token, is unknown, was revoked or belongs to a report that is no longer scored is a 404. The response is `Cache-Control: no-store` and `X-Robots-Tag: noindex, nofollow`, so a revoked link stops showing at once.

## Test ids

Every id is keyed to a record or a fixed name, never a position: `room-<room id>`, `room-link-<room id>`, `room-status-<room id>`, `room-overall-<room id>`, `question-<turn number>`, `skill-<skill key>`, `skill-point-<skill key>-<room id>`, `cite-<scope>-<turn number>` and `cited-answer-<scope>-<turn number>` (the scope is `skill-<key>`, `strengths` or `improvements`), `answer-<turn number>`, `answers-<skill key>`, `shared-skill-<skill key>`, `practice-user-<user id>`. The forms, buttons and fields have fixed ids such as `room-form`, `answer-form`, `answer-submit`, `room-finish`, `share-create`, `share-post`, `share-revoke`, `share-url`, `quota-remaining` and `quota-form`. The controls are real buttons, links and form fields.

## API

Token auth (`Authorization: Bearer <token>`). Errors of the practice services come back through the `RetryableError` handler as `{"error": "<status text>", "message": "<the service's message>"}`, with `Retry-After` on a 429: 409 for a move the room's state does not allow, 429 with the quota message when the month is used up, 404 for a room that is not the caller's or an id nobody can have (not a positive integer under 2^63).

| Endpoint | Answer |
| --- | --- |
| `POST /api/rooms` | 201 and the room. Body `{role, level, skills, length, language}`; `language` defaults to `en`. |
| `GET /api/rooms` | `{items: [...]}`, the caller's newest rooms with their report status and overall score. |
| `GET /api/rooms/<id>` | The room: `status`, `question` (the open one, or null), `working`, `message` (why a room that is not open takes no answers) and every `turn` so far. |
| `POST /api/rooms/<id>/answer` | The room after the answer. Body `{text, question_number}`; `question_number` (the `number` of the question being answered) is optional, and a 409 when it is not the open question. |
| `POST /api/rooms/<id>/finish` | The completed room; 409 when it has no answer yet or is not open. |
| `GET /api/rooms/<id>/report` | The report as `report.get_report` makes it, plus `share` (the live link, or null); 409 while the room is open. |
| `POST /api/rooms/<id>/share` | The link `{room_id, token, url, created_at, post_id}`: 201 for a new link, 200 for the one that is live. `{"as_post": true}` also posts it as the caller (`post_id`). 409 unless the report is scored. |
| `DELETE /api/rooms/<id>/share` | 204; 404 when the room is not shared. |
| `GET /api/me/practice` | `{quota, rooms, scores}`, as the Practice page has them. |
| `PUT /api/admin/users/<id>/practice-quota` | Body `{"limit": n}` with n from 0 to 1,000 (or a string of digits), or `null` for the default of 3; answers `{user_id, limit, used, remaining, month, resets_at}`. 403 for a user who is not an administrator, checked before the user is looked up. |

A client has to wait longer than the server for `POST /api/rooms` and `POST /api/rooms/<id>/answer`: they can take over a minute, and the server stops asking Gemini after 75 seconds.

## Tests

`test_practice_web.py` covers the pages, the public page, the admin page, the CSRF tokens and the API, with the rooms opened from the bank (no key) and scored by a fake Gemini (`app.gemini.requests.post` patched), as `test_practice_report.py` does.
