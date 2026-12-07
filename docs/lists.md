# Lists of accounts

A user curates lists of accounts, with a timeline of what those accounts post, shares them and follows other people's. The services are in `app/lists/` and raise `ListError` (a `RetryableError`, so the API answers `{"error": ..., "message": ...}` with its status). Every function that writes commits once. Nothing in the services uses `request`, `current_user` or `url_for`, and their messages are lazy, so str() one only inside a request. The REST API is in `app/api/lists.py` and takes a bearer token. The pages of `/lists` and `/l/<slug>` and the collections are other cards.

## Lists

`app/lists/lists.py`. A user has at most 20 lists (a removed list does not count). The name is 1 to 40 characters, the description at most 200 and optional, and a list is private unless it is made public. The slug is the name's words and 8 random hex characters, set when the list is created and never changed by a rename. `/l/<slug>` is served from it, and a slug that could not have been made (anything but lowercase letters, digits and hyphens, up to 64) is a 404 without a query.

A list is shown to its owner, and to everyone else only while it is public and they are not in a block with the owner, whoever made the block. Anything else is a 404, whatever the reason (private, removed by a moderator, blocked, unknown, an id beyond the database range), so the answer never says that the list exists. The same 404 answers every change (rename, delete, add or remove a member, import, export) that somebody other than the owner tries on a list, public or not: `get_owned_list` and the services behind it never answer 403, so trying to change a list says no more than looking at it does.

Making a list private hides it from its followers at once and keeps their follows, so it comes back to them when it is public again. A block between a follower and the owner does the same: the list leaves their followed lists and their Lists tab, and comes back when the block ends. A follower can still drop the follow while the list is hidden from them (private, removed, or in a block with the owner), and a member can still leave: see Sharing and Members.

### Text

