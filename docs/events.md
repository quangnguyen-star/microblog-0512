# Events

A signed-in user can host an event, publish it, and let others answer going, maybe or not going. An event can have a capacity, and people who answer going to a full event wait in a queue until a place frees up. The workflow lives in `app/events/`. The web pages and the JSON API are thin callers of its services, which raise `EventError(status, message)` for a refusal. The web routes turn it into a 403, a 404 or a flash message, and the API turns it into `error_response(status, message)`.

## Workflow and states

An event has one of four statuses, stored in `Event.status`.

| Status | Meaning |
| --- | --- |
| `draft` | Saved but not published. Only its hosts can see it. |
| `published` | Open to every signed-in user, who can answer going, maybe or not going. |
| `cancelled` | Called off by its creator. It keeps its page, and takes no more answers. |
| `ended` | Over. Its page stays, and it takes no more answers. |

1. A signed-in user creates an event with a title, a place, a country, a date, a start time and optionally a description, an end time, a capacity and up to three co-hosts. It is saved as a draft or published at once.
2. A host publishes a draft. The start must still be in the future.
3. Signed-in users answer a published event. Hosts can edit it while it is a draft or published.
4. The creator can cancel a published event that has not ended. Every user who answered is told.
5. When the end passes the event is ended. The events job writes the status, but `effective_status()` already reports `ended` the moment `now >= ends_at`, so nothing waits for the job. A draft or a cancelled event never becomes ended by the clock.
6. The creator can delete a draft or a cancelled event. Posts that linked it keep their text and lose the link.

A post can link a published event that has not ended, chosen from the events its author hosts or is going to (`linkable_events()`), and shows a small event card. The post box offers the choice only when the author has an event to link, and a post that names any other event is refused. The card links to the event page and shows its title, its start in UTC and its place, with a Cancelled or Ended badge when that is the event's effective status.

## Rules

**UTC times.** Times are stored as naive UTC and shown as UTC. There is no time zone field. A new event, or an edit that moves the start, must start in the future. Without an end time the event ends 3 hours after it starts, and `end_explicit` is false. A given end time is on the same day as the start and must be later than it.

**Limits.** All of these are in `app/events/rules.py`.

| Name | Value | Meaning |
| --- | --- | --- |
| `TITLE_MAX` | 120 | Longest title. A title is required. |
| `PLACE_MAX` | 200 | Longest place. A place is required. |
| `DESCRIPTION_MAX` | 2000 | Longest description. |
| `MAX_COHOSTS` | 3 | Most co-hosts. |
| `DEFAULT_DURATION_HOURS` | 3 | Length of an event with no end time. |
| `CAPACITY_MAX` | 2147483647 | Largest capacity. A capacity is a whole number of at least 1, and blank means unlimited. |

**Country.** The country is stored as an upper-case two-letter code. When `get_countries()` returns the Nager.Date list it is required and must be on the list. When it returns `None` the country is optional and only has to be two letters.

**Capacity and waitlist.** A going answer takes a place with one conditional UPDATE under a lock on the event row, so the going count never passes the capacity, even for two requests at once. A going answer joins the waitlist when the event is full or someone already waits, and the queue is ordered by when each user joined it, then by id. Answering going again keeps the place. A waitlisted user who answers maybe or not going leaves the queue. After every answer, and after an edit that raises or removes the capacity, free places go to the head of the queue in the same commit, and the events job does the same for any that were missed. A capacity cannot be edited below the number of people going (400).

**Co-host rights.** The creator and the co-hosts are the hosts. A host can see a draft, edit the event while it is a draft or published, and publish a draft. Only the creator can cancel, delete or change the co-host list. A co-host who tries gets 403. The creator cannot also be a co-host, and a co-host must be an existing username.

**Gating by effective status.** Every check uses the effective status, so an event past its end is ended even before the job has run. Answers are accepted only while the event is published (409 for a draft, a cancelled event or an ended one, whoever asks). An edit needs a draft or a published event, publishing needs a draft, and cancelling needs a published event that has not ended (all 409 otherwise). Deleting needs a draft or a cancelled event (409 otherwise). A service checks in this order: 404, 403, 409, then 400.

