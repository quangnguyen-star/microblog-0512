# Analytics events and rollups

What happens to a creator's account and posts is written down as raw events
and rolled up into one row per creator and day. The dashboard, the exports and
the weekly insights read the rollups; nothing reads the raw events but the
rollup job and the best hour of the week on the dashboard, which needs the
hour of each event (`docs/creator-analytics.md`).

| Piece | File |
| --- | --- |
| Raw events, the dedupe keys, the dirty markers | `app/analytics/events.py` |
| What the pages and routes tell analytics | `app/analytics/hooks.py` |
| The links of a post | `app/analytics/links.py` |
| `analytics_rollup` (`rollup_job`) | `app/analytics/rollup.py` |
| `analytics_purge` (`purge_job`) | `app/analytics/jobs.py` |
| `GET /out/<post_id>/<n>` | `app/main/out_routes.py` |
| `analytics_insights` (`insights_job`), the insights card | `app/analytics/insights.py` |
| `GET /api/me/insights`, `PUT /api/me/insights/email` | `app/api/analytics_insights.py` |
| The dashboard box and its email form | `app/templates/creator_analytics/_insights.html`, `app/main/insights_routes.py` |

## Recording an event

`record_event(kind, creator_id, post_id=None, actor_id=None, occurred_at=None)`
stages an `analytics_event` row and marks the creator's day dirty
(`rollup_dirty`) in the caller's transaction. It never commits; the caller
does. `occurred_at` is a datetime in UTC (now when omitted; an aware datetime
is converted). It returns the new `AnalyticsEvent`, or `None` when it adds
nothing. An unknown kind is a `ValueError`.

| Kind | Recorded by | Counted |
| --- | --- | --- |
| `post_view` | a page that shows a post | once per viewer, post and hour |
| `profile_visit` | the profile page | once per viewer, profile and hour |
| `like` | `app/feed/likes.py`, the first like only | once per actor and post |
| `link_click` | `/out/<post_id>/<n>` | once per viewer, post, link number and hour |
| `follow`, `unfollow` | `User.follow`, `User.unfollow` | every change |
| `tip`, `subscriber_new` | the tips and subscriptions services | every one |
| `reply`, `repost` | nobody: no UI | accepted, stored nowhere, counted 0 |

The owner looking at their own account is not an audience: a `post_view`,
`profile_visit`, `link_click` or `like` by the creator is left out. So is a
visitor who is not signed in: a `post_view`, `profile_visit`, `link_click` or
`like` without an `actor_id` records nothing (no row, no dirty day), because
all of them would share one dedupe key and one visitor could not be told from
another. The numbers are therefore the views, visits and clicks of signed-in
readers; the pages that show posts require a sign-in anyway.

The dedupe key lives in the nullable `UNIQUE` column `dedupe_key`
(`post_view:<actor>:<post>:<YYYYMMDDHH>`, `profile_visit:<actor>:<creator>:<YYYYMMDDHH>`,
`link_click:<actor>:<post>:<n>:<YYYYMMDDHH>`, `like:<actor>:<post>`; the hour
is in UTC). `record_event` takes the link number `n` as `link_number`; a
`link_click` recorded without one has no key and is counted every time. A
duplicate is found by one lookup,
and a duplicate that a concurrent request stored in between raises
`IntegrityError` inside a savepoint: the savepoint is rolled back, the event is
a no-op and whatever else the caller staged is untouched.

`record_events(items)` is the same for many `(kind, creator_id, post_id,
actor_id, occurred_at)` tuples (a sixth item is the link number) with a
constant number of queries: one for the creators, one for the known keys, one
insert and one upsert of the dirty days.

### A like or a follow never fails because of analytics

`hooks.record_staged` is how the like (`app/feed/likes.py`) and `User.follow` /
`User.unfollow` record their event. It flushes the caller's own pending rows
first, so a failure of theirs is not hidden, then runs the whole of
`record_event` (the creator lookup, the known-key lookup, the insert) under one
savepoint. Any exception is caught, only its class is logged, and the savepoint
is rolled back: the like or the follow is saved by the caller's single commit
as if analytics did not exist. It never commits and never rolls back the
caller's transaction.

