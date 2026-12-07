# Audio rooms

A signed-in user can host a live audio room: schedule it for later or start it at once, put speakers and co-hosts on stage, and let listeners raise a hand to ask to speak. The core lives in `app/rooms/`: `rules.py` holds the limits and the state table, `service.py` the services, and `jobs.py` the `rooms_tick` job. The JSON API (`app/api/audio_rooms.py`) is a thin caller of the services, which raise `RoomError(status, message)` for a refusal. It is a subclass of `RetryableError` (`app/services.py`), and the API turns it into `error_response(status, message)`. The room chat, the signalling relay and the recap are in `chat.py`, `signal.py` and `recap.py` and are described at the end. The Live web pages (`app/main/room_routes.py`, `app/templates/rooms/`, `app/static/room.js` and `webrtc.js`) call the same services and are described under Web pages.

## Workflow and states

A room has one of four statuses, stored in `AudioRoom.status`. `TRANSITIONS` in `app/rooms/rules.py` is the table of the moves a room can make.

| Status | Meaning | Can go to |
| --- | --- | --- |
| `scheduled` | Has a start time and is not open yet. Only its stage and the people who asked to be told can do anything with it. | `live`, `cancelled` |
| `live` | Open. Listeners join, raise a hand and are put on stage. | `ended` |
| `ended` | Over. It keeps its page, and everyone in it has left. | nothing |
| `cancelled` | Called off, or never started. It keeps its page. | nothing |

1. A user schedules a room with a title, up to three tags, an audience and a start time up to 14 days ahead, or starts one at once. The host is the room's only host and is on stage from the start.
2. The host starts a scheduled room (`scheduled` to `live`). Starting at once creates the room already live. The host's followers, and the users who asked to be told, get a `room_started` notice, once.
3. The host ends a live room (`live` to `ended`). Every member leaves it, their raised hands are lowered and the join tokens of the room (`audio_room_token`) stop working.
4. The host cancels a scheduled room (`scheduled` to `cancelled`). The users who asked to be told get a `room_cancelled` notice, once.
5. The `rooms_tick` job cancels a scheduled room that is 30 minutes late, and ends a live room whose host and co-hosts have not been seen for 5 minutes. See The job.

A move the table does not allow is a 409 that names the room's state: `This room is <state>, so it cannot be <started|ended|cancelled>.` Every move is one conditional UPDATE on the old status under a lock on the room row, so two requests for the same room take turns and the loser gets that 409. `end_reason` says why a room is over: `host` or `no_staff` for an ended room, `host` or `not_started` for a cancelled one.

## Rules

**UTC times.** Times are stored as naive UTC and returned as timezone-aware ISO 8601 strings. `starts_at` is an ISO 8601 string; one without a zone is read as UTC, one with a zone is converted. It must not be more than a minute in the past (a start a moment ago still counts as now, for a client whose clock is a little off) or more than 14 days ahead.

**Limits.** All of these are in `app/rooms/rules.py`, except the tag name.

| Name | Value | Meaning |
| --- | --- | --- |
| `TITLE_MAX` | 80 | Longest title, after trimming. A title is required, and it cannot contain a control character (a NUL included): that is a 400, not a database error. |
| `TAGS_MAX` | 3 | Most tags. Two spellings of one tag count once. |
| tag name | 2 to 30 | Letters, digits or underscores, the same `tag_name_of` as a post's tags (`app/feed/tags.py`): one leading `#` dropped, lower-case. A room stores and returns the tags in that form, so `#Jazz` is `jazz`. Any other tag is a 400. |
| `SCHEDULE_DAYS_MAX` | 14 | Most days ahead a room can be scheduled. |
| `START_GRACE` | 1 minute | How far in the past a start time can be. |
| `COHOSTS_MAX` | 2 | Most co-hosts. |
| `SPEAKERS_MAX` | 10 | Most speakers. The 11th invite is a 409. |
| `LISTENERS_MAX` | 500 | Most listeners. The 501st to join sees the 409 `Room is full`. |
| `LATE_CANCEL_AFTER` | 30 minutes | How late a scheduled room can be before the job cancels it. |
| `STAFF_ABSENT_AFTER` | 5 minutes | How long a live room can go without its host or a co-host before the job ends it. |
| `TICK_BATCH` | 200 | Most rooms one run of the job moves in each of its two steps. |
| `TICK_BUDGET_SECONDS` | 240 | How long one run of the job keeps starting rooms. The first step stops at half of it, so the second always has at least half. |

Only an active member counts towards a limit: a member is active while `left_at` and `removed_at` are both empty. The host does not count as a co-host, speaker or listener. A speaker or co-host who leaves goes back to listener first, so a role is never held by someone who is gone, and the change is audited.

**Roles.** A user in a room is the `host`, a `cohost` (appointed by the host), a `speaker` or a `listener`. The host, co-hosts and speakers are the stage. The host and the co-hosts are the staff.

