# Analytics events and rollups

What happens to a creator's account and posts is written down as raw events
and rolled up into one row per creator and day. The dashboard, the exports and
the weekly insights read the rollups; nothing reads the raw events but the
rollup job.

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
| `link_click` | `/out/<post_id>/<n>` | every click |
| `follow`, `unfollow` | `User.follow`, `User.unfollow` | every change |
| `tip`, `subscriber_new` | the tips and subscriptions services | every one |
| `reply`, `repost` | nobody: no UI | accepted, stored nowhere, counted 0 |

The owner looking at their own account is not an audience: a `post_view`,
`profile_visit`, `link_click` or `like` by the creator is left out. An
anonymous viewer shares one dedupe key, so nobody inflates a count without
signing in.

The dedupe key lives in the nullable `UNIQUE` column `dedupe_key`
(`post_view:<actor>:<post>:<YYYYMMDDHH>`, `profile_visit:<actor>:<creator>:<YYYYMMDDHH>`,
`like:<actor>:<post>`; the hour is in UTC). A duplicate is found by one lookup,
and a duplicate that a concurrent request stored in between raises
`IntegrityError` inside a savepoint: the savepoint is rolled back, the event is
a no-op and whatever else the caller staged is untouched.

`record_events(items)` is the same for many `(kind, creator_id, post_id,
actor_id, occurred_at)` tuples with a constant number of queries: one for the
creators, one for the known keys, one insert and one upsert of the dirty days.

## What the pages tell analytics

A page does not write events while it renders. `post_view` (the template
helper) and the profile page queue what they showed in `flask.g`, and
`flush_queue`, an `after_app_request` function in `app/main/creator_hooks.py`,
stores the queue with one `record_events` call and commits. So a listing of 50
posts costs the same queries as a listing of one, a page that answers an error
stores nothing, and only a `GET` counts (a `HEAD` from a monitor does not).
A failure to store is logged by its exception class and never reaches the
reader.

Not a view: a locked post, the author's own view, and a post that is hidden or
that a moderation step hid (the viewer is a moderator or the author reading
their own moderated post). Moderation pages do not use the helper at all.

## Links

`GET /out/<post_id>/<n>` redirects to the n-th (counted from 1) `http` or
`https` URL in the text of the post, and records a `link_click`. It takes
nothing from the request (no `url` parameter), so it is not an open redirect.
It answers 404 for a post id outside `1..2**63-1`, a post the viewer cannot see
(hidden, for anyone but an admin) or cannot read (locked), and an `n` with no
URL; a signed-out visitor is sent to the sign-in page. `post_urls(body)` in
`app/analytics/links.py` is the one place that finds the URLs: whatever links
a post to `/out` must number them with it.

## Rollups

`rollup_day` has one row per creator and day, `rollup_post_day` one per post
and day with the post's own totals. A day is the calendar day in the creator's
zone (`User.effective_timezone()`), both when an event marks it dirty and when
the job reads it.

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
stay.

## Tests

`test_analytics_rollup.py`: the jobs take an injected `now`, and events an
injected `occurred_at`, so no test depends on the clock.
