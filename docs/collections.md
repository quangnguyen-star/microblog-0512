# Collections of saved posts

A user keeps posts in collections: a name, a description, a cover GIF, public or private, and the posts in an order the owner chooses. Other people follow public collections. The service is in `app/lists/collections.py` and `app/lists/order.py` and raises `ListError` (a `RetryableError`, so the API answers `{"error": ..., "message": ...}` with its status). Every function that writes commits once. Nothing in the services uses `request`, `current_user` or `url_for`, and their messages are lazy, so str() one only inside a request. The REST API is in `app/api/collections.py` and takes a bearer token. The pages of `/c/<slug>` and the report route are other cards.

## Collections

A user has at most 50 collections (a removed one does not count); the 51st is a 409. The name is 1 to 60 characters, the description at most 200 and optional, and the cover is optional and must pass `gifs.is_giphy_url` (a GIF from our picker), else 400. A collection is private unless it is made public. The slug is the name's words and 8 random hex characters (`make_slug` of the lists card, in `app/lists/lists.py`, which falls back to `list` for a name with no ASCII words), set when the collection is created and never changed by a rename. `/c/<slug>` is served from it, and `get_collection_by_slug` is the lookup; a slug that is not 1 to 64 lowercase letters, digits and hyphens could not have been made, so it is a 404 without a query.

A collection is shown to its owner, and to everyone else only while it is public and they are not in a block with the owner, whoever made the block. Anything else is a 404, whatever the reason (private, removed by a moderator, blocked, unknown, an id beyond the database range), so the answer never says that the collection exists. The same 404 answers every change (rename, delete, add or remove a post, order, export) that somebody other than the owner tries on a collection, public or not: `get_owned_collection` and the services behind it (`require_owner`) never answer 403, so trying to change a collection says no more than looking at it does.

A change checks every field before it assigns any, so a refused change leaves the collection as it was. `update_collection` refuses a field it does not know, or no field at all, with a 400 that names the unknown ones; an empty `PUT` or `PATCH` does not touch `updated_at`.

### Text

The name and the description are refused with a 400 when they hold a NUL or any other control character (Unicode category Cc), a lone surrogate (anything that does not encode to UTF-8) or a bidirectional embedding, override or isolate (U+202A to U+202E, U+2066 to U+2069). The description allows a line feed and a tab; a carriage return is refused in both. The check runs on the raw value, before it is stripped, since stripping removes some control characters. Without it PostgreSQL answers a NUL with a ValueError and a surrogate cannot be encoded, both a 500 that leaves the row lock held. The check is `is_plain` and `has_override` of `app/lists/text.py`, the lists card's one text check, which collections import instead of copying; the slug pattern, `make_slug`, `is_id` and the block check come from `app/lists/lists.py` the same way.

## Posts