| Action | Who can | Notes |
| --- | --- | --- |
| Start, end, cancel | The host | |
| Invite a speaker | The host or a co-host | The user need not be in the room yet, and the room can still be scheduled. A new role clears the raised hand and the mute. |
| Appoint a co-host | The host | Through `invite` with `role: "cohost"`. A co-host cannot appoint one, or demote one. |
| Mute or unmute a speaker | The host or a co-host | Only the host can mute a co-host. A listener cannot be muted. |
| Move to listener | The host or a co-host | Only the host can move a co-host. The 409 `Room is full` when there are already 500 listeners. |
| Remove | The host or a co-host | Only the host can remove a co-host, and nobody the host. A removed user is out for good: inviting them is a 409, and rejoining is a 403 for a user who can still see the room. A removed user who cannot (a non-follower of a followers-only room, say) gets the 404 that anyone else who cannot see it gets. |
| Raise a hand | A listener in the room | Raising it again changes nothing. A user on stage cannot (409). |
| Lower a hand | The user, or the host or a co-host | Lowering one that is not raised changes nothing. |

An invite to the role the user already has changes nothing. The invite is a 409 for a user who blocked, or is blocked by, anyone on stage (the host included). A block with a listener does not matter.

**Who can see what.** A public room is open to every signed-in user. A followers-only room is a 404 to everyone else on every read and write (get, list, join, interest and the rest), so that its existence is not told. It is open to:

- the host;
- a current follower of the host;
- a speaker or co-host the host has on stage, who was not removed.

Having once joined is not enough: a listener who stops following loses the room, and so does a speaker who left or was moved back to listener. A user in a block with the host, whichever of the two made it, gets the 404 even if they follow the host or were put on stage. Ended and cancelled rooms can still be read by anyone who could see them.

**Leaving is always allowed.** A user who holds a member row can leave whether or not they can see the room any more: a listener who stopped following, a speaker or co-host who is not a follower, a user in a block with the host. Their place counts towards the limits (500 listeners, 10 speakers, 2 co-hosts), so they must be able to give it up. Leaving does not look at the visibility, it is idempotent (a second leave is a 200 too), and the answer is the detail only when the caller can still see the room. When they cannot, it is `{"id": <id>, "left": true}` and nothing else, so it tells nothing about the room. A user who was never in the room and cannot see it gets the 404 as everywhere else.

**Order of the checks.** A service checks in this order: 404, 403, 409, then 400. Raising and lowering a hand check the state first, so a room that is not live is the 409 that names its state (`This room is ended.`) and never the 403 `Join the room first.`, even for a user who had left it.

**Ids.** An id that cannot match a row, one below 1 or above 2^63 - 1, is a 404 and never a database error.

**Presence.** A live room is attended while its host or a co-host is around. `last_staff_seen_at` is set when the room goes live and is refreshed by a state poll (`GET /api/audio-rooms/<id>`) of a live room by the host or an active co-host, and by the host or a co-host joining. A poll or a join by a speaker or a listener does not refresh it. The job ends a live room whose `last_staff_seen_at` (the start of the room when it was never set) is 5 minutes old or more: 5 minutes ago ends it, 4 minutes does not.

**Notification rules.** A notice goes to a user at most once per change.

- Starting sends `room_started` to the host's followers and to the users who asked to be told. Not to the host, and not to a user in a block with the host, whichever of the two made it. The claim on `followers_notified_at` is a conditional UPDATE, so only the request that wins it sends.
- Cancelling, by the host or by the job, sends `room_cancelled` to the users who asked to be told. Not to a user in a block with the host, whichever of the two made it. Only the request that wins the status change sends, so a second run of the job on the same room sends nothing.
- A notice carries the title, the host and the page of the room, so for a followers-only room both notices go only to a user who can still see it: a current follower, or a speaker or co-host who was not removed. A user who asked to be told and then stopped following is told nothing. The interest row stays (and is marked as told), so the rule is checked when the notice is sent, by the same condition in both: `told_clause` in `app/rooms/service.py`.
- An invite to the stage sends `room_invite` to a user who was not on stage, and removing a user sends `room_removed` to them.
- A start or a cancel writes all its notices with one `INSERT ... SELECT`, however many users there are, so the request does not hold a row per recipient and no statement has a long list of ids. Each user who asked to be told is marked as told in the same transaction.

## Notice kinds

All of them carry `{room_id, title, text, url}`, with `url` the site-relative page of the room, `/live/<id>`. They are listed in `app/moderation/rules.py` with the other kinds, and `/inbox` shows the `text` and links the `url`.

| Kind | Sentence | Extra data | Sent when |
| --- | --- | --- | --- |
| `room_started` | `<host> is live: <title>` | `host_id` | The room goes live, to the followers and the users who asked to be told. |
| `room_cancelled` | `The room "<title>" was cancelled.` | | The room is cancelled, to the users who asked to be told. |
| `room_invite` | `<name> invited you to speak in "<title>".` or `<name> invited you to co-host "<title>".` | `role` | A user who was not on stage is invited. |
| `room_removed` | `You were removed from the room "<title>".` | | A user is removed. |