Retention note: the purge deletes an event together with its dedupe key, so a
like that is undone and redone after the 90 days of raw events have passed
records a second `like` event, and the creator's total for the day of the
second like counts it. Within the 90 days a like is counted once however often
it is undone and redone.

## What the pages tell analytics

A page does not write events while it renders. `post_view` (the template
helper) and the profile page queue what they showed in `flask.g`, and
`flush_queue`, an `after_app_request` function in `app/main/creator_hooks.py`,
stores the queue with one `record_events` call and commits. So a listing of 50
posts costs the same queries as a listing of one, a page that answers an error
stores nothing, and only a `GET` counts (a `HEAD` from a monitor does not).
A failure to store is logged by its exception class and never reaches the
reader.

Not a view: a visitor who is not signed in, a locked post, the author's own
view, and a post that is hidden or
that a moderation step hid (the viewer is a moderator or the author reading
their own moderated post). Moderation pages do not use the helper at all.

## Links

`GET /out/<post_id>/<n>` redirects to the n-th (counted from 1) `http` or
`https` URL in the text of the post, and records a `link_click`, once per viewer,
post, link number and hour: following the same link again within the hour
adds no row and marks no day, a different link of the post or the next hour is
a new click. It takes nothing from the request (no `url` parameter), so it is
not an open redirect.
It answers 404 for a post id outside `1..2**63-1`, a post the viewer cannot see
(hidden, for anyone but an admin) or cannot read (locked), and an `n` with no
URL; a signed-out visitor is sent to the sign-in page (and records nothing).

`url_spans(body)` in `app/analytics/links.py` is the one place that finds and
numbers the URLs (`post_urls` and `nth_url`, which `/out` uses, are made from
it). Text that looks like a URL but that a redirect cannot use is not a link:
it is skipped and takes no number, in `/out` and in the rendered post alike, so
the number of a link never differs between the page and the redirect. That is a
URL that `urlsplit` refuses (`http://[oops`, `http://[abc]/x`, a host that
breaks NFKC), one with an invalid port (`http://a:99999/`, `http://a:abc/`), one
with an empty or over-63-character host label (`http://a..b/`), and one with no
host (`http://:80/`, `http://user@/`). `/out` checks the address once more with
`werkzeug.urls.iri_to_uri` before it records anything, and answers 404 with no
click if that raises.

### The links of a rendered post

`post/_body.html` prints the text of a post through the `linkify` filter
(`app/main/creator_hooks.py`, `app/analytics/links.py:linkify`). The text is
escaped as before; each URL that `url_spans` numbers becomes
`<a href="/out/<post_id>/<n>" rel="nofollow noopener" target="_blank">` showing
the URL as it was written, so a link click can be recorded from the page. The
punctuation that ends a sentence stays outside the link, and so does a closing
`)`, `]` or `}` unless it balances an opener inside the URL (the brackets of
`.../Python_(programming_language)` and `http://[::1]` are the URL's own, the
`)` of "(see https://a.com/x)" is not). A locked or hidden
post is only escaped and has no links. Nothing but those anchors is markup, and
the filter makes no query.

## Rollups

`rollup_day` has one row per creator and day, `rollup_post_day` one per post
and day with the post's own totals. A day is the calendar day in the creator's
zone (`User.effective_timezone()`), both when an event marks it dirty and when
the job reads it, and both cut it with the one helper `events.day_bounds`
(`events.local_day` is defined from it, so an event always lies in the day it
marks). A day starts at the first moment the zone's clock shows its midnight
(the first of two when the clocks go back at midnight, as in America/Havana
in November, so that day lasts 25 hours; the first moment after the gap when
the clocks go forward over it) and ends where the next one starts, so a day
can last 23 or 25 hours.

