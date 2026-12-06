# Weekly digest

The weekly AI digest email (M0N-105). The job is `digest` (`DIGEST_JOB_SECONDS`, 60), entry point `app.digest.jobs:digest_tick`; the services are in `app/digest/`.

## Who gets one

A user with `digest_enabled` who is not a bot (`is_bot`), from 09:00 on their chosen weekday (`digest_day`, 1 to 7) on their own clock (`User.timezone`, pytz; an unknown name counts as UTC). A chosen day that is a public holiday in `User.country` (`app.holidays.holiday_on`) moves the digest one day later, once; a lookup that fails counts as no holiday, so the digest goes out on time.

`due_users` reads only the users who can qualify: the time zones in use are read first, and only the users of the zones past 09:00 whose `digest_day` is today's weekday or yesterday's there are read after that.

## The claim

The unique key is (user, ISO week of the day the user chose). A Sunday digest moved to Monday keeps the week of that Sunday, so the next Sunday has a week of its own. A digest counts as claimed when a row exists for the week of either the sent-on day or the chosen day, so a holiday lookup that answers differently an hour later cannot make a second one.

The `digest` row is inserted and committed before anything is built or sent, and is the checkpoint: a crash after it loses that user's email and never repeats one. The row ends `sent`, `failed` or `skipped` (nothing to put in it). A claim still `sending` after 10 minutes is marked `failed` with `error` `interrupted` by the next run.

What happens to the claim depends on where an error is:

- Before the email is handed to the mail server (a build error, a database error, a template error): nothing was sent, so the claim row and its links are deleted and the next tick tries the week again. The tick counts it as `failed`.
- In the send itself: the row is kept as `failed` and the week is not repeated.
- After the send, while marking the row `sent`: logged by exception class, the write is tried once more, and the digest still counts as `sent`.

## Pace

- At most 200 claims in any rolling 60 seconds (`RATE_LIMIT`, `RATE_WINDOW`); the rest of a run waits for the next tick.
- A run starts no new user after 300 seconds on a monotonic clock (`BUDGET_SECONDS`, the `budget` argument of `digest_tick`), well inside the 600 second job lease. The users left are counted as `deferred` and picked up by the next tick.

The counts `digest_tick` returns are `sent`, `failed`, `skipped`, `deferred` and `interrupted`.

## Content and summary

The digest holds the top 5 of the stored For you list that the reader may still be shown (hidden, muted and blocked posts and the companion post of an article that is not published are left out); with none, `ranking.rank_for_user` is asked, and what it returns is held to the same rules. No posts means no email.

The summary is one Gemini call returning `{summary, post_ids}`. `summary_status` is `ok`, `dropped` (a check refused it), `failed` (Gemini errored) or `unavailable` (no key, or the day's cap is spent). Without a summary the digest still goes out. A summary is kept only when:

- it is at most 300 characters and has no control character (tab and line breaks are fine), no `://` or `www.`, and no email address;
- `post_ids` is not empty and every id is one of the five posts;
- every `@handle` is the author of one of the five, and no word in it is the username of any other user.

Each call first reserves a slot of the global per-day counter `digest_gemini` (`SUMMARY_DAILY_CAP`, 2000) with `usage.reserve`, after checking that a key is set, so no slot is spent without one. After three Gemini errors in a row the rest of the run sends without summaries.

Gemini can take a minute, and the session is committed around the call, so the digest takes plain values (post id, author, shown text, link) before it. A post hidden, deleted, muted or blocked while Gemini worked is left out of the email, and so is the summary, which may have drawn on it.

## Links and tracking

Links in the email go through `/d/<token>/<n>` (n from 1 to 5 for the posts, 6 for the For you page); the pixel is `/d/<token>/open.gif` and unsubscribing `/d/<token>/unsubscribe`. Tokens come from `secrets.token_urlsafe`, absolute links from `PUBLIC_BASE_URL`. The first open is recorded once, every click is recorded and counts for the figures only in the first 30 days, an expired link still redirects and unsubscribing always works. An unknown token or link is a 404. The services are `record_open`, `record_click` and `unsubscribe` in `app/digest/tracking.py`, and `week_metrics` in `app/digest/metrics.py`.

## For the web routes (T17)

Mail scanners and link previews fetch every link of a message with a GET, so a GET `/d/<token>/unsubscribe` that unsubscribes would unsubscribe readers who never clicked it. The route must either:

- show a page that confirms by `POST` and call `unsubscribe(token)` only on the POST, or
- if it keeps a one-click GET, have the mail carry `List-Unsubscribe` (and `List-Unsubscribe-Post: List-Unsubscribe=One-Click`) headers that point at a POST endpoint, and still not unsubscribe on a prefetch.

The click and open routes are safe to prefetch: an extra click or an open is only a count.