`room_recap_ready` is the recap card's.

## Audit actions

Each is a row of `AuditLog` with `target_type` `audioroom` and `target_id` the room's id. Its `actor_id` is the user who acted, or `null` when the job did.

| Action | Detail | Written when |
| --- | --- | --- |
| `room_started` | | A room goes live. |
| `room_ended` | `reason`: `host` or `no_staff` | A live room ends. |
| `room_cancelled` | `reason`: `host` or `not_started` | A scheduled room is cancelled. |
| `room_role_changed` | `user_id`, `from_role`, `to_role`, and `reason` `left` or `moved` when the user left or was moved back | An invite, a move to listener, or a speaker or co-host who leaves. |
| `room_muted`, `room_unmuted` | `user_id` | A mute or an unmute that changes the flag. |
| `room_member_removed` | `user_id`, `role` | A user is removed. |

A request that changes nothing (a mute already in place, an invite to the role the user has, removing a user who was removed) writes no row.

## API endpoints

All of these are under `/api` and need a bearer token from `POST /api/tokens`. A request without one gets 401. A refusal has the shape `{"error": "<status text>", "message": "<reason>"}`. Timestamps are timezone-aware ISO 8601 strings. A body must be a JSON object, and `user_id` an integer (a bool or a string is a 400).

| Endpoint | Success | Errors |
| --- | --- | --- |
| `GET /api/audio-rooms?status=&page=&per_page=` | 200 paged rooms the caller can see | 400 `status` is not `scheduled`, `live`, `ended` or `cancelled` |
| `POST /api/audio-rooms` with `{title, tags?, audience?, starts_at}` or `{title, tags?, audience?, start_now: true}` | 201 the detail of the new room | 400 any invalid field, a body that is not an object, or both or neither of `starts_at` and `start_now` |
| `GET /api/audio-rooms/<id>` | 200 the detail | 404 unknown id, or a followers-only room the caller cannot see |
| `POST /api/audio-rooms/<id>/start`, `/end`, `/cancel` | 200 the detail | 403 not the host, 409 the room is not in a state that can make the move (names it) |
| `POST /api/audio-rooms/<id>/join` | 200 the detail | 403 the caller was removed and can still see the room, 404 the caller cannot see the room (a removed non-follower of a followers-only room included), 409 the room is not live, or `Room is full` |
| `POST /api/audio-rooms/<id>/leave` | 200 the detail, or `{id, left: true}` when the caller can no longer see the room | 404 the caller has never been in the room and cannot see it |
| `POST /api/audio-rooms/<id>/hand` | 200 the detail | 403 the caller is not in the room, 409 the room is not live (names it) or the caller is on stage |
| `DELETE /api/audio-rooms/<id>/hand?user_id=` | 200 the detail | 400 `user_id` is not a whole number, 403 not in the room, or not staff when `user_id` is another user, 404 that user is not in the room, 409 the room is not live (names it) |
| `POST /api/audio-rooms/<id>/invite` with `{user_id, role}` | 200 the detail | 400 `role` is not `speaker` or `cohost`, 403 not staff, or a co-host appointing one, 404 unknown user, 409 the room is over, the user is the host or was removed, 10 speakers or 2 co-hosts already, or a block with someone on stage |
| `POST /api/audio-rooms/<id>/mute`, `/unmute` with `{user_id}` | 200 the detail | 403 not staff, or the target is the host or a co-host and the caller is not the host, 404 the user is not in the room, 409 the room is not live or the user is a listener |
| `POST /api/audio-rooms/<id>/move-to-listener` with `{user_id}` | 200 the detail | 403 as for mute, 404, 409 the room is over, the user is a listener already, or `Room is full` |
| `POST /api/audio-rooms/<id>/remove` with `{user_id}` | 200 the detail | 403 as for mute, 404 the user was never in the room, 409 the room is over |
| `POST /api/audio-rooms/<id>/interest`, `DELETE /api/audio-rooms/<id>/interest` | 200 `{interested}` | 404, 409 on POST when the room is not scheduled |

`DELETE .../hand` lowers the caller's own hand when it has no `user_id`. A staff member names another user in the `user_id` query parameter, or in a JSON field. The query parameter must match `-?[0-9]{1,19}` whole: anything else (a sign other than a minus, spaces, a non-ASCII digit, a number of 20 or more digits) is a 400, and a whole number that no member has is a 404. An id that is not a room, and a followers-only room the caller cannot see, is a 404 on every route.

