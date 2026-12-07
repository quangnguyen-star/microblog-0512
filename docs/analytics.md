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

## Tests

`test_analytics_rollup.py`: the jobs take an injected `now`, and events an
injected `occurred_at`, so no test depends on the clock.
