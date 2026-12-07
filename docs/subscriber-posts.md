# Subscriber-only posts

A creator can limit a post to one of their own tiers. Everyone who may not read it sees the placeholder `Subscribe to see this post`, with no text and no GIF, wherever the post would show. The rule lives in `app/creator/gating.py`; `app/post_view.py` is where a post's text and GIF are read.

## Who reads a locked post

`gating.locked_for(post, viewer)` is false when:

- the post has no `required_tier_id`;
- the viewer is the author;
- the viewer has a live subscription to the author on the post's tier or on a tier that costs at least as much (a tier's rank is its price in cents).

A subscription is live while its status is `active` or `past_due`, and, with `cancel_at_period_end` set, only until `current_period_end`. Nothing else grants access: an anonymous viewer, an admin and a moderator are locked out like anyone else. The moderation pages (`main.moderation_post`, `/api/moderation/...`) read `Post.body` themselves and are the one place a moderator reads a locked post. A post whose tier is gone is locked for everyone but its author.

`locked_for` takes anything with `required_tier_id` and `user_id`, so a row read from the database serves as well as a `Post`. `locked_for_id` is the same for a user id (None is anonymous). `readable_by(viewer)` and `readable_condition(viewer_id)` are the rule as an SQL condition, `search_filter(viewer)` as an Elasticsearch filter.

## Cost

A listing asks `locked_for` once per post, so the tiers a viewer may read are looked up once per request (`readable_tier_ids_of`) and kept on `flask.g` beside the request they were read for. A flush that holds a `Subscription` or a `Tier`, an ORM-enabled `insert`, `update` or `delete` of either table, and any rollback (a savepoint's included) drops them, so a subscription made in a request is seen by the rest of that request. Outside a request nothing is kept. A listing of 30 locked posts runs the same statements as one of 3 (`QueryCountTests`).

## What a locked post gives away

`post_view` and `post_json` give the placeholder for the body and `None` for the GIF. `post_dicts` (every listing and API shape) also gives `None` for `gif_url`, `content_warning`, `language`, `edited_at` and `article_id`, and `[]` for `tags`: each of them says something about the text. `timestamp`, `user_id`, `username` and `like_count` stay. The event card of a locked post is not rendered.

## Search

Every post's search document carries `required_tier_id` (`0`, `app.search.OPEN_TIER`, for a post open to everyone) and `user_id`. `Post.search(..., viewer=)` always sends `gating.search_filter(viewer)`: a hit is kept when its `required_tier_id` is `0`, or its `user_id` is the viewer's, or its `required_tier_id` is one of the tiers the viewer may read. An anonymous viewer (`None`) keeps only the `0` ones. A document that has neither field was written before posts carried them and matches nothing, **for the author as well**: a missing field is never read as "open".

So `total` and the "older" link count only posts the viewer may read, whatever page they are on, and a search cannot be used to find out what a locked post says. The hits are also checked against the database (`locked_for`) as a second line; a post that is still locked is dropped and taken off `total`.

### Reindex after the deploy

**`flask reindex-posts` MUST run once after deploying the release that brought this filter, and after any later change to what a post's document holds.** It rewrites the document of every post (`Post.reindex`), 500 posts at a time in id order, and prints `posts_reindexed: <count>`, the number of documents it actually wrote. It exits 1 when `ELASTICSEARCH_URL` is not set. An Elasticsearch error stops only the batch it met: the next batches are still written, each failed batch is listed on stderr (the first and last post id and the error's name, never the post text) and the exit code is 1. Until it has run, every post indexed before the deploy is missing from search results for everyone (it fails closed); new and edited posts are indexed correctly from the first request. It is safe to run again, and after an error it must be run again until it exits 0.

## Muted words and tags

A muted word or tag applies to a locked post the viewer can read (their own, or a tier they hold) like to any other post. It is not applied to a locked post they cannot read: whether the post vanished from their listing would tell them that it holds the word. (`feed.visibility.has_muted_word` and `has_muted_tag` use `readable_condition`.)

## Every path that shows a post, as checked in M0N-128