The zone is the creator's zone at the time a day is cut. A creator who changes
their time zone (or country, when no zone is set) moves the edges of their
days: a day already rolled up keeps its numbers until something marks it dirty,
and the next recompute of that old day (a late event, or a marker left over)
cuts it in the new zone, so the numbers of an old day can change then. Days
outside the raw window are frozen and never change.

`analytics_rollup` (`rollup_job(now=None) -> dict`, every
`ANALYTICS_ROLLUP_JOB_SECONDS`, 900) takes the oldest dirty markers, at most
2000 a run, and for each creator-day:

1. counts the raw events of the day by kind, and by post and kind;
2. writes `rollup_day` and `rollup_post_day` so that they say exactly that
   (recomputed, never incremented), touching only what differs, so `computed_at`
   moves only when a number does; a post with no events that day loses its row;
3. deletes the marker only if its `marked_at` is still the one it read, then
   commits. An event that arrives meanwhile marks the day again and the next run
   recomputes it: a late event updates its day.

It returns `{'changed': n, 'unchanged': n, 'frozen': n, 'skipped': n}`. Run it
again straight away and every count is 0 and no row changes.

A day that is not wholly inside the raw window (`RAW_DAYS`, 90 days, before
`now`) is frozen: its raw events may be purged, so recomputing it would lose
numbers. Its marker is dropped and the rollup stays as it is.

`earnings_cents` of `rollup_day` is not made from events (an event carries no
amount) and the job leaves it as it is. Replies and reposts count 0.

## Purge

`analytics_purge` (`purge_job(now=None) -> dict`, every
`ANALYTICS_PURGE_JOB_SECONDS`, 86400) deletes the raw events whose
`occurred_at` is more than 90 days before `now`, in chunks of 5000 that each
commit and at most 200000 a run, and returns `{'deleted': n}`. The rollups
stay. The dirty markers (`rollup_dirty`) are not touched by the purge: the rollup
job owns them.

## Weekly insights

`analytics_insights` (`insights_job(now=None) -> dict`, every
`ANALYTICS_INSIGHTS_JOB_SECONDS`, 3600) does something only on a Monday (UTC).
It writes one `insight_week` row per creator and ISO week, `UNIQUE (creator,
iso_week)`, where the week is the one the job runs in (`2026-W50`) and the
figures are those of the seven days before it. A creator who has a row for the
week is not looked at again, so a rerun, or two runners, write nothing twice.
A creator waits, with no row, for a later run of the same Monday while

- their own calendar still shows Sunday (a zone west of UTC early on the
  Monday), or
- `rollup_dirty` holds a day among the 14 the figures read (last week and the
  week before): the rollups are not final yet, and the week is never written
  from figures that are about to change.

Bots are skipped. One run writes at most 200 rows. Writing and emailing share
one deadline of 240 seconds, set when the run starts: no creator and no email
is started after it, so the run ends well inside the job lease (what it can
still be in the middle of is one creator or one email), and the rest is the
next hourly run's. The creators come from one query per page of 100, with
their time zone and the dirty check in it.

Each row holds a `status` and `insights_json`, a list of texts:

| Status | Meaning |
| --- | --- |
| `ready` | the answer was read; the list may be empty (a week with no activity at all, written without a call, or an answer that nothing survived) |
| `unavailable` | there was no Gemini key (whatever the creator did that week; nothing is sent), the answer never took the right shape (`bad_schema`, after the one repair call), or the creator's calls of the day were spent (see below); the week is not tried again |

A call that fails in a way that may pass (a timeout, an HTTP error, a body
with no text) writes **no row**: the creator is counted as `retry`, and the
next hourly run of the same Monday asks again. What that can cost is bounded
by the creator's calls of the day: each Gemini call, the repair call
included, first takes one of `CALLS_PER_DAY` (2) from
`usage.reserve('weekly_insights', creator, ...)`. When none is left (two calls
that failed, or a call and a repair) nothing is sent and the week is written
as `unavailable`: the job does nothing on the days after the Monday, so no
later run would ask again, and without the row the box would say "Your first
insights arrive on Monday" all week. The next Monday has its own calls. The
reservation comes after the key check and after a week with no activity has
been ruled out, so neither spends a call, and it commits the session, so no
transaction is open while the call is out.