**Who can see what.** Every signed-in user can open a published, cancelled or ended event. A draft is a 404 to everyone but its hosts. The events list holds the published events that have not ended, soonest first, then the ended ones, most recent start first. Drafts and cancelled events are not in it. The web Events page also shows the viewer's own drafts in a block of their own, which the API list leaves out.

**Notification rules.** A notice goes to a user at most once per change.

- Cancelling sends `event_cancelled` to every user with an answer on the event (going, maybe, not going or waitlisted), the creator included if they answered. Only the request that wins the status change sends, so a second cancel is a 409 and sends nothing.
- An edit sends `event_updated` to the same users when it changes the title, description, place, country, start, end or capacity. Changing only the co-hosts sends nothing.
- A user moved from the waitlist to going gets `event_waitlist_promoted`.
- A user going to an event gets `event_reminder` once, 24 hours before it starts. See below.

**The 24 h reminder.** The events job sends it to every user whose answer is `going` on a published event, when the start is at most 24 hours away and still ahead, and the answer has no `reminded_at` yet. The job stamps `reminded_at` with a conditional UPDATE and sends a notice only for the rows it stamped, so each answer is reminded once per start time. Moving the start clears `reminded_at` on every answer, so the reminder comes again for the new time. Maybe, not going and waitlisted users, and draft, cancelled and ended events, get none.

## Notice kinds

All four carry `{event_id, title, starts_at}`, with `starts_at` a naive UTC isoformat string. They are listed in `app/moderation/rules.py` with the moderation kinds and shown on `/inbox` as a sentence that links to the event page. A notice whose data is missing or unreadable shows the generic sentence "You have a new notification." with no link.

| Kind | Sentence | Sent when |
| --- | --- | --- |
| `event_reminder` | Reminder: `<title>` starts at `<YYYY-MM-DD HH:MM>` UTC. | The job, 24 hours before the start, to users going. |
| `event_cancelled` | `<title>` was cancelled. | The creator cancels. |
| `event_updated` | `<title>` was updated. | A host saves an edit that changes a notified field. |
| `event_waitlist_promoted` | You are now going to `<title>`. | A waitlisted user gets a place. |

## Web routes

All of these need a signed-in user.

| Endpoint | Method and path | What it does |
| --- | --- | --- |
| `main.events` | GET `/events` | The events list, with the country and going filters and the viewer's drafts. |
| `main.event_new` | GET and POST `/events/new` | The create form. |
| `main.event_edit` | GET and POST `/events/<id>/edit` | The edit form, for hosts. |
| `main.event_holiday` | GET `/events/holiday?date=YYYY-MM-DD&country=XX` | `{"message": <sentence or null>}`, which the forms call from script. A missing or bad parameter gives `null`, not an error. |
| `main.event_page` | GET `/events/<id>` | One event: the answer buttons, the counts, who is going, the host actions, the holiday line and the calendar link. |
| | POST `/events/<id>/rsvp` | Answers going, maybe or not going. |
| | POST `/events/<id>/publish` | Publishes a draft, for hosts. |
| | POST `/events/<id>/cancel` | Cancels a published event, for the creator. |
| | POST `/events/<id>/delete` | Deletes a draft or a cancelled event, for the creator. |
| `main.event_ics` | GET `/events/<id>/event.ics` | The calendar file, see below. |

## API endpoints

All of these are under `/api` and need a bearer token from `POST /api/tokens`. A request without one gets 401. Errors have the shape `{"error": "<status text>", "message": "<reason>"}`, except the 401, which has no message. Timestamps are timezone-aware ISO 8601 strings. Edit, cancel and delete are web only.

| Endpoint | Success | Errors |
| --- | --- | --- |
| `GET /api/events?country=&going=1&page=&per_page=` | 200 paged events, the same ones as the web list without its drafts block | |
| `GET /api/events/<id>` | 200 the event with `going` and `holiday` | 404 unknown id, or a draft the caller does not host |
| `POST /api/events` with `{title, description?, place, country?, date, start_time, end_time?, capacity?, cohosts?, publish?}` | 201 the same shape as the detail | 400 a body that is not a JSON object, or any invalid field |
| `POST /api/events/<id>/rsvp` with `{status}` | 200 `{status, waitlist_position, counts}` | 400 bad status or body, 404 unknown id, 409 the event is not published or has ended |