An item of the list is `{id, title, tags, audience, status, starts_at, started_at, ended_at, cancelled_at, end_reason, host {id, username}, counts {cohosts, speakers, listeners, hands}, _links {self}}`. A time that has not happened is `null`. `counts` are active members, so the host is in none of them. The detail adds `members`, the active members as `[{user {id, username}, role, muted, hand_raised}]` with the stage first (host, co-hosts, speakers) and then the listeners in the order they joined, `hands`, the raised hands as `[{user, raised_at}]` in the order they went up, `my_role` (`null` when the caller is not in the room), `my_hand_raised` and `interested`.

The list holds the live rooms first and then the scheduled ones, soonest first. With `status=ended` or `cancelled` it holds only those, newest start first, and with `scheduled` or `live` only those. It is paged with `db.paginate` in the usual `items`, `_meta` and `_links` shape. `per_page` defaults to 10 and is held between 1 and 100, a page past the end has no items, and the links keep the filter. Rooms the caller cannot see are not in it, and not in `_meta.total_items` either.

## The job

`rooms_tick(now=None)` in `app/rooms/jobs.py` does three things in this order. Each room is its own transaction: it is locked, checked again and moved by a conditional UPDATE, so a room that was cancelled, started or ended since it was listed is skipped. It returns a dict with four keys:

| Key | Step | Counts |
| --- | --- | --- |
| `cancelled` | Cancels the scheduled rooms whose start was 30 minutes ago or more (`LATE_CANCEL_AFTER`), with end reason `not_started`. A room 29 minutes late is left alone. | The rooms it cancelled. |
| `notified` | Tells the users who asked to be told about each room it cancelled, once each. | The `room_cancelled` notices it sent. |
| `ended` | Ends the live rooms whose staff were last seen 5 minutes ago or more (`STAFF_ABSENT_AFTER`; see Presence), with end reason `no_staff`. | The rooms it ended. |
| `failed` | A room that raised. It is logged by room id and exception class only, and left for the next run. | The rooms that failed. |

The third step deletes the signalling messages of the rooms that are `ended` or `cancelled` (see Signalling), a room at a time in batches of 1000 that are committed one by one, in the same bounds as the others (at most `TICK_BATCH` rooms, none started after `TICK_BUDGET_SECONDS`). It runs last, so a run that was busy ending rooms leaves it to the next. It has no key of its own in the result; a room whose purge raises is counted in `failed` and logged like any other.

Running the job twice, or from two processes at once, does the work once: a second run finds nothing to do, and each interested user is told once.

**A run is bounded.** One run moves at most `TICK_BATCH` (200) rooms in each step, in id order, and starts no room once it has run for `TICK_BUDGET_SECONDS` (240) seconds, which is well under the job lease. The first step (cancelling) stops starting rooms at half of that, 120 seconds into the run, and the second (ending) at the full 240, measured from the start of the run. A slow first step therefore cannot starve the second: the second has at least half the budget, and all of what the first did not use. A room that fails does not use up the batch, so rooms that keep failing cannot keep the others waiting. A room that fails every time is not given up on: each run tries it again, logs it and counts it in `failed`, until it can be moved or something else moves it. What a run leaves is picked up by the next, every `ROOMS_TICK_JOB_SECONDS` (60) seconds, and a run that stopped at its limit says so in the log. A test passes its own `clock`, a function that returns seconds, to `rooms_tick(now, clock=...)`; the scheduler passes none.

The job scheduler runs it under the name `rooms_tick` every `ROOMS_TICK_JOB_SECONDS` seconds (see `docs/environments.md`), and `flask jobs run rooms_tick` runs it once and prints the four counts.

## Chat

A member of a live room can post a line of text; anyone who can see the room can read the chat. The services are in `app/rooms/chat.py` and raise `RoomError` like the others. A line is `{id, user {id, username}, body, created_at}`.

| Rule | Value |
| --- | --- |
| Line | Trimmed, 1 to 280 characters (`LINE_MAX`), no control character and no lone surrogate. Anything else is a 400. |
| Rate | One line every 5 seconds for each user, in all rooms together (`LINE_GAP`). A second line sooner is a 429 with `Retry-After` set to the seconds left (1 to 5). A refused line and a deleted line do not change the turn: a deleted line still counts, a refused one never did. |
| Who posts | An active member of a live room. Order of the checks: 404 (cannot see the room), 409 (the room is not live: the message names its state, `This room is ended.`, even for a user who left it, as for a raised hand), 403 (not in the room), 400 (the line), 429. So chat is closed once the room ends. |
| Who deletes | The host, or a co-host who is still in the room. A line that is not in this room is a 404, a second delete changes nothing, and the delete is audited as `room_chat_deleted` (`line_id`, `user_id`). The host can still delete after the room ended. |
| Read | The last `limit` lines (default 50, at most 100), or the lines after the id `since`, oldest first, without deleted lines and without the lines of an author who is in a block with the reader, whichever of the two made it (the lines stay for everyone else). `last_id` is the newest line returned, else `since` held at no more than the newest line id there is, so a number no line ever had is not handed back as a place to resume from. A room that ended keeps its chat readable. |
| Kept | 30 days (`CHAT_KEEP`). The `chat_purge` job (`chat_purge_job(now=None)`, every `CHAT_PURGE_JOB_SECONDS`, daily) deletes the lines created before `now - 30 days`, in batches of 1000 that are committed one by one, and the signalling messages older than a day. The two halves are independent: one that raises is logged by exception class and the other still runs, and the first exception is raised at the end so that the run is noted as failed. It returns `{deleted, signals}`. |