`app/lists/text.py` is the one text check. A name, a description, the username of an account to add and every handle of a CSV are refused with a 400 when they hold a NUL or any other control character (Unicode category Cc), or a surrogate (Cs, always a lone one in a Python string). Without it PostgreSQL answers a NUL with a ValueError and a surrogate cannot be encoded, both a 500. The check runs on the raw value, before it is stripped, since stripping removes some control characters. The length is checked first, on the raw value: a name over 400 characters, a description over 2,000 or a username over 640 (ten times each field's limit, which leaves room for the blanks that stripping removes) is a 400 before `is_plain` walks it, so a multi-megabyte value costs no more than a short one. The stripped value is then held to the field's own limit. A name also refuses the bidirectional embeddings, overrides and isolates (U+202A to U+202E, U+2066 to U+2069); a description allows a line feed and a tab; a carriage return is refused in both.

## Members

`app/lists/members.py`. A list holds at most 500 accounts. Adding an account that is on the list already changes nothing. `list_member` keeps a row after the account is removed, as a tombstone:

- `removed_at` says the account is off the list now. The owner can add it again.
- `left_by_self_at` says the account took itself off. It cannot be added again (409). The owner leaving their own list is a plain removal.
- `notified_at` says the account was told about the list. A public list tells an added account once, with a `list_added` notice that links to `/l/<slug>`, and being removed and added again does not tell it again. A private list tells nobody, and the owner is not told about their own list.

An account in a block with the owner cannot be added (409), whether the account blocked the owner or the owner blocked the account, and nobody is told. The message does not say why, so the owner cannot tell which of the two made the block.

An account that is on a list can leave it through `DELETE /api/lists/<id>/members/<its own id>` even when the list is hidden from it (private, removed, or in a block with the owner): `get_list_to_leave` skips the visibility check for an account that has a place on the list, and for no other account. Leaving a list that is hidden changes nothing else about it, and the answer is the same 204 as for any other leave.

A block made after an account was added leaves its `list_member` row alone. The strict timeline filter already hides the posts of an account that is in a block with the viewer, in both directions, so the owner no longer sees that member's posts in the list's timeline when either of them blocked the other, and neither does any other viewer who is in a block with the member. Everyone else still sees them. The owner removes the member to take them off.

Known limit, for the product owner: a public list tells the account it adds once, with a notice that carries the owner's name and the list's name, and an owner can notify any account by adding it, up to 500 per list and 20 lists. What stops it: a block with the owner makes the add a 409, and an account that leaves the list cannot be added again, but only after the first notice. The notice is not rate limited and an account cannot opt out of it.

## Timeline

`app/lists/timeline.py`. `list_posts_query(list, viewer)` is the posts of the accounts on the list, newest first. A hidden post is left out for everyone, an admin included, and so is a post by an account that blocked the viewer or that the viewer blocked, and the companion post of an article that is not published. The viewer's mutes do not apply: a list is what its owner chose to read. The API pages it with `post_page`, so the text and GIF of each post come from `post_view` and a subscriber-only post is locked as everywhere else. `followed_posts_query(viewer)` is the same for every public list the viewer follows, for the Lists tab, leaving out the lists of an owner who is in a block with the viewer. A page of a timeline is at most 100 posts whatever `per_page` asks for, and posts with the same timestamp come in a fixed order (newest id first), so paging through never repeats or skips one.

## Sharing

`app/lists/share.py`. `follow_list` takes a list the user can see; following your own list is a 400, and a viewer who is in a block with the owner, or for whom the list is private, gets the 404 and no follow. `unfollow_list` takes the list that `get_list_to_unfollow` finds: the one the user can see, or one they follow however it is shown (private now, removed, or in a block with its owner), so a follow never gets stuck and stops counting in `follower_count` the moment it is dropped. A viewer with no follow on a list they cannot see gets the same 404 as for any list. The answer for a list the viewer cannot see is `{following: false}` without `follower_count`, so it says nothing about the list that the viewer did not already know. `copy_list` makes a new private list of the copier's with the name, description and accounts of a list they can see, leaving out the accounts that are in a block with the copier, whoever made it, as they could not be added. It counts toward the 20 lists. `list_page(slug, viewer)` is the data of `/l/<slug>`: the list, its owner, whether the viewer owns and follows it, and the member and follower counts. The members and the timeline are paged with `members_query` and `list_posts_query`.

## CSV

`app/lists/csvio.py`. A list's CSV is one handle (username) per line. The export lists the handles in the order they were added, and leaves out an account whose username holds a control character or a surrogate, since the import refuses such a handle and the list's own export could never be imported again. Such an account can be added by id, and stays on the list; the file just does not name it. The import reads the first column of each record, drops a leading `@` and skips blank lines, which still count toward the line numbers. The file is read as CSV with its own line breaks (`\r\n`, `\r` or `\n` and nothing else), so a line number is the line of the file; a record that a quoted field spreads over several lines is reported at the line where it starts. It adds the valid handles in one commit and lists every other one as `{line, handle, reason}`, where the reason is `unknown`, `blocked` (the account and the owner are in a block, whoever made it), `left` or `full` (the list is at 500). A line that names an account that is on the list already, or that an earlier line added, counts as `already_members`; a handle that is refused is listed again each time it is named. More than 500 handles, a file over 100,000 characters, one that is not UTF-8 text, one with a control character or surrogate in it (a line break aside) or a handle with a line break in it (a quoted first cell that spans lines, answered with `A handle cannot contain a line break.`) is a 400 and adds nothing.

Usernames are not restricted, so the export protects them. A username that starts with `=`, `+`, `-`, `@`, a tab or a carriage return would be run as a formula by a spreadsheet, and the import drops a leading `@`, so the export writes a `'` in front of it (`@bob` is written `'@bob`). The import takes one `'` off a cell when the rest starts with one of those characters, after any further `'`, and then uses the cell as the username as it is, without dropping an `@`. A name that already starts with `'` and then one of them gets one more, so the export of any username imports as the same account. Limits of the round trip: a username with a control character is not exported at all (see above), and one with a space at either end is read without it.

## API

| Route | Does |
| --- | --- |
| `GET /api/lists` | the caller's lists, newest first, paged |
| `POST /api/lists` | make a list from `{name, description?, is_public?}` (201) |
| `GET /api/lists/following` | the public lists the caller follows |
| `GET`, `PUT`, `PATCH`, `DELETE /api/lists/<id>` | read, change (only the fields sent) and delete a list |
| `GET /api/lists/<id>/members` | the accounts on a list, `{id, username}` each |
| `POST /api/lists/<id>/members` | add `{username}` or `{user_id}` (201, or 200 when already on the list) |
| `DELETE /api/lists/<id>/members/<user_id>` | the owner removes an account, or an account removes itself (also when the list is hidden from it) |
| `GET /api/lists/<id>/timeline` | the timeline, in the shape of every post listing |
| `POST`, `DELETE /api/lists/<id>/follow` | follow and unfollow, answering `{following, follower_count}`; unfollowing works while the list is hidden from the caller too, answering `{following: false}` alone |
| `POST /api/lists/<id>/copy` | copy the list into a private list of the caller's (201) |
| `GET /api/lists/<id>/export` | the CSV, as an attachment (owner only) |
| `POST /api/lists/<id>/import` | `{csv}` as JSON or a `text/csv` body, answering `{added, already_members, rejected}` (owner only) |

A request body over `MAX_CONTENT_LENGTH` (6 MB) is a 413 before any list code runs, for a JSON body and a `text/csv` one alike; a CSV over 100,000 characters but under that limit is the 400 above. Every route answers 404 for a list id that is not one, is not visible to the caller or, for a change, is not the caller's; the two exceptions are the caller dropping a follow or leaving a list they have a place on.

`/api/lists/<id>/report` and `/api/lists/<id>/suggestions` belong to the reports and suggestions card.