An item is `{id, title, description, place, country, starts_at, ends_at, capacity, status, creator {id, username}, cohosts [{id, username}], counts {going, maybe, not_going, waitlist}, my_rsvp, _links {self}}`. `ends_at` is `null` unless an end time was given, `capacity` is `null` for no limit, `status` is the effective status, and `my_rsvp` is the caller's answer, `waitlist` included, or `null`. The detail adds `going`, the users going, and `holiday`, the holiday sentence or `null`.

The list takes `country` (a code, any case) and `going=1` (only events the caller is going to), and is paged with `db.paginate` in the usual `items`, `_meta` and `_links` shape. `per_page` defaults to 10 and is capped at 100, and the links keep the filters.

In the create body `date` is `YYYY-MM-DD`, `start_time` and `end_time` are `HH:MM` in UTC, `cohosts` is a list of usernames and `publish` is a boolean that defaults to true, so `false` saves a draft. Other keys are ignored. The country rule above applies as it does on the web.

The RSVP answer is `going`, `waitlist`, `maybe` or `not_going`. `waitlist_position` counts from 1 and is `null` unless the status is `waitlist`. A draft is a 409 here for every caller, hosts included, and the order of the checks is 404, 409, then 400, so a bad status on a closed event is a 409.

## Holiday warning

`holiday_on(day, country)` in `app/holidays.py` returns the English name of the nationwide public holiday that a date is in a country, and `holiday_message(day, country)` returns the sentence `YYYY-MM-DD is <name> in <country name>`, with the country code standing in for an unknown name. It asks Nager.Date at `NAGER_HOLIDAYS_URL/<year>/<country code>`.

A holiday counts when it is nationwide: `global` is not false and, when `types` is given, it contains `Public`. The date is the date as entered, with no time zone conversion. Only the current UTC year and the five after it are asked about, and a country that is not two letters, or is missing, has no holiday.

The warning is display only. The event page and the create form show the sentence, and the API puts it in `holiday` on the detail. A 404 or 204 answer means no holidays and is kept for a day, like any good answer. A timeout, any other status or an unreadable body is a failure: the sentence is left out, the field is `null`, and nothing else changes. After a failure the upstream is left alone for 60 seconds for every country and year. Only a fresh answer is served, never an expired one. A failure is logged by exception class or status code only. A holiday never stops an event being saved.

## The calendar file

`build_ics(event)` in `app/ics.py` returns the iCalendar file of an event as bytes, and `GET /events/<id>/event.ics` serves it as `text/calendar` with the filename `event-<id>.ics`. It holds one `VEVENT` with `UID:event-<id>@microblog`, the start and end as UTC times ending in `Z`, the title as `SUMMARY`, the description when there is one, and `LOCATION` as the place followed by the country name (the code for an unknown name). A cancelled event gets `STATUS:CANCELLED`. Text is escaped as RFC 5545 asks, lines end in CRLF, and every line is folded at 75 octets without splitting a UTF-8 character.

## The job

`run_events_job()` in `app/events/jobs.py` does three things in order and commits once. It turns published events whose end has passed into `ended`. It promotes waitlisted users into free places of published events. It sends the 24 h reminders. It returns the three counts `ended`, `promoted` and `reminders`.

Every change is a conditional UPDATE that touches only rows still in the old state, and a notice is written only for the rows the run changed. Running the job twice, or from two processes at once, does the work once.

`create_app()` calls `start_events_scheduler(app)`, which starts one daemon thread per process that runs the job every `EVENTS_JOB_SECONDS` seconds. The setting defaults to 300, which is 5 minutes. The thread sleeps one interval before its first run. A value of 0 or less, or `TESTING`, turns it off, and a second start in the same process does nothing. A failed run is logged by exception class name only and the loop carries on. `flask events-job` runs the job once from the command line and prints the three counts as `name: count` lines.
