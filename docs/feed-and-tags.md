# Tags, mutes, trending and the tag summary: pages and API

This is the web and API side of the tag services in `app/feed` (`tags.py`,
`mutes.py`, `timelines.py`, `trending.py`, `summary.py`). The services own the
rules; the routes in `app/main/tag_routes.py` and `app/api/tags.py` only
call them.

## Tags in a post

A post's tags are the `#words` in its body, tagged when it is saved. On the
post card `post/body/_tags.html` lists them under the body as links, each
once, in the order they first appear, written as the author typed them
(`#Python`). Every link goes to `/tag/<name>` with the lower-case name, so
`#Python` and `#python` reach the same page, and `/tag/Python` shows the same
page too.

`app.feed.linkify.linkify_tags(text)` turns text into safe HTML with each tag a
link. Each piece of the text is escaped separately before it joins the markup.
Escaping the whole string first would turn an apostrophe into `&#39;`, which
the tag pattern reads as the tag `#39`.

## Pages

| Page | Who | What |
| --- | --- | --- |
| `/tag/<name>` | signed in | Posts with the tag, newest first, paged. Follow and mute buttons. "What's going on?" summary box. |
| `/tag/<name>/summary` | signed in | JSON `{text, generated_at}`; both null when there is no summary. |
| `/trending` | signed in | The last computed trending list and when it was computed. |
| `/settings` | signed in | Follow tags; mute words, tags and people (limits below). |
| `/user/<username>` | signed in | Mute and Unmute button for another user. |
| `/admin/tags` | admin (403 for anyone else) | Block a tag from trending; unblock a blocked tag. |

A name that cannot be a tag (not 2 to 30 letters, digits or underscores) has no
page: 404. A valid name nobody has used shows an empty tag page, so a tag can
be followed before its first post.

The trending box (`_trending_box.html`) sits beside the post list on the home
and explore pages. It shows the same list as `/trending`, with the time it was
computed, and says so when nothing trends.

### The summary

The tag page never waits for Gemini. It renders at once with "Thinking..." in
the summary box, and `static/tag_summary.js` fetches `/tag/<name>/summary`. The
summary takes 30 to 50 seconds the first time, and the script gives up after 70
seconds. It then shows the summary with the time it was generated, or "Summary
unavailable right now" when there is no Gemini key, the call failed or timed
out, the answer was refused, or the request failed. The posts list either way.

### Mutes

The home, explore, tag, trending and search pages and the API lists apply the
viewer's mutes. A muted tag's own page therefore lists nothing and says why. A
mute is private to the viewer. It does not apply to a muted user's profile or to
bookmarks.

A user holds at most 100 muted words and tags together; a word is at most 50
characters. Both limits are enforced by `app.feed.mutes` and answered as a
message on the settings page.

### Search

Elasticsearch ranks and pages the hits. The viewer's filter (hidden posts, mutes,
the post of an unpublished article) is applied afterwards, in one SQL query over
the page's ids (`app.feed.listing.listed_for`). A page of results can therefore
come back shorter than the page size, and the "older" link still follows the
total Elasticsearch reports. Filtering inside Elasticsearch would need every
viewer's mutes in the index.

## API

All of these take a bearer token. A missing or bad token is a 401 with only an
`error` key. Errors of the feed services are `{"error": message}` with the
service's status.

| Request | Answer |
| --- | --- |
| `GET /api/tags/<name>/posts?page=&per_page=` | `{items, _meta, _links}` like the other collections. Items are post objects. Newest first, hidden posts left out (admins too), the user's mutes applied. `per_page` is at most 100. |
| `POST /api/tags/<name>/follow` | `{name, following: true}`. Creates the tag when it is new. Following twice changes nothing. |
| `DELETE /api/tags/<name>/follow` | `{name, following: false}`. 404 when there is no such tag. |
| `GET /api/trending` | `{items: [{rank, name, score, post_count}], computed_at}`; `computed_at` is null before the first run. At most 10 items; blocked tags and the user's muted tags and words are left out. |

A name that cannot be a tag is a 404 on every one of these.
