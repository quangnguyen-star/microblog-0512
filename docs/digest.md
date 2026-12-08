# Weekly digest

The weekly AI digest email (M0N-105). The job is `digest` (`DIGEST_JOB_SECONDS`, 60), entry point `app.digest.jobs:digest_tick`; the services are in `app/digest/`.

## Who gets one

A user with `digest_enabled` who is not a bot (`is_bot`), from 09:00 on their chosen weekday (`digest_day`, 1 to 7) on their own clock (`User.timezone`, pytz; an unknown name counts as UTC). A chosen day that is a public holiday in `User.country` (`app.holidays.holiday_on`) moves the digest one day later, once; a lookup that fails counts as no holiday, so the digest goes out on time.

`due_users` reads only the users who can qualify: the time zones in use are read first, and only the users of the zones past 09:00 whose `digest_day` is today's weekday or yesterday's there are read after that. The claims of the last three weeks are then read for those users only, 500 of them to a query (`CLAIM_USERS_PER_QUERY`), not the digests of everybody.

## The claim

The unique key is (user, ISO week of the day the user chose). A Sunday digest moved to Monday keeps the week of that Sunday, so the next Sunday has a week of its own. A digest counts as claimed when a row exists for the week of either the sent-on day or the chosen day, so a holiday lookup that answers differently an hour later cannot make a second one.

A Sunday digest moved to Monday was sent in the week of that Monday, though its key is the week before. A user who changes `digest_day` to any other day during that week has had their digest of the week, and is not sent a second one on the new day (`has_digest` compares the local week the claim was made in with the sent-on week). If `digest_day` is still Sunday the next Sunday is the next digest, a week on, and is sent.

The `digest` row is inserted and committed before anything is built or sent, and is the checkpoint: a crash after it loses that user's email and never repeats one. The row ends `sent`, `failed` or `skipped` (nothing to put in it). A claim still `sending` after 10 minutes is marked `failed` with `error` `interrupted` by the next run.

What happens to the claim depends on where an error is:

- Before the email is handed to the mail server and the error is transient (`TRANSIENT_ERRORS`: sqlalchemy `OperationalError`, `InterfaceError` and `TimeoutError`, and the built-in `TimeoutError`): nothing was sent, so the links are deleted and the row goes to `retry`, which makes the user due again at the next tick. A digest gets `MAX_ATTEMPTS` (3) tries in its week; the tries so far are kept in the row's `error` as `attempt <n>: <exception class>`. The third transient failure ends the digest as `failed` with the exception class as `error`. Every try that gets as far as the summary reserves its own slot of the `digest_gemini` counter and makes its own Gemini call, so this limit is also the limit on that cost. A `retry` row whose user is no longer due (the digest was turned off, or the day is over) is marked `failed` 2 days after its last try (`RETRY_STALE_AFTER`) so that the week's figures add up.
- Before the email is handed over and the error is any other (a build or render bug, a programming error): it would fail again, so the row ends `failed` with the exception class as `error`, and the week is not repeated. One bad user cannot make the job retry, and call Gemini, every minute.
- In the send itself: the row is kept as `failed` and the week is not repeated.
- After the send, while marking the row `sent`: logged by exception class, the write is tried once more, and the digest still counts as `sent`. If both writes fail the row stays `sending` and the send is kept in memory (`UNRECORDED_SENDS`); the next run records it as `sent` with the time of the send, and never fails it as `interrupted`. A restart before the database is back forgets it, and the row then ends `failed` as `interrupted`.

The tick counts every one of these failures as `failed`; the `ADMINS` sender is read before the claim, so a configuration error is not recorded as a failed send.

What a retry can and cannot do:

- A database that stays down through `release_claim`, or through the `finish_digest('failed')` that ends a non-transient failure, leaves the row `sending`. `fail_interrupted` settles it as `failed` (`interrupted`) after 10 minutes (`STALE_AFTER`), so a retry only helps when the database recovers at once. Sending at most once is not affected: the row is never `retry`, so it is never claimed again.
- A retry that ends `skipped` (nothing to put in the digest any more) keeps the `summary_status` an earlier try stored, so the weekly `summaries_*` figures can still count a summary of a digest that was never sent.
- A `retry` row is counted in no figure of the week until it resolves: it is none of `sent`, `failed` or `skipped` (`week_metrics` counts those three), and has no opens or clicks, since `release_claim` deleted its links. Only a `summary_status` that a try stored before it gave the claim back already counts in `summaries_dropped` or `summaries_failed`.

## Pace

- At most 200 claims in any rolling 60 seconds (`RATE_LIMIT`, `RATE_WINDOW`); the rest of a run waits for the next tick.
- A run starts no new user after 300 seconds on a monotonic clock (`BUDGET_SECONDS`, the `budget` argument of `digest_tick`), well inside the 600 second job lease. The users left are counted as `deferred` and picked up by the next tick.

