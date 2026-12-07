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
| `/tag/<name>/summary` | signed in | JSON `{text, generated_at}`; both null when there is no summary. At most 20 requests per user per hour; past that `{text: null, retry_after}`, `retry_after` being the seconds until the next UTC hour. |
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

The tag page never waits for Gemini. The summary box is rendered hidden, so with
JavaScript off the page never reads "Thinking..." for good. `static/tag_summary.js`
shows the box with "Thinking..." and fetches `/tag/<name>/summary`. The summary
takes 30 to 50 seconds the first time, and the script gives up after 70 seconds,
which is longer than the 65 seconds the server waits for a summary another
request is making.

What the box ends up as:

| Answer | The box |
| --- | --- |
| `text` is a string | The summary, with the time it was generated. |
| `text` is null | Hidden altogether. That is the normal answer when there is no Gemini key, the tag has fewer than 3 posts by 2 authors, nobody used the tag, the model's answer was refused, or the user is over the hourly limit of summary requests. |
| The request failed (a network error, a non-2xx status, a reply that is neither text nor null) or took more than 70 seconds | "Summary unavailable right now". |

The posts list in every case. Each request counts against the user's 20 an hour
(`usage.reserve`, scope `tag_summary_user`) before it can spend the shared
hourly Gemini budget; a name that cannot be a tag is a 404 and counts for
nothing.

### Mutes

The home, explore, tag, trending and search pages and the API lists apply the
viewer's mutes. A muted tag's own page therefore lists nothing and says why. A
mute is private to the viewer. It does not apply to a muted user's profile or to
bookmarks.

A viewer's own posts that contain their own muted word or tag stay hidden from
their own home and explore pages: the mute is applied to every post, whoever
wrote it (decision D5, as built and tested). Unmute to see them again.

Home, explore and tag pages apply the mutes in the query, so a page is full
and the "older" link follows the posts that remain.

When a tag page has no post to list, what it says depends on why. The tag the
viewer muted says so and offers to unmute it. A viewer who holds any mute
otherwise reads "No posts to show" with a link to the mute settings, because
their muted word or author may be what hid every post. A viewer who holds none
reads "No posts use #name yet."

A user holds at most 100 muted words and tags together; a word is at most 50
characters. Both limits are enforced by `app.feed.mutes` and answered as a
message on the settings page.

### Search

Elasticsearch ranks and pages the hits. The viewer's filter (hidden posts, mutes,
the post of an unpublished article) is applied afterwards, in one SQL query over
the page's ids (`app.feed.listing.listed_for`). A page of results can therefore
come back shorter than the page size, and the "older" link still follows the
total Elasticsearch reports, except that a page the filter emptied shows "No
results found" without an "older" link (the total is the unfiltered one, so the
link would lead on from a page that says there is nothing). Filtering inside
Elasticsearch would need every viewer's mutes in the index. The one filter that
does run inside Elasticsearch is the one for subscriber-only posts, so that the
total never counts a post the viewer cannot read; see
[Subscriber-only posts](subscriber-posts.md#search).

### Subscriber-only posts

A post limited to a tier the viewer does not hold (`creator.gating.locked_for`)
shows the lock text instead of its body. The tag page and `GET
/api/tags/<name>/posts` select posts by the tag in the body, so a locked post
in them would tell the viewer that the body carries the tag: both leave it out
in the query (`tag_posts_query`, with `creator.gating.readable_by`) and again
on the page (`app.feed.listing.unlocked_for`). Every other listing keeps the
locked post with its lock text, and `post_dicts` gives it an empty `tags` list.
The whole rule, and every place that applies it, is in
[subscriber-posts.md](subscriber-posts.md).

### The post card

`post/body/_tags.html` sits after the body slot of the post card. When the
content-warning gate (the T21 card, M0N-119) hides a body, the tag list has to
be hidden with it: the links repeat words of the hidden text.

## API

All of these take a bearer token. A missing or bad token is a 401 with only an
`error` key. Errors of the feed services are `{"error": message}` with the
service's status.

| Request | Answer |
| --- | --- |
| `GET /api/tags/<name>/posts?page=&per_page=` | `{items, _meta, _links}` like the other collections. Items are post objects. Newest first, hidden posts left out (admins too), the user's mutes applied, subscriber-only posts the user cannot read left out (a page can hold fewer than `per_page` items). `per_page` is at most 100. |
| `POST /api/tags/<name>/follow` | `{name, following: true}`. Creates the tag when it is new. Following twice changes nothing. |
| `DELETE /api/tags/<name>/follow` | `{name, following: false}`. 404 when there is no such tag. |
| `GET /api/trending` | `{items: [{rank, name, score, post_count}], computed_at}`; `computed_at` is null before the first run. At most 10 items; blocked tags and the user's muted tags and words are left out. |

A name that cannot be a tag is a 404 on every one of these.
