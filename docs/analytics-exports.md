# Analytics exports

A creator can ask for a file of their daily rollups or of the stats of each of
their posts, in CSV or JSON, over a range of days. A job builds the file into
storage, the creator is told and emailed once when it is ready, and a link
signed for 24 hours lets that creator, and nobody else, download it.

| Piece | File |
| --- | --- |
| The service and the `analytics_exports` job (`exports_job`) | `app/analytics/exports.py` |
| `POST` and `GET /api/me/exports`, `GET /api/me/exports/<id>/download` | `app/api/analytics_exports.py` |
| The dashboard form, the download page and the `analytics_exports()` template helper | `app/main/analytics_export_routes.py` |
| The dashboard fragment (a guarded include for the dashboard card) | `app/templates/creator_analytics/_exports.html` |
| The email | `app/templates/email/export_ready.txt` and `.html` |

## Asking for an export

`POST /api/me/exports` with `{kind, format, from, to}`, as a creator:

| Field | Value |
| --- | --- |
| `kind` | `daily` (one row for each day) or `posts` (one row for each post with activity) |
| `format` | `csv` or `json` |
| `from`, `to` | `YYYY-MM-DD`, both included, `to` not before `from`, at most 365 days from the first to the last, `from` not before 2000-01-01, `to` not after today in the creator's time zone |

The answer is `201` with the queued export. A bad field is a `400`, a day
in the future or before 2000 included (the checks are those of the
dashboard's custom range, `ranges.custom_range`). A
creator may ask for 3 exports in a UTC day (the `analytics_export` usage
counter, taken only for a request whose fields are valid): a request that is
refused with a `400` does not use a slot, but one that is accepted does, and
keeps it if its build fails later, so a failed build counts as one of the 3.
The 4th is a `429` with a
`Retry-After` of the seconds left in the UTC day. The request is written to the
audit log as `export_requested`.

`GET /api/me/exports` lists the creator's latest 50, newest first, each with
`id`, `kind`, `format`, `from`, `to`, `status`, `created_at`, `ready_at`,
`expires_at` and `download_url`. A ready export carries a `download_url` with a
fresh link every time the list is read; any other export has `null`.

## The file

The daily file has the columns `day`, `followers_gained`, `followers_lost`,
`post_views`, `profile_visits`, `likes`, `replies`, `reposts`, `link_clicks`,
`tips`, `new_subscribers` and `earnings_cents`, and a row for every day of the
range, a day with no activity as zeros. The days are the creator's days as the
rollups cut them. `earnings_cents` is not the rollup's column (nothing fills
it): it is the sum of the creator's `earning` and `fee` ledger rows over the
creator's own day, net of the platform fee: the figure the dashboard shows for
that day, from the same function (`dashboard.earned_between`).

The posts file has `post_id`, `posted_at` (UTC, ending in `Z`), `views`,
`likes`, `replies`, `reposts`, `link_clicks` and `tips`: each post's totals over
the range, for the posts that had activity in it, the oldest post first. A post an
admin hid, or that moderation hid or removed, is not listed, as the dashboard
does not show it. It holds no post text, so no cell can be read as a spreadsheet formula.

JSON is `{"kind", "from", "to", "rows": [...]}` with the same rows.

## States

`queued` -> `running` -> `ready`, or `failed`; a ready export becomes `expired`
7 days after it was built, and its file is deleted. Every move is a conditional
`UPDATE`, so a job that runs again or two runners at once do each step once.

`exports_job(now=None)` returns `{built, failed, skipped, expired, requeued,
emailed, email_failed}`. A run:

1. expires the ready exports that are 7 days old (at most 200);
2. queues again a `running` export whose run started more than 15 minutes ago
   and never finished;
3. builds the oldest queued exports (at most 20);
4. emails each creator whose export is ready, not yet emailed and became
   ready within the last hour.

A build that raises marks the export `failed` with the exception class name as
its `error` (never the message), sends an `export_failed` notice and writes an
`export_failed` audit entry. A build that works sends an `export_ready` notice
(`{text, url}`, which the inbox shows) and writes an `export_ready` audit entry.

The email (template `export_ready`) is sent once: the `UPDATE` that stamps
`emailed_at` is the claim and is made before the send, so a rerun finds the
stamp. A send that fails is logged by its class name and its claim is given
back (`emailed_at` is set to null again, only if it still holds that run's
stamp), so the next run tries again. The tries stop 1 hour after `ready_at`
(`EMAIL_WINDOW`; the one that falls exactly at the hour is still made): an
address that keeps failing is left alone after that, and an export that was
ready more than an hour before any run could send is not emailed at all. No
column was added for this. The export and the inbox notice say it is ready
whether or not the email goes. The email carries a link to
the download page signed for 24 hours, based on `PUBLIC_BASE_URL`.

## Downloading

`GET /api/me/exports/<id>/download?token=` (bearer token) and
`GET /creator/analytics/exports/<id>/download?token=` (signed-in session, the
page the email links to) give the file as an attachment, with
`Cache-Control: private, no-store`.

Everything else is a plain `404`: no token, a bad signature, a link older than
24 hours, a token made for another user (an admin included: the token names the
creator), an export of someone else, an export that is not `ready` or has
expired, a token that names another file than the export's, and an id that no
row can have. An admin has no way to open a creator's export.

## The dashboard fragment

`creator_analytics/_exports.html` is for the dashboard page to include behind a
guard (`{% include 'creator_analytics/_exports.html' ignore missing %}`). It takes nothing
from the page: it calls the `analytics_exports()` helper for the signed-in
user, shows the form (`POST /creator/analytics/exports`, with the CSRF token of
`bookmark_form`), how many requests are left today, a list of the exports with
a Download link for each ready one, and an empty state when there are none.