The counts `digest_tick` returns are `sent`, `failed`, `skipped`, `deferred` and `interrupted`.

## Content and summary

The digest holds the top 5 of the stored For you list that the reader may still be shown (hidden, muted and blocked posts and the companion post of an article that is not published are left out). The stored list is used only when `ForYouRun.computed_at` is within the last 7 days (`STORED_LIST_MAX_AGE`): the For you job rebuilds only the lists of users seen in the last week, so an older list is not what the reader missed this week. With no usable list, `ranking.rank_for_user` is asked, and what it returns is held to the same rules. A tick counts the week's likes once (`ranking.WeekLikes`) and passes the count as `week_likes` to every `rank_for_user` call, but only when the first user who needs a fresh ranking asks for it (`WeekLikesOnDemand`): a tick in which every due user has a stored list to use never counts the week. A count that fails is the failure of that user's digest only (a transient error gives the claim back for a retry, as any other error before the send does), and the next user asks again. No posts means no email.

The summary is one Gemini call returning `{summary, post_ids}`. `summary_status` is `ok`, `dropped` (a check refused it), `failed` (Gemini errored) or `unavailable` (no key, or the day's cap is spent). Without a summary the digest still goes out. A summary is kept only when:

- it is at most 300 characters and has no control character (tab and line breaks are fine), no `://` or `www.`, no email address, and no bare web address: a word with a dot in it whose last label is a top-level domain in common use or reserved for examples (`com`, `org`, `io`, `zip`, `click`, `work`, `example` and so on) or a two-letter country code, such as `spam.example/login` or `evil.de`. The codes that end source and text file names are not counted (`js`, `ts`, `py`, `md`, `rs`, `go`, `sh`, `rb`, `pl`, `kt` and `cs`), so `Node.js`, `README.md` and `main.py` are kept, and so are `i.e.`, `v1.2`, `U.S.`, `Ph.D.`, `a.m.` and `3.5mm`. An address after a stray dot (`visit..evil.com`) is caught. A word like `great.It` (a sentence with no space after its period) is still taken for an address, since `it` is the code of Italy; the digest then goes out without the summary. The checks read the summary without its format characters (Unicode category `Cf`: zero-width space and joiners, word joiner, soft hyphen, byte order mark, direction marks), which the reader does not see, so `evil<zero-width space>.com` is caught like `evil.com`, and so is a user name cut in two by one;
- `post_ids` is not empty and every id is one of the five posts;
- every `@handle` is the author of one of the five, and no word in it is the username of any other user.

Each call first reserves a slot of the global per-day counter `digest_gemini` (`SUMMARY_DAILY_CAP`, 2000) with `usage.reserve`, after checking that a key is set, so no slot is spent without one. After three Gemini errors in a row the rest of the run sends without summaries. Only `timeout`, `http_error` and `bad_body` count; a reply of the wrong shape (`bad_schema`) is an answer, and starts the count again like a good one.

Gemini can take a minute, and the session is committed around the call, so the digest takes plain values (post id, author, shown text, link) before it. A post hidden, deleted, muted or blocked while Gemini worked is left out of the email, and so is the summary, which may have drawn on it.

## Links and tracking

Links in the email go through `/d/<token>/<n>` (n from 1 to 5 for the posts, then one more for the For you page: `len(posts) + 1`, so 4 in a digest of 3 posts and 6 in one of 5); the pixel is `/d/<token>/open.gif` and unsubscribing `/d/<token>/unsubscribe`. Tokens come from `secrets.token_urlsafe`, absolute links from `PUBLIC_BASE_URL`. The first open is recorded once, every click is recorded and counts for the figures only in the first 30 days, an expired link still redirects and unsubscribing always works. An unknown token or link is a 404. The services are `record_open`, `record_click` and `unsubscribe` in `app/digest/tracking.py`, and `week_metrics` in `app/digest/metrics.py`.

## Pages and API (T17)

The routes are in `app/main/digest_routes.py` and `app/api/digest.py`; the settings they save and the figures they show come from `app/digest/preferences.py` and `app/digest/report.py`.

| Page | Who | What |
| --- | --- | --- |
| `GET /d/<token>/<n>` | anyone with the token | Counts a click on link `n` (1 to 6, see `tracking.record_click`) and redirects to its URL, also after the 30 days that count. An unknown token or `n` is 404, and so is a stored URL that `werkzeug.urls.iri_to_uri` cannot convert (it would fail when the response is sent): nothing is recorded for it. The click is recorded after the response is built. A HEAD, or a GET with `Purpose` or `Sec-Purpose` naming a prefetch, does the same lookup and answers the same status and headers, and writes nothing: mail security scanners send HEADs, and a probe must not count as the reader. |
| `GET /d/<token>/open.gif` | anyone with the token | A 1x1 GIF, `Cache-Control: no-store`; the first fetch is the open. An unknown token is 404. A HEAD or a prefetch gets the same answer and does not use up the open. |
| `GET /d/<token>/unsubscribe` | anyone with the token | A page that asks, with an Unsubscribe button. It changes nothing, because mail scanners and link previews prefetch every GET link of a message and a GET that unsubscribed would unsubscribe readers who never clicked. When the reader's digest is already off it says so instead. |
| `POST /d/<token>/unsubscribe` | anyone with the token | The unsubscribe: the button of the page above sends it. It works whatever the age of the digest, and says so. It needs no sign-in, since the token in the address is the credential, but it is checked like every POST: the page's form carries the CSRF token of the session the GET started, so a POST without it (a request from another site, or a client that keeps no cookies) is a 400 that says the form has expired. |
| `POST /settings/digest` | signed in | Saves the form of the settings section (below). |
| `GET /admin/digest?week=2026-W49` | admin (403 for anyone else) | The figures of the week; this week when `week` is left out. A week that is not one is a 400 with this week's figures under the message. |

A token that `secrets.token_urlsafe` could not have made (other characters, more than 64) is a 404 without a query. The unsubscribe page answers with `Referrer-Policy: same-origin` (the address holds the token, so it never leaves the site, but the button's POST still sends the page as its referrer, which the CSRF check reads over HTTPS) and `Cache-Control: no-store`.

Unsubscribing is therefore a confirmation page: the reader opens the link and presses the button, which is a POST. `send_email` has no `headers` parameter, so the mail carries no `List-Unsubscribe` or `List-Unsubscribe-Post` headers and a mail client shows no unsubscribe button of its own (see Known limits). A one-click request carries neither a cookie nor a CSRF token, so `POST /d/<token>/unsubscribe` does not answer it: a follow-up that adds the parameter needs a route of its own for it.

### Settings

`/settings` has a Weekly digest section: a box to turn the digest on, the day of the week (1 Monday to 7 Sunday, ISO) and the time zone, a list of the names pytz calls common and the user's own when it is outside them. A user whose stored time zone is empty or not a name pytz knows sees UTC preselected, the clock the digest job reads it as, so saving only the day does not replace it with the first name of the list. Saving checks all three before it changes any: the day is a whole number from 1 to 7, the time zone a name in `pytz.all_timezones_set` spelled exactly, and nothing is saved when one is wrong. The API takes the same values:

| Request | Answer |
| --- | --- |
| `GET /api/me/digest` | `{enabled, day, timezone}`. |
| `PUT /api/me/digest` | The same object after the change. The body is a JSON object with any of `enabled` (true or false), `day` (an integer 1 to 7) and `timezone`; a key left out stays as it is. A value of another type, or a bad one, is a 400 `{"error": message}` and nothing is saved. A key that is not one of the three is a 400 that names it (a misspelt `timezoen` is not dropped without a word), and so is a body with no key at all. |
| `GET /api/admin/digest?week=2026-W49` | Admins only (403): the figures below. A malformed week is a 400; a blank one (`week=` or spaces) is this week, as on the page. |

### The admin figures

`week_report(week_key)` is `week_metrics` plus `click_through`, the percentage of sent digests with a counted click, and `positions`: for each post link position 1 to 5, `clicked` (digests with a counted click on it), `clicks` (those clicks) and `click_through` (`clicked` as a percentage of the digests sent, one decimal; null when none were sent), in the order the email listed the posts; and `for_you`, the same three figures for the link to the For you page. That link is found by having no post (`DigestLink.post_id` is NULL) and being the last of its digest, not by its number, which is `len(posts) + 1` and so differs from digest to digest. A post link whose post was deleted also has a NULL `post_id`, and is told apart by not being last. Everything is read from the stored rows: `sent`, `failed` and `skipped` by how each digest ended, `opened` and `clicked` once per digest, `unsubscribes` the digests the reader unsubscribed from, and the `summaries_` figures from `summary_status`.

## Known limits

- Unsubscribing takes two steps. The link in the mail opens a page and the reader presses a button (a POST): a GET never changes anything, because mail scanners and link previews prefetch GET links. A reader who only clicks the link, and does not press the button, stays subscribed.
- The mail has no `List-Unsubscribe` or `List-Unsubscribe-Post` header, because `send_email` has no `headers` parameter, so a mail client offers no unsubscribe button of its own. Adding the parameter and the headers, pointed at a route that takes a request without a CSRF token, is a follow-up.