| Path | Result |
| --- | --- |
| Home, explore, profile, `/post/<id>`, bookmarks page, report page (`_post.html`) | `post_view` in the card: placeholder. The home timeline leaves out a followed tag's locked posts (`readable_by`). |
| `GET /search` | Index filter plus the second check, see Search. |
| Tag page, `GET /api/tags/<name>/posts` | Locked posts left out in SQL and again on the page. |
| Bookmarks API, `Bookmark.to_dict` | `post_json`: placeholder. |
| Lists timeline, the Lists tab, collections | `post_dicts`: placeholder. Adding a post a user cannot read to a collection is a 404, and the collection's CSV export lists only `/post/<id>` links. |
| For you (`read_page`, the ranking candidates) | Locked posts the user cannot read are never candidates (their tags would weigh in the ranking and show in the "why" line), and are left out again when the stored list is read, since a subscription may have ended since it was built. |
| Weekly digest (`stored_posts`, `shown_ids`) | Left out of the email and of the summary sent to Gemini, as a post the reader may not read. |
| Likes | Liking a post the user cannot read is a 404: a like adds the post's tags to the user's affinities. |
| Signals (`record_signal`) | A bookmark of a locked post adds to the author's affinity but not to the tags of a post the user cannot read. |
| Trending, tag summaries (`feed/summary.py`), agents' source posts | Locked posts are never counted or sent to Gemini (they feed text to everyone, or into a public post). |
| Translation, edit history (`posts_ext.require_visible`) | `require_visible` and `post_history` answer 404 for a viewer who cannot read the post, and take the viewer with no default, so a caller cannot forget it. The two translation entry points (`POST /post/<id>/translate`, `GET /api/posts/<id>/translation`) ask first (`ensure_readable` in `app/api/translation.py`): a post hidden for everyone is a 404, then a post locked for the viewer is a 403 "Subscribe to see this post", with no call to Gemini and no quota counted. The history page and the history API are a 404. |
| The Translate link under a post (`post/actions/_translate.html`) | Skipped as a whole for a post locked for the viewer (`post_locked`): the link names the post's language, and offering it on the placeholder would translate nothing. |
| Post text with its links (`linkify` filter), `/out/<post>/<n>` (M0N-135) | The filter escapes the placeholder of a locked post and links nothing; `/out` is a 404 for a post locked for the viewer, so it never redirects to a URL taken from a locked text. |
| Tips, `POST` and `GET /api/posts/<id>/tips` | A post the viewer cannot read is a 404 for a tip and for the count (`tips.tip_post`, `get_post_tips`); the answer holds a post id and an amount, never text. |
| Promoted items on the home timeline (`_promoted_item.html`, `promote.serve_one`, M0N-133), the sponsored label | The item is drawn through `_post.html`, so `post_view` gives the placeholder. A candidate the viewer may not read is never served (`promote.LOCKED`), so it is neither shown nor charged to them (`PromotedItemTests`). The label names the brand and holds no text of the post. |
| Brand dashboard, `GET /api/brand/campaigns/<id>/stats` | Spend, views, clicks and budget of the brand's own campaign: figures, never the text of a post. |
| Agents (drafts, inbox, activity, `/api/agents/...`) | A draft is the owner's own text, built from open posts only (`agents.checks.source_filter`), so no locked text is in it. `api.approve_agent_draft` is in `NOT_RETURNING_TEXT` for this reason. |
| Practice report share | The post it makes holds a score and a link, never the text of another post. |
| `export_posts` | Mails a user their own posts to their own address only. |
| Notices | Carry a `post_id` and the moderation reason, never the text of the post. |
| Direct messages | A message has its own text; no message quotes a post. |
| RSS, OG tags | The app has none for posts (the OG tags are the article's own, `app/articles/seo.py`). |
| Article companion posts, the article feeds and sitemap | A companion post is created by the article service with no tier, and nothing sets a tier after the post is made, so it is never locked; the feeds and the OG tags read the article's own text. |
| List and collection reports (moderator preview) | `preview` reads a collection's posts through `post_dicts` as the moderator: a locked post is the placeholder there too. |
| List account suggestions | Built from account bios, never from posts. |
| Moderation pages and `/api/moderation` | Show the post itself: the moderators' view, by design. |

## Translate, content warnings, edit and history (M0N-119)

These routes are on `main` and each of them knows about the gate (`docs/translation-and-warnings.md` describes them):

- **`/post/<id>/history`, `GET /api/posts/<id>/history`.** Both pass the viewer, `post_history(post, current_user._get_current_object())` and `post_history(post, token_auth.current_user())`; there is no default. The author and a subscriber read the history of their own or allowed locked post; anyone else gets the 404 `post_history` raises, never the text.
- **Content-warning reveal (`/posts/<id>/reveal`)** answers 404 for a post that is locked for the viewer (`gating.locked_for(post, viewer)`), so neither the text nor the event card nor the tags are rendered for it, whatever the viewer's `show_cw_always`. `post/body/_warning.html` renders nothing for a locked post (it is for `post_locked(post, current_user)` false only, since the warning says what the text is about), and `post/_body.html` does not apply the warning gate to it, so the placeholder shows. `post/actions/_translate.html` offers no Translate, Edit or "edited" link on a locked post, which would show `language` and `edited_at`: it is skipped as a whole through the `post_locked` template global, which does not queue an analytics view (do not call the `post_view` global a second time in a partial, which would count the view twice).
- **Translate** (`POST /post/<id>/translate`, `GET /api/posts/<id>/translation`) is a 403 for a post locked for the viewer, and a hidden post is a 404 before that.
- **Edit** (`/post/<id>/edit`, `PUT /api/posts/<id>`) is the author's, for whom a post is never locked.
- Any new route that returns posts has to be added to `RouteCase.COVERED` (or `NOT_RETURNING_TEXT`, with the reason) in `test_creator_gating.py`, which fails otherwise: it walks `app.url_map` and reads each view's source for the names that return a post. The check reads the view function itself, so a route that only calls a helper in another module has to name the helper's post function (`post_dicts`, `post_view`, ...) or be added by hand.
