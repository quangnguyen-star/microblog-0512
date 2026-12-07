# Practice interview rooms: the engine

`app/practice/` runs mock job interviews. This page covers the part that opens a room, asks the questions and takes the answers: `rooms.py`, `interview.py`, `plan.py` and `bank.py`, with the shared names in `app/practice/__init__.py`. Scoring, the report, sharing and the monthly quota are other modules of the package. Nothing here has a web route: the pages and the API call these functions.

Every function that writes commits once and raises `PracticeError` (a `ServiceError`: a `status` and a lazy `message`). Nothing uses `request` or `current_user`, so it runs the same from a view, the API, the practice job or a test. The check order is 404, then 409, then 400.

## A room

`create_room(user, role, level, skills, language, length, budget=None)` opens a room and asks its first question.

| Field | Rule |
| --- | --- |
| `role` | Text, whitespace collapsed, at most 64 characters (`rooms.ROLE_MAX`, a literal: the `practice_room.role` column is 64 wide and a second migration is not allowed). No NUL and no character that cannot be encoded as UTF-8: Postgres refuses them, so they are a 400 before any Gemini call. |
| `level` | `junior`, `mid` or `senior`. |
| `skills` | 3 to 6 different keys of `app.practice.SKILLS`: `communication`, `problem_solving`, `teamwork`, `leadership`, `technical_depth`, `time_management`, `adaptability`, `customer_focus` (`SKILL_LABELS` has a page label for each). |
| `length` | 5 or 10 questions, as a number or as text. A room asks exactly this many questions, so it cannot hold more skills than that: 6 skills need `length` 10. |
| `language` | One of `country_languages(user)`: `en`, then the language of the user's country (`User.country`) when it is not English, is known and has a question bank (`bank.BANK`: today `es`). A country whose language has no bank gets English only. |

A field that is not valid is a 400 and nothing is saved. `create_room` also holds the monthly quota (see "The quota" in `docs/practice-reports.md`): before it asks Gemini for anything it locks the user's row, checks the quota and stores a placeholder room (status `creating`, which `find_room` answers 404 for and the Practice page does not list), then makes the plan and the first question and turns the placeholder into the room in one conditional UPDATE. A start that fails before that deletes the placeholder, so it costs no room, and the sweep deletes one a dead request left. With a key a start also takes one of `rooms.OPENINGS_PER_DAY` (10) a day, counted with `usage.reserve` under the scope `practice_open`; both refusals are a 429 with `retry_after`.

`get_room(user, room_id)` returns the room, read as it is now: a room that a sweep abandoned meanwhile is abandoned here too, and `rooms.closed_message(room)` says why a room that is not open takes no answers. `submit_answer(user, room_id, text, *, question_number=None, budget=None)` answers the open question and returns the room. `finish_room(user, room_id)` ends a room that has at least one answer. A room that is not the caller's, an administrator's included, is a 404: answers are visible to their owner alone, and no answer text is logged.

## States

```
created --first answer--> in_progress --last answer or finish_room--> completed
created / in_progress --30 minutes without activity--> abandoned
```

Any other move is a 409: an answer to a completed or abandoned room, `finish_room` on a room with no answer, a second `finish_room`. Every move is one conditional `UPDATE`, so a sweep, a finish and an answer that race cannot both win. A room that is idle for 30 minutes is abandoned by whichever comes first: the sweep (`sweep_idle(now=None)`, the idle half of the practice job, which returns `{'abandoned': n}`), or the next read or answer of that room, so an answer after the 30 minutes is a 409 even before the job has run. An answer and each question the interviewer asks restart the idle clock.

Completing a room (the last answer, or `finish_room`) adds a `practice_report` row with status `pending`, the room's `plan_version` and `prompt_version`, for the scoring job.

## Turns

A room is a numbered list of `practice_turn` rows, alternating `interviewer` and `user`, starting with the interviewer. `question_index` is the 1 based position of the question in the plan; an answer carries the `skill`, `question_index`, `follow_up` and `quick` of the question it answers, and its `asked_at` is when it was given. `(room_id, number)` is the primary key, so two requests cannot both answer the same question (the second is a 409) or both ask the next one.

`interview.pending_question(room)` is the question to answer now. When the room is open and it is `None`, the interviewer has not asked the next question yet: a page shows a working state. `interview.turns_of(room)` and `interview.plan_of(room)` read the rest. `rooms.skills_of(room)` and `rooms.question_count(room)` read the stored lists (`practice_room.length` is the text `5` or `10`).

An answer is at most 2,000 characters, with no NUL and no character that cannot be encoded as UTF-8 (400, like a blank one), and is committed before Gemini is asked for anything, so it is saved even if the process dies while Gemini thinks.

`question_number` is for the page that posts the answer. The form carries the `number` of `interview.pending_question(room)` it was drawn from, and posts it as `question_number`: when it is not the number of the question that is open now the answer is a 409 and nothing is saved. Without it, a request that arrives twice (a double click, a retry after a timeout), the second after the first has finished, would be stored as the answer to the next question and the room would skip ahead.