A collection holds at most 1,000 posts; the 1,001st is a 409. A collection holds saved posts: a user adds a post they can read and have bookmarked. A post that is hidden or removed (an admin's view included), by someone who blocked them or whom they blocked, or locked to them, is a 404, saved or not; a readable post that is not among the user's bookmarks is a 409 "Save the post first.". Taking a post out of the bookmarks later does **not** take it out of the collections: the item stays, and it is only adding the post again that needs the bookmark. Adding a post that is in the collection already changes nothing (200, not 201). A new post goes to the end. If the post or the collection is deleted while the post is being added, the insert fails on a foreign key and the answer is a 404 "This post does not exist.", never a 500.

Removing a post is allowed whether or not it can still be read. It takes the same collection row lock as the order and renumbers the posts 0 to n-1, so the order has no gap and cannot be changed by the two at once. The row locks (the owner's and the collection's) are `FOR NO KEY UPDATE`, so they do not block the foreign key checks of other inserts.

`PUT /api/collections/<id>/order` takes `{"post_ids": [...]}`, which must name every post of the collection exactly once, and stores the order in `collection_item.position` (0, 1, 2, ...). A list that misses a post, adds one that is not in the collection, repeats one, holds an id that is not a whole number in the database range (a boolean, a float, a string, an id above 2^63-1) or is longer than 1,000 is a 400 and changes nothing, so a post added in the meantime is not silently lost.

## Reading

A collection is read through `feed_filter(viewer, strict=True, mutes=False, blocks=True)` and `post_view`. For each row, `item_dicts` gives:

- a post the viewer may read: `available` true, `post` in the shape of every post listing (so a subscriber-only post shows the locked text and no GIF), and `url` as `/post/<id>`;
- any other post (hidden, removed, by a blocked author or of an author who blocked the viewer): the row stays in its place, whoever the viewer is, with `available` false, `message` "Post unavailable" and no `post`, text, GIF, author or `url`. `post_id` is the real id for the **owner** of the collection, who needs it to take the post out, and null for **anyone else**.

`items_query(collection)` selects every row in the manual order, so a page and its `total_items` count the unavailable rows too; `item_dicts` decides per viewer what a row shows, and it checks readability when it builds the answer, so a post that became unavailable between the query and the answer is a placeholder and never its text. `post_count` of a collection is every row, unavailable ones included, for every viewer. The viewer's mutes do not apply: a collection is what its owner chose to keep. `message` is the lazy `UNAVAILABLE`; the API makes it text inside the request.

The list pages (`GET /api/collections`, `GET /api/collections/following`) run a fixed number of queries whatever `per_page` is: `collection_dicts` takes the post counts, follower counts and the viewer's follow flags with one `GROUP BY ... IN (ids)` query each, and the owners in one query.

## Following

`follow_collection` and `unfollow_collection` take a collection the user can see; a collection they may not see (private, removed, or its owner and the user in a block) is the same 404 as a missing one. Following your own is a 400, and following twice changes nothing. A collection made private is a 404 to its followers at once and keeps their follows, so it is back for them, and in `GET /api/collections/following`, when it is public again. A block between a follower and the owner does the same: the collection leaves `GET /api/collections/following` and comes back when the block ends.

## CSV

`export_csv` is the owner's CSV: the link of each post they can read, `/post/<id>`, one per line with no header, in the manual order. An unavailable post is left out. The API sends it as an attachment named after the slug.

## Reports

`content_report` rows (`target_type` `'collection'`) are the reports card's (L3, M0N-141). `delete_collection` does not touch them: the table has no foreign key to the collection, and what a report of a deleted collection becomes (closed as moot, kept as a record, dropped from the moderation queue) is the card's decision, as is the `status` it gets. So after a delete the queue can hold an open report whose target no longer exists. The reports card has to answer for a missing collection when it lists or decides a report, and may close such reports itself; the test `test_deleting_leaves_the_reports_for_the_reports_card` pins the current behaviour. `docs/lists.md` is the lists card's file and is not on main yet, so this section is the note for L3.

## API

| Route | Does |
| --- | --- |
| `GET /api/collections` | the caller's collections, newest first, paged |
| `POST /api/collections` | make one from `{name, description?, cover_gif_url?, is_public?}` (201) |
| `GET /api/collections/following` | the public collections the caller follows |
| `GET`, `PUT`, `PATCH`, `DELETE /api/collections/<id>` | read, change (only the fields sent; an unknown field or an empty body is a 400) and delete a collection (owner only, 404 for anyone else) |
| `GET /api/collections/<id>/posts` | the posts in the manual order, paged, each as described under Reading |
| `POST /api/collections/<id>/posts` | add the saved post `{post_id}` (201, or 200 when it is in already; 409 when it is not saved) (owner only) |
| `DELETE /api/collections/<id>/posts/<post_id>` | take a post out (owner only) |
| `PUT /api/collections/<id>/order` | store `{post_ids}` as the order (owner only) |
| `POST`, `DELETE /api/collections/<id>/follow` | follow and unfollow, answering `{following, follower_count}` |
| `GET /api/collections/<id>/export` | the CSV, as an attachment (owner only) |

`/api/collections/<id>/report` belongs to the reports card.
