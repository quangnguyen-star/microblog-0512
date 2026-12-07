# Creator analytics dashboard

A creator's dashboard shows how the account did over a range of days, with the
same figures for the range of the same length just before it. It reads the
rollups of `docs/analytics.md` and the ledger of `docs/payments.md`; nothing
on it calls Gemini, so it loads, with all its numbers, when `GEMINI_API_KEY`
is not set.

| Piece | File |
| --- | --- |
| Ranges and the previous range | `app/analytics/ranges.py` |
| The figures, the top posts, the best hour, the platform totals | `app/analytics/dashboard.py` |
| The country and age split of the followers | `app/analytics/audience.py` |
| The page `GET /creator/analytics` | `app/main/creator_analytics_routes.py`, `app/templates/creator_analytics/dashboard.html` |
| `GET /api/analytics`, `GET /api/admin/analytics` | `app/api/analytics.py` |

## Ranges

A range is whole calendar days in the creator's time zone
(`User.effective_timezone()`), the first and the last day both included.

| `range` | Days |
| --- | --- |
| `7`, `28`, `90` | The last 7, 28 or 90 days, the last of them today. `28` when `range` is left out. |
| `custom` | `from` to `to` as `YYYY-MM-DD`, at most 365 days, not starting before 2000-01-01, not ending in the future. |

`from` and `to` are read only for `custom`. Anything else is a 400
(`AnalyticsError`) that names what is wrong: an unknown `range`, a missing,
unreadable or reversed date, a range over 365 days, a `to` after today. On the
page the 400 shows under the message with the default range, and the From and
To the user typed stay in their fields.

The previous range is the same number of days ending the day before the range
starts (a range of 28 days ending on the 28th of a month is compared with the
28 days before its first day). Today is a partial day, so a range that ends
today compares a day that is not over with a whole one.

## The figures

Each figure of the range comes as `{value, previous, change, change_percent}`:
`change` is `value - previous` (in points for the rate), `change_percent` is
the change over `previous` as a percentage rounded half up to one decimal, and
is `null` when `previous` is 0 or either side is `null`.

| Figure | Where it is read |
| --- | --- |
| `followers_gained`, `followers_lost` | the sums of `rollup_day.followers_gained` and `followers_lost` |
| `views` | the sum of `rollup_day.post_views` |
| `engagements` | the sums of `rollup_day.likes`, `replies` and `reposts` |
| `engagement_rate` | (likes + replies + reposts) over views, as a percentage rounded half up to two decimals; `null`, shown as n/a, when views are 0 |
| `earnings_cents` | the ledger: the `earning` and `fee` rows of the creator's `user:<id>` account written in the range, net of the platform's fee, the "earned" of the earnings page (a refund is shown there; a brand top-up is not earnings) |

The days of the rollups and the bounds of the ledger query are cut in the
creator's zone with `events.day_bounds`, the same cut the rollup uses.
`rollup_day.earnings_cents` is not read: nothing fills it.

### Top posts

The ten posts with the most views in the range, then the most likes, replies
and reposts, then the newest. A post an admin hid is left out, and so is one
whose `moderation_status` is `hidden_pending` or `removed`, the posts the views
do not count either. Each item has `rank`, `post_id`, `body` (the text
`post_view` of `app/post_view.py` shows the creator), `timestamp`, `views` (a
figure compared with the views of the same post in the previous range), and
the `likes`, `replies`, `reposts`, `link_clicks` and `tips` of the range. Only
posts that had events in the range are listed.

### Best hour of the week

The hour of the week in which the audience is most active, from the events of
the last 90 days (the raw window; the best hour is not tied to the range and
has no previous). It is deterministic:

1. Take the creator's `post_view`, `like` and `link_click` events of the last
   90 days; each counts one.
2. Put each in a slot, a weekday (0 Monday to 6 Sunday) and an hour (0 to 23)
   on the clock of the creator's zone, with the offset of the day it
   happened on. The database counts per UTC hour; a UTC hour belongs to the
   local hour it starts in.
3. The best slot has the highest count. A tie goes to the earliest weekday,
   then the earliest hour.

`best_hour` is `{weekday, hour, events, timezone, days}`, or `null` when the
creator had no such event.

## Audience

`audience(creator)` splits the followers by the profile country of each
follower and by the follower's age on the platform (`user.created_at`): under
30 days, 30 to 89, 90 to 364, 1 to 2 years and over 2 years. A follower with
no country counts in a group called `unknown`.

A group of fewer than 10 people is never shown. The small groups are added up
as `other`; when `other` is under 10, the smallest remaining group (the lowest
key when they tie) is folded into it, which makes it 11 or more, so one person
is never singled out, not even by subtracting the shown groups from the total.
When every group is small, `other` is the whole audience. `other` comes last. Countries come largest first, ages
youngest first.

## API

`GET /api/analytics?range=28` (also `GET /api/me/analytics`) answers a creator,
by bearer token, with `{range, timezone, metrics, top_posts, best_hour,
audience}`; `range` is `{key, days, start, end, previous_start,
previous_end}` and `audience` is `{followers, countries, ages}`, each item
`{key, name, followers}`. A user who is not a creator gets 403.

`GET /api/admin/analytics?range=28` answers an admin with the totals of the
whole platform and nothing about a creator: `{range, timezone: "UTC",
creators, metrics}` with the same `metrics` added up over every creator. No
post, no creator and no audience. An admin cannot use `GET /api/analytics`
unless they are a creator themselves, and then it is their own dashboard.

The platform has no time zone of its own, so `range` is read as UTC dates, but
the days are not all UTC days. The earnings are the ledger rows written
between the UTC bounds of those dates. The other figures add up the
`rollup_day` rows whose `day` is in those dates, and a `rollup_day.day` is a
day of the creator's own zone: a creator whose zone is not UTC adds the days
of their own clock, which are not the same instants as the UTC days the
earnings are cut by. `timezone: "UTC"` names the dates and the ledger cut,
nothing more.

## The page

`/creator/analytics` is `creator_required`. It shows the range links, a form
for a custom range, the figures against the previous range, the top posts, the
best hour and the audience, each with an empty state. Each table has an
accessible name (`aria-label`) and a header row. Its test ids are keyed to the
record (`top-post-<post id>`, `audience-country-<code>`,
`audience-age-<key>`), and the figures to their name (`figure-views-value`,
`figure-engagement_rate-value`). The page includes two fragments with
`ignore missing`, so it works before they exist; their cards create them:

| Fragment | Card |
| --- | --- |
| `app/templates/creator_analytics/_insights.html` | the weekly insights |
| `app/templates/creator_analytics/_exports.html` | the exports |

Both see `data` (the dashboard dict above) and `audience`.