### A room that is stuck

`submit_answer` commits the answer and then asks for the next question. If the request dies in between (a restart, a proxy that gives up), the last turn is the candidate's answer, no question is pending, and every answer would be a 409 "still preparing" until the 30 minute sweep. So, in an open room whose last turn is the candidate's answer and whose `last_activity_at` is more than 2 minutes old (`interview.STRANDED_SECONDS`; no request waits on Gemini that long), `get_room` and `submit_answer` ask the next question from the bank, with no Gemini call and no follow-up, or complete the room when that answer was to the last question. `submit_answer` then answers 409 ("the next question is ready") and the page reloads: the answer in that request was written for a question the candidate had not seen. The turn is written through the `(room_id, number)` primary key, so a request that was only slow and the recovery cannot both write it. The same fallback covers `advance` itself: once it has read what it needs of the room, any error other than a `PracticeError` while a prompt is built, Gemini is called or the next turn is stored (a NUL in Gemini's text, a database error) is logged by class name and the next question comes from the bank, so the room is not left stuck. An error in that reading itself is not caught there, because the fallback needs what it reads: the answer stays unreplied and the recovery above picks the room up after 2 minutes.

A quick question (difficulty 1) gives 60 seconds, plus 5 of grace (`interview.QUICK_SECONDS`, `GRACE_SECONDS`); `interview.quick_seconds_left(turn)` is the countdown. An answer that comes later is stored as `(no answer: time ran out)` in place of what was sent, and no follow-up is asked about it. What was sent is checked first, like any answer: a blank, oversize or NUL answer is a 400 even when it is late, so a page whose clock ran out has to send some text.

## The plan

The plan is a list of `{skill, difficulty 1-3, intent}`, one entry for each question, covering every chosen skill, stored in `plan_json`. Gemini makes it (feature `practice_plan`); an answer that is not a valid plan gets the one repair call of `gemini.generate_json`, and after that, or when the call fails, or when no key is set, the built-in plan is used: the skills in turn, with the difficulty stepping through 1, 2 and 3. So every skill is asked at least once. `plan_version` is `p1` for a plan from Gemini and `builtin-p1` for the built-in plan; `prompt_version` is `p1`. The repair call is made only while the request still has time (see below).

## Questions and follow-ups

`room.source` is `ai` when a Gemini key was set when the room was opened and Gemini gave the room something: a plan, or its first question. It is `bank` when there was no key, or when the built-in plan was used and the first question came from the bank too (no Gemini call succeeded). A `bank` room never calls Gemini, whatever happens to the key later, and runs to completion on the bank with no follow-ups: a room whose first calls all failed does not wait on more of them.

In an `ai` room Gemini phrases each question from the plan entry's intent (feature `practice_question`, in the room's language, told which questions were already asked). When it fails, or answers with nothing usable, the question comes from the bank. After an answer to a question that has no follow-up yet, Gemini decides on a follow-up (feature `practice_followup`): JSON `{"follow_up": text or null}`, with no repair call. A question has at most one follow-up, and a follow-up is never quick. A failed or invalid decision means no follow-up.

### Time and connections

Gemini can take 30 to 50 seconds for each call. `create_room` makes up to three (the plan, its repair, the first question) and `submit_answer` up to two (the follow-up decision, then the next question), against a gunicorn timeout of 120 seconds. So each request carries a `budget.Budget`: 75 seconds on a monotonic clock (pass `budget=Budget(clock=...)` to inject one). Every call is given `timeout=` the time that is left, up to a cap of its own: 30 seconds for the plan (and its repair) and for a question, 15 for a follow-up decision. A follow-up decision is skipped when less than 20 seconds are left (no follow-up is a valid outcome), and the repair, or a question, when less than 5 are left: the built-in plan or the bank question takes their place. The timeout is the one of `requests`, per socket operation, so the budget is a bound on the calls that are made, not on one that trickles. A page that waits needs a working state and a client timeout above 75 seconds.

No call holds a database connection (the pool has 15, and a call can take a minute). Before the calls the interviewer reads what it needs of the room as plain values (`interview.Facts`, the plan, the questions asked), and right before each call it builds the prompt, ends the session's transaction with `budget.release_connection()`, makes the call and reads the models again afterwards. The turn is stored and the room completed by the room's id, a plain value, not through a model that the release has expired. Anything staged in the session when a call starts is rolled back, so a caller must not leave work uncommitted around these functions.

Every Gemini call writes one `gemini_call` row with no text. The role, the plan intent and the answer go into the prompt as quoted JSON strings, marked as data, not instructions.

## The bank

`bank.BANK[language][skill][level]` holds three questions, one for each difficulty (the first is the quick one), in English (`en`) and Spanish (`es`). A room can only be opened in a language that has a bank, so a user from a country whose language has none (`fr`, `ja`, ...) gets English; `bank.question` still falls back to English for a language it does not know. A bank question is chosen by difficulty, then by level, and a room does not repeat one while others are left. `bank.COUNTRY_LANGUAGES` maps a country code to its language, and `bank.language_name(code)` is the name of a language.