Posting takes the room row and then the user's row, so a line never lands in a room that is ending and two requests of one user cannot both pass the rate limit.

A line is plain text and is stored as typed: it may hold bidirectional and zero-width characters (they are not control characters), so every view that shows chat must escape it and must not trust what it looks like.

## Signalling

The server relays WebRTC offers, answers and ICE candidates between the members of a live room (`app/rooms/signal.py`); it never touches the audio. A message is a row of `audio_room_signal` with a `kind` (`offer`, `answer`, `candidate` or `ice`), a `payload` (a JSON object of at most 16384 characters) and a recipient: one member (`to_user_id`) or, with none, every other member.

A user has one **join token** for each room (`audio_room_token`, UNIQUE on room and user and on the token), minted the first time they use the signalling of a room they are in, and returned by every poll. A call may present it in the `X-Room-Token` header (a POST also in a `token` field); a token that is not the caller's own for this room, or is not pure ASCII text (a lone surrogate in a JSON string included), is a 403. The token is a proof the client holds for its RTC layer, bound to the room and the user; it is not the gate. What authorises a call is the bearer token plus the caller's membership of the live room, checked on every call. The room services revoke the join token when the room ends or the user is removed, and a room that is `ended` or `cancelled` refuses all signalling with a 403, token or none. A room that has not started is a 409, a user who is not in the room, or has left it, a 403, and a room the user cannot see, an id that cannot match a row and a recipient who is not in the room are 404.

**Blocks.** A message addressed to a user who is in a block with the sender, whichever of the two made it, is a 404, as for someone who is not in the room. A poll never returns a message from a user who is in a block with the poller, addressed to everyone or to them, whenever it was sent.

**Limits.** One user sends at most 240 messages a minute (`RATE_LIMIT`, `RATE_WINDOW`), all rooms together: a listener who joins a stage of 10 speakers answers every one of them and sends its candidates in the first minute, which a lower limit stalled. A room takes at most 2000 messages in any 10 minutes (`BACKLOG_MAX`, `BACKLOG_WINDOW`), read or not. Only the last 10 minutes count towards that cap: the messages are still kept for a day (`SIGNAL_KEEP`) and purged then, but a room that was busy earlier is not shut out by them. Beyond either limit the answer is a 429 with `Retry-After` (for the sender, the seconds until the oldest message in the window ages out, at most 60; for a busy room, 60 (`BACKLOG_RETRY`) with the message `This room is busy, try again in a minute.`), through the same handler as the chat. The sender's row is taken after the room's, as the chat does, so two requests of one user cannot both pass the limit. A poll is not limited: it reads at most 100 messages (`POLL_LIMIT`) after `since`, and `last_id` is held as for the chat. The messages of a room that ended are deleted by the third step of `rooms_tick`, within a minute or two of the end, and the `chat_purge` job deletes the ones a day old whatever room they are in.

A message is only stored once everything is checked: the order is 404, 403, 409, 400 (unknown kind, a payload that is not an object or too long, a `to_user_id` that is not an integer or is the sender), then 404 for a recipient who is not an active member or is in a block with the sender, then 429. A `payload` must be a JSON object at most 8 levels deep (`PAYLOAD_DEPTH_MAX`) with no `NaN` or `Infinity`, which are not JSON and would break the poll of every member; one that is not is a 400, as is one over the size.

## Recap

When a room ends, the `room_recaps` job (`room_recaps_job(now=None)` in `app/rooms/recap.py`, every `ROOM_RECAPS_JOB_SECONDS`) writes its recap: one `audio_room_recap` row for each ended room (UNIQUE on the room) with a `status` of `pending`, `ready`, `unavailable` or `failed`, a `summary` and `topics_json`.

