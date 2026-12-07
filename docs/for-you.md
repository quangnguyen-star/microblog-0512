# For you: page and API

The web and API side of the For you feed (M0N-115). The ranking, the stored list, the job and the reader are in `app/feed/` (`ranking.py`, `for_you.py`); the routes in `app/main/feed_routes.py` and `app/api/feed.py` call `read_page` and `show_less`.

## Page

`/for-you` (signed in) lists the user's stored list, best first, a page at a time (`POSTS_PER_PAGE`). It is the same post card as every page. Each post carries two things from the `post/_why.html` slot:

- the line "Why am I seeing this?" with the reason: "You often like posts from @name", "Tagged #tag, which you follow", "You often like posts tagged #tag" or "Popular this week";
- a Show less like this button, in a form of its own, for posts that are not the user's own.

Show less posts to `/post/<id>/show-less` and goes back to the page it was on (`next`, a path on this site) or to `/for-you`. It lowers the author's and the tags' pull and takes the post out of the list at once. A missing post, a hidden post and an oversize id are a 404; a post of the user's own is a message ("You cannot show less of your own posts.").

Paging is by an opaque cursor, `?cursor=`, which the Older posts link carries; no cursor, or one the page did not make, is the first page. Back to the top returns to the first page. A user whose list has not been built yet gets one built on the first visit. A list with nothing in it says what to do and links to Explore.

A hidden post (an admin's view too), a muted word, tag or person, a blocked user and the announcement of an unpublished article never show: the reader applies the feed filter again on every page, whatever the stored list holds.

`/for-you` is a tab beside Lists (`_feed_tabs.html`, on the home page and on its own page).

## API

Bearer token, as everywhere. Errors are `{"error": message}` with the service's status.

| Request | Answer |
| --- | --- |
| `GET /api/feed/for-you?cursor=&per_page=` | `{items, next_cursor}`. An item is the post object with a `why` line; `next_cursor` is null on the last page. Pass it back as `cursor`; it is opaque. No cursor, or one that is not ours, is the first page. `per_page` is between 1 and 50 and defaults to the page size of the site. |
| `POST /api/posts/<id>/show-less` | `{shown_less: true}`. 404 for a post that is missing, hidden or too large an id; 400 for the user's own. |

## Permalink

`/post/<id>` (signed in) is the page of one post. A hidden post is a 404 for everyone but an admin, and so is the announcement of an unpublished article for everyone, an admin included. The viewer's mutes do not apply: the page is one the user opened on purpose.