The Gemini feature is `weekly_insights` (`prompt_version` `p1`, JSON mode
through `gemini.generate_json`). The prompt carries the numbers of last week
and of the week before (post views, profile visits, likes, link clicks, tips,
new subscribers, followers gained and lost, and earnings in dollars) and
nothing else: no name, no post text. The counts are the sums of the rollups;
the earnings are not: `rollup_day.earnings_cents` is not made from anything,
so they are the dashboard's `earned_between` (the `earning` and `fee` rows of
the creator's ledger account, `earnings.EARNED_TYPES`, net of the fee, before
refunds) over the creator's own calendar days, cut by `events.day_bounds`,
and a negative amount reads `-1.50`.

The answer is `{"insights": [...]}` and it is validated:

- at most 4 insights are kept, each one line of at most 140 characters; a
  longer one, a blank one, a repeat and one with a control, format or
  private-use character are dropped;
- one with a link, an email address, an `@handle` or a bare web address is
  dropped (read after NFKC, with the patterns of `app.digest.service`);
- one with a percentage (`%`, `percent`, `per cent`), a number followed by
  `k`, `m`, `b` or `x`, a fraction, a multiple (`half`, `twice`, `double`,
  `triple`) or a size in words (`hundreds`, `thousand`, `dozen`) is dropped
  whatever its digits, because the figure it stands for is not one of the
  prompt's;
- every other number must be one of the figures of a label the sentence
  names, of either week: "viewed 120 times" is grounded in post views, and
  "viewed 7 times" is dropped even though 7 is the likes. A sentence with a
  number and no label is dropped; a sentence with several labels may use any
  of their figures. Numbers are compared by value after NFKC, so `1,234` is
  `1234`, `12.0` is `12` and `-$1.50` is `-1.5`; an English number word
  (`twelve`, `twenty-five`) counts as a number too;
- digits that a reader would group differently (`12,5`, `12,34`, `1,23,456`,
  `1 234`) cannot be checked, and the insight is dropped.

The check works on values, so it has a limit: a difference or a total the
model worked out is dropped when its number is not a figure of the label the
sentence names, and a percentage, a multiple or a fraction is dropped always,
but a worked-out number that happens to equal one of that label's figures
cannot be told from it. The prompt tells the model not to work figures out.
What was dropped for its numbers is counted as `dropped`.

The email is off by default (`user.email_insights`). The job sends it once per
creator and week to creators who have it on and a `ready` row with at least one
insight, in the same Monday's runs, so a creator who turns it on on the Monday
still gets it. `emailed_at` is claimed with a conditional UPDATE before the
send, and the same UPDATE checks that the creator still is one with the email
on, so an opt-out between the candidate read and the claim sends nothing; a
send that fails gives the claim back and the next run tries again, and a run
that dies mid-send leaves the claim, so no one gets it twice.

The card (`insights.insights_of(creator)`) shows the newest row:
`{week, status, insights, email_enabled}` with `status` `ready`, `unavailable`
or `none` (no row yet and a key is set). With no row and no key the status is
`unavailable`: the box says "Insights unavailable" and every number of the
dashboard still shows, as it does when reading the card fails.
`creator_analytics/_insights.html` reads the card through the `insights_box()`
template helper, so the dashboard includes it without passing anything; its
form posts to `POST /creator/analytics/insights/email`, and the testids of the
list and its items carry the week (`insights-item-2026-W50`), never a position.

`GET /api/me/insights` answers the card, and `PUT /api/me/insights/email` takes
`{"enabled": true|false}` (anything else is a 400) and answers the card. Both
need a token and Creator mode (401, 403), and answer errors as
`AnalyticsError`.

## Tests

`test_analytics_insights.py` (injected clock, a fake Gemini) and
`test_analytics_rollup.py`: the jobs take an injected `now`, and events an
injected `occurred_at`, so no test depends on the clock.