- **Attempts.** The job takes a pending row for one attempt by a conditional UPDATE that matches the number of `attempts` it read and adds one, so an attempt is made by one run however often and wherever the job runs, and a finished room is not asked about again. A call that times out, fails (`http_error`) or comes back unreadable (`bad_body`) leaves the row `pending` (the `error` column notes the outcome, never any text) and it is due again `attempts` x 5 minutes after the call ended, at most 3 attempts in all; the third failure makes it `failed`, logged by room and outcome (there is no notice kind for it). An attempt that was taken and never ended, because the run died or raised, is retried the same way, and one whose third attempt never ended is made `failed` with the error `interrupted` once 15 minutes have passed since it started. Only an answer in the wrong shape after the one repair call (`bad_schema`) is final at once. While a row waits, its `generated_at` is when the last call ended, read from the wall clock as it ends (the job's `wall`), and the wait is counted from there, not from the start of the run, which may be minutes older; for an attempt that never ended it is when the attempt was taken.
- **No call.** With no key (`gemini_enabled()` is false), with no chat line that was not deleted (nothing to summarise: `error` is `few_lines`; a room with even one line is asked about) or when the day's quota is spent (`error` is `quota`) no call is made and the status is `unavailable`; the ended page says "Recap unavailable". The same goes for a failed recap. The host can still post by hand.
- **Quota.** For each attempt, before any call, the job reserves one use of `usage` (scope `room_recap`, `usage.reserve`), first from the day of all hosts (at most 500 a UTC day, `CALLS_PER_DAY`) and then from the host's own day (at most 20, `HOST_CALLS_PER_DAY`). The day of all hosts goes first, so when it is spent nothing is taken from the host's day; a host who is over their own cap has, by the time the room is refused, taken one use of the day of all hosts. A use is a reservation, not a request: one reservation can cover up to two upstream calls, since an answer in the wrong shape is asked for once more (the repair call of `generate_json`), so the caps count recaps tried and the requests to Gemini are in `gemini_call`. A retry reserves again, since it is another attempt.
- The Gemini feature is `room_recap` (prompt version `p2`). The prompt holds the title and at most the last 300 chat lines that were not deleted, and never a username. The call is recorded in `gemini_call` like every call (counts and codes only); the prompt and the answer are never stored or logged. No database transaction is open while Gemini answers: what the call needs is read first as plain values and the session is rolled back right before it.
- The answer is kept only if it is a JSON object with a `summary` of 1 to 80 words and `topics`, at most 5 strings of at most 40 characters each, all without control characters, and with no link (`://`, `www.`), bare web address or `@` (which rules out every email address) in any topic (the checks of the weekly digest, read without the format characters, `app/digest/service.py`); otherwise Gemini is asked once more (the repair call of `generate_json`) and then the recap is `failed`. A summary that holds one of those is not a reason to fail the recap, since a name such as `ASP.NET`, `Last.fm` or `Amazon.com` reads as a web address: the summary is dropped (`summary` is null) and the valid topics are kept, so the recap is `ready` with no summary and no second call is made.
- A summary that holds, as a whole word in any case, the username of anyone who was in the room (its host, every member, every user who wrote a line) is dropped (`summary` is null) and the topics stay; a topic that does the same is dropped alone. So a recap that names a user is never shown.
- When a recap is `ready` and has a summary or topics the host gets a `room_recap_ready` notice (`{room_id, title, text, url}`), once.
- The job does at most 20 rooms a run and starts none after 240 seconds. It returns `{ready, unavailable, failed}`: a room whose attempt is put off is counted when it ends.

`POST /api/audio-rooms/<id>/recap-post` posts as the host about an ended room: `"<short text> <address of the ended page>"` in at most 140 characters, the address being `/live/<id>` on `PUBLIC_BASE_URL` (the address of the request when that is empty). The body may hold `{text}`, the host's own short text (a 400 when it does not fit, the message says how many characters are left, or is empty). Without one the text is made from the title of the room alone, `Recap: <title>` or the title, whichever fits first, and only for a public room: it is never taken from the chat or from the summary, which nobody reviewed, and a room for followers only needs the host's own text (a 400 without). It needs no summary, so a room whose recap is unavailable can still be posted about, but the room must be ended and its recap row must exist and not be pending (a 409 until the job has finished with it). A room is posted about once (409 after), only the host can (403), and a host who cannot post (a posting block) gets a 403. The post's id is kept in the recap row.

## Chat, signalling and recap endpoints

All of these are under `/api`, need a bearer token, and refuse as the table above says; an id that cannot match a row is a 404.

| Endpoint | Success | Errors |
| --- | --- | --- |
| `GET /api/audio-rooms/<id>/chat?since=&limit=` | 200 `{items, last_id}` | 400 `since` or `limit` is not a whole number, 404 |
| `POST /api/audio-rooms/<id>/chat` with `{body}` | 201 the line | 400, 403, 404, 409, 429 with `Retry-After` |
| `DELETE /api/audio-rooms/<id>/chat/<line_id>` | 200 `{id, deleted: true}` | 403 not staff, 404 |
| `GET /api/audio-rooms/<id>/signal?since=` | 200 `{token, items, last_id}` | 400 `since` is not a whole number, 403, 404, 409 |
| `POST /api/audio-rooms/<id>/signal` with `{kind, payload, to_user_id?, token?}` | 201 the message `{id, from_user_id, to_user_id, kind, payload, created_at}` | 400, 403, 404, 409, 429 with `Retry-After` |
| `GET /api/audio-rooms/<id>/recap` | 200 `{status, summary, topics, post_id, generated_at}` (`pending` until the job reaches the room) | 404, 409 the room is not over |
| `POST /api/audio-rooms/<id>/recap-post` with `{text?}` | 201 `{post_id, body}` | 400, 403, 404, 409 (the room is not over, its recap is not settled yet, or it was posted) |


## Web pages

The pages need a signed-in user. They call the services of `app/rooms` directly, as the API does, so every rule above holds on them; a refusal is a `RoomError` and the page says it the way the events pages do: a 404 is the error page (an unknown id, an id above 2^63 - 1, and a followers-only room the viewer cannot see, which looks the same), a 403 is a page that gives the reason, and a 400, 409 or 429 is said on the room page (the schedule form shows it above the form, with what was typed kept and status 400).

| Page | What it shows |
| --- | --- |
| `GET /live` | The rooms the viewer can see, live first and then scheduled, soonest first, in pages. `?status=live`, `scheduled` or `ended` filters, and an `ended` list is newest first. A followers-only room is listed only for the host, a follower or a speaker on stage. Each row has the title (shortened by CSS, the whole title is the link text and its `title`), host, start time, audience badge, status badge and, for a live room, the listener count. |
| `GET /live/new` | The form: title (at most 80 characters, said by the service), up to 3 tags separated by commas, audience, and a start time in UTC (up to 14 days ahead). "Schedule room" is the first button, so Enter in a field never starts a live room; "Start now" opens the room at once and tells the followers. |
| `GET /live/<id>` | The room. Scheduled: the start time, the host's Start and Cancel buttons, an "interest" button for everyone else, the stage with whoever was invited, and the staff's invite form. Live: the panel, the audio, the chat. Ended: the ended page. Cancelled: a banner. |

**The live panel** lists who is on stage with their role and a Muted badge, the raised hands in the order they went up and the listeners (the 100 who joined first, in the order they joined, and the rest counted). Controls are shown by role and are all real buttons: a non-member sees Join room (the 501st listener gets the message `Room is full`); a listener sees Raise hand or Lower my hand, and Leave room; the host also sees End room. The host and co-hosts (a co-host only for speakers) see Mute or Unmute, Move to listeners and Remove next to a stage member, Remove next to a listener, and Invite to speak and Lower hand next to a raised hand; the invite form takes a username and a role (only the host can appoint a co-host). The page does not hide a control to keep the rule: the service refuses a request that a role has no right to make, whatever the markup.

**Polling.** The page's script asks `GET /live/<id>/state` every 2 seconds and shows the panel and the chat again when their digest changed, so who is on stage, mute states, raised hands and the chat show within 3 seconds. The poll of the host or a co-host keeps a live room attended, as the API's state poll does (Presence above). When the room's status or the viewer's role changed, the page reloads. The Live page asks `GET /live/list` every 5 seconds the same way. What a poll gets back is data, not markup: the panel, the chat and the list are trees of nodes (`app/main/room_trees.py`: a tag, its attributes and its children, where text is a string), the same trees the server turns into the HTML of the first page, and `room.js` builds the DOM from them with `textContent` and text nodes only, so nothing a user wrote is read as markup and only the attributes the trees use are set, and an address must be a path of this site (one slash, not followed by another slash or a backslash, which a browser would read as another host).

Polls are gentle with the server. A poll that fails (a network error, a 5xx, a 429) is tried again after twice as long each time, with jitter, up to a minute, and never sooner than the `Retry-After` the server sent (a wait of more than a minute is read as a minute); the first poll that succeeds goes back to the usual rhythm, and "Connection lost. Trying again." shows meanwhile. An answer that is not JSON where JSON was asked for (the sign-in page, which is what a session that ended is redirected to) stops the polls, and the user is sent to sign in, and back to the page they were on, not to the address of the poll. A tab that is hidden stops asking, for the room page, the list and the signalling alike; the host, co-hosts and speakers still poll in a hidden tab, every 15 seconds, so that the room is not ended as unattended and their connections still get answered. A listener's hidden tab still makes one state poll about every 10 minutes: it refreshes the page's CSRF token, which lasts an hour, so that closing a tab that was hidden for longer can still leave the room (see Leaving).

**Acting without leaving the page.** A button or form of the room page is a plain HTML post to `POST /live/<id>/<action>` (`start`, `end`, `cancel`, `join`, `leave`, `hand`, `lower-hand`, `invite`, `mute`, `unmute`, `to-listener`, `remove`, `interest`, `uninterest`, `chat`, `chat-delete`, `recap-post`) with the page's CSRF token, answered with a redirect and a flash message. The script posts the same form with `X-Requested-With: fetch` and gets `{ok, message}` or the refusal as `{error, message}` with its status (a 429 carries `Retry-After`), shows the message in the page and refreshes the panel, so the audio is not interrupted by a reload. The chat box shows a count against the 280 characters, and the limit of one line every 5 seconds comes back as the service's message.

**Session twins of the API.** A browser session has no bearer token, so the script uses `GET /live/<id>/state` and `GET` and `POST /live/<id>/signal`, which answer what `/api/audio-rooms/<id>/signal` answers (the same functions): the join token goes in `X-Room-Token` and a POST also needs the page's CSRF token in `X-CSRFToken`. The page refreshes that token with every poll, so a long room outlives the hour a token is good for. The state poll answers `{status, my_role, csrf, members, panel, panel_version, chat, chat_version}` and the list answers `{nodes, version}`.

**Leaving.** When the page is closed or left (`pagehide`) the audio stops, and a listener also leaves the room: the script posts the Leave button's own action, `POST /live/<id>/leave`, with `navigator.sendBeacon` as a form holding the page's `csrf_token` (and `via=beacon`, which makes the answer JSON and leaves no flash message), so that a closed tab does not keep a place among the 500 or keep every speaker offering it a connection. The route checks the token as it does for the button, and refuses a beacon without it. The services are not changed: it is the ordinary leave. A reload of the page is not a leave (the page marks its own reloads), and a listener who reloads or comes back to the page within 15 seconds of leaving it by another way is put back in the room. A host, a co-host or a speaker who closes the tab keeps their place on stage until the room ends or the staff move them, since there are few of them and a reload must not cost a speaker the stage. A browser that crashes, or a device that loses its network, sends nothing, so that listener stays in the room until the room ends.

**The ended page** shows the title, host, when it ended, the duration, the peak listeners and the speaker count, then the recap, the chat (read only; the host can still delete a line) and, for the host, the Post recap form. The numbers are read from the member rows and the audit log (`app/rooms/summary.py`), since nothing stores them: the peak is the most members who were listeners when the room ended and were present at once, counting a member who left and came back from the first time they joined (so it can run a little high), and the speaker count is the host plus everyone who was on stage at the end or was given a speaker or co-host role on the way. The recap is the summary and the topics when it has any, and otherwise `Recap unavailable`. For the 30 minutes after a room ended, a recap the job has not settled says that it is still being prepared and the page reloads itself every 30 seconds, at most 10 times in a tab; after that, or for a room that ended longer ago and has no recap row, the page says `Recap unavailable` and stops reloading. A summary or topic that names a user of the room is never shown: it is checked again when the page is built, with the checks of the recap job. A host who has not posted sees a text field and the Post recap button once the recap is settled (it is not shown while the recap is pending or has no row, where the service would answer 409). It calls the same `recap.post_recap` as `POST /api/audio-rooms/<id>/recap-post`, and the text may be empty for a public room; once posted, everyone sees a link to the post.

**Test ids** are keyed to the record: `room-row-<room id>`, `stage-member-<user id>`, `hand-<user id>`, `listener-<user id>`, `mute-<user id>`, `remove-<user id>`, `chat-line-<line id>`, `chat-delete-<line id>` and so on, never to a position. Fixed controls have fixed names: `join-room`, `leave-room`, `raise-hand`, `end-room`, `start-room`, `cancel-room`, `interest-add`, `chat-input`, `chat-send`, `recap-post`.

### Audio and its capacity limit

`app/static/webrtc.js` carries the audio as a peer mesh over the signalling relay. Everyone on stage sends their microphone to every other member of the room, and a listener receives every stage member; a muted speaker's track is switched off by that speaker's own browser: a mute is enforced by the client only, which is inherent to a mesh, since the audio never passes through the server, so a modified client can keep sending. Moving the speaker to the listeners or removing them is what the server can do. Of two members who need a connection, the one with the lower user id makes the offer. An offer or an answer carries its ICE candidates already in the description (gathered for at most 2.5 seconds first), so a connection costs two relay messages, not a dozen. The client polls the relay every second (with the backoff and the hidden-tab rule of Polling) with its join token, answers only the newest offer of each sender, ignores an answer that is not for its current offer, and stops everything when the room ends, the viewer leaves or is removed, or the relay answers 403, 404 or 409. It needs the browser's WebRTC and, to speak, a microphone on a secure origin; when sound is blocked the page shows a Turn on sound button. The ICE servers come from `ROOM_ICE_SERVERS` (see `.env.example`), which is empty unless it is set: without a STUN server only browsers that can reach each other directly hear each other, so audio over the internet needs the variable. `webrtc.js` hands over the URLs only, so a TURN server that needs a username and password cannot be configured.

**The limit.** The app enforces 10 speakers and 500 listeners, but a mesh cannot serve 500 listeners with good audio. Every stage member keeps one connection per member they send to, so with 500 listeners a speaker holds 500 upstream audio streams, which no home connection or browser sustains, and the relay's 240 messages a minute per user is also reached while a large room fills. A mesh stays good up to about 10 to 15 connections for each speaker: a handful of speakers and a few dozen listeners. Beyond that the audio stutters or drops for the people at the far end: the 500 listeners are the room's capacity rule, not a promise of audio quality. Serving a big audience needs a media server (an SFU), which would replace `webrtc.js` and keep the relay for its own signalling.
