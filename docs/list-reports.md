# List account suggestions and reports of lists and collections

Two parts of the lists epic (M0N-141) that sit on top of `docs/lists.md` and `docs/collections.md`: "Suggest accounts" on a list, and reports of lists and collections with the moderator pages that decide them. The services are `app/lists/suggest.py` and `app/lists/reports.py` and raise `ListError` (a `RetryableError`: the API answers `{"error": ..., "message": ...}` with its status and, for a 429, a `Retry-After` header). Messages are lazy, so str() one only inside a request. The REST routes are `app/api/list_suggest.py` and `app/api/list_reports.py` and take a bearer token; the web pages are `app/main/list_report_routes.py` with `app/templates/list_moderation/`.

## Suggesting accounts

`POST /api/lists/<id>/suggestions` (also `POST /api/lists/<id>/suggest`) asks for up to 10 accounts to add. Only the owner may ask: anybody else, a list they cannot see and an id beyond the database range are a 404. A body is optional, but one that is sent must be a JSON object (400).

The prompt (feature `list_suggest`, prompt version `p1`) carries the list's name, its description and at most 50 bios (`about_me`) of the accounts on it, the one added last first. The bios are public data: a member who is in a block with the owner, whoever made it, is left out, and so is a bio with nothing left once links, email addresses and @handles are taken out. Nothing else goes in: no username, no other list of the owner's, no data of a blocked account. This app has no private accounts, so every account that exists is public.

The model answers `{"usernames": [...]}`. The names are checked by `validate` (a wrong shape is a `ValueError`, so `gemini.generate_json` makes its one repair call and then gives up) and then looked up in the user table. The response holds only rows of that table, never what the model wrote. A name is kept only when it is an account, is not the owner, is not on the list, did not leave the list by itself, and is not in a block with the owner (either way). A name with a link, an email address, a control character or a lone surrogate is dropped, NUL is stripped first, a leading `@` is ignored, and a name longer than a username is dropped. At most 10 are kept, in the order of the answer. The call is made with no transaction open: the values the prompt needs are read as plain values and the session is rolled back before Gemini answers. Nobody is ever added to the list by this route; the owner adds an account by hand.

An owner may ask 10 times a day (UTC), counted by `usage.reserve` under the scope `list_suggest`. The 11th is a 429 with `Retry-After` set to the seconds until the day rolls over. The key is looked for first, so a request without a key costs no quota. A call that fails still counts, because it was made.

The answer is `{items: [{id, username}], source, label, unavailable, message, requests_left}`. `source` is `ai` or `popular`. `popular` is the fallback, labelled "Popular with members": the 10 most-followed accounts that members of the list follow, under the same filters as above, most followers first. It is the answer when there is no key (`unavailable` true, with a message, and no quota used), when the call fails or the answer cannot be used even after the repair call (`unavailable` true), and when none of the names in a good answer survives the filters (`unavailable` false). Manual adding works the same whatever the answer.

`GET /api/lists/<id>/suggestions` is the same fallback with no call and no quota, so a page can show it at once and say how many requests are left (`requests_left`; `unavailable` is true when there is no key).

## Reporting

`POST /api/lists/<id>/report` and `POST /api/collections/<id>/report` take `{reason, note?}`; the web pages are `GET`/`POST /lists/<id>/report` and `/collections/<id>/report`. The checks come in the order of post reports: a list or collection the reporter may not see (private, removed, in a block with its owner, unknown, an id beyond the database range) is a 404, their own is a 403, a `reason` outside `spam`, `harassment`, `false_information`, `other` is a 400, and so is a note that is not text, is over 300 characters, or holds a control character other than a line feed or tab, a lone surrogate or a text direction override. Then the report is stored in `content_report` (`target_type` `list` or `collection`) and the answer is 201 with `{id, target_type, target_id, reason, note, status, created_at}`.

The table has one row per reporter and target for good (a UNIQUE constraint), so:

- a second request while the report is open is idempotent: it answers 200 with the open report, files nothing and costs no quota, also when two requests race (the loser of the constraint reads the winner's row);
- once a moderator has decided the report, the same reporter gets a 409 and cannot report that list or collection again.

A user may file 20 reports a day (UTC), counted under the scope `list_report`; the 21st is a 429 with `Retry-After`. Only a report that gets as far as the insert counts. A report notifies nobody: not the owner, the members or the followers. It writes one `list_report_filed` audit row.

## Moderator pages

`GET /moderation/lists` (link `nav-list-reports` for every moderator and admin) is the queue: one row for each list or collection with open reports, with its owner, the reasons with their counts, the number of open reports and the age of the oldest, oldest first, `POSTS_PER_PAGE` to a page. A page number is clamped and a page past the end redirects to the last one. The queue runs a fixed number of queries whatever the page holds. A moderator's own lists are left out. Everybody else gets a 403, a signed-out visitor the login page.

`GET`/`POST /moderation/lists/<kind>/<id>` (`kind` is `list` or `collection`) shows the target (name, description, owner, public or private, and up to 20 of its accounts or posts, a post the moderator cannot read as a placeholder), the open reports (reason and note, never who reported) and the form to decide. A moderator reads a target only while it has an open report: otherwise, for an unknown kind, a missing or removed target and an id beyond the range, it is a 404. A moderator's own is a 403.

A decision is `dismiss` or `remove`. A removal needs a reason from the list above and may carry a note for the owner. Every open report of the target is closed in one conditional UPDATE (`actioned` for a removal, `dismissed` for a dismissal, `decided_by_id` the moderator), so of two moderators deciding at once one gets a 409 and changes nothing. A removal sets `moderation_status` to `removed`: the list or collection is a 404 for everybody, its owner included, no longer counts toward the owner's limit, and the owner gets a `list_removed` (list) or `list_collection_removed` (collection) notice whose text is `Your list "<name>" was removed by a moderator. Reason: <reason>.` with the note after it, at most 200 characters. The reporters are not told. The audit log gets `list_decision_remove` or `list_decision_dismiss`.

## A report of a deleted list or collection

The owner can delete a list or collection that has open reports: `delete_list` and `delete_collection` do not touch `content_report`, which has no foreign key to its target. Such a report is moot, so it is **closed as `dismissed`, with no `decided_by_id`**: `close_orphans` runs one UPDATE for each target type that closes every open report whose target is gone or already removed, and writes one `list_decision_dismiss` audit row with the number it closed and `cause: target_gone`. It runs whenever a moderator opens the queue, opens a target or decides, so no report of a gone target stays open for long, and the queue never lists one in any case. The same sweep covers a report filed at the moment a moderator removes the target. A deleted target is a 404 on its review page and for a decision.
