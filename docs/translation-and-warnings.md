# Translation, content warnings and post edits

The services are in `app/posts_ext/` (`translation.py`, `warnings.py`, `edits.py`); they raise `PostExtError(status, message)`, a `ServiceError`, and commit. This page is about the pages and the API built on them: `app/main/post_routes.py`, `app/api/translation.py`, `app/api/post_edits.py`, the fragments `post/actions/_translate.html`, `post/body/_warning.html`, `settings/_language.html`, the pages `post_edit.html` and `post_history.html`, and `static/post_ext.js`.

## What a post card shows

| Control | Test id | Shown when |
| --- | --- | --- |
| Translate button | `translate-post-<post id>` | The viewer is signed in, the post is not theirs, is not hidden, is not a subscriber-only post the viewer cannot read, and has a detected language other than the viewer's target language. |
| Edit link | `edit-post-<post id>` | The viewer wrote the post and `edit_post` would take it: not hidden, not removed, not an article's companion, within 30 minutes of posting. |
| "edited" label, a link to the history | `post-edited-<post id>` | The post has `edited_at`. |
| Content warning and its text | `content-warning-<post id>`, `content-warning-text-<post id>` | The post has a warning. |
| Show post button | `show-post-<post id>` | The post has a warning and the viewer has not turned warnings off. Its accessible name is "Show post: <warning>", it has `aria-controls` on the post text. The name already holds the warning, so there is no `aria-describedby` (a screen reader would read it twice). |
| Add content warning (a disclosure with a field and a button) | `warning-controls-<post id>`, `warning-input-<post id>`, `add-warning-<post id>` | The viewer is an admin and the post has no warning. |
| Remove warning button | `remove-warning-<post id>` | The viewer is an admin and the post has a warning. |

The target language of Translate is the viewer's preferred language (settings), else the page language when it is one of English, Vietnamese, Spanish, French and Japanese, else English.

## The content warning gate

The server never renders the text or the GIF of a warned post in a listing (home, explore, a profile, bookmarks, the post page) unless the viewer has `show_cw_always`. `post/_body.html` leaves out the text, the GIF, the event card (the title, time and place of a linked event) and the tag links of such a post and `post/body/_warning.html` renders the warning and a "Show post" button instead. The empty `<span id="post<id>" tabindex="-1">` stays so the script has somewhere to put the text and focus can move to it: the screen reader reads the text when the script focuses the span, and the span is not also a live region, which would read it a second time. The tag links are left out because they are made from the text.

`GET /posts/<id>/reveal` (signed in, session) answers `{body, gif_url, event_html, tags_html}` for a post the viewer may see (an admin sees a hidden one; nobody sees the announcement of an unpublished article; oversize ids are 404). `static/post_ext.js` puts the body, a GIF with the test id `post-gif-<id>`, the event card and the tag links where the server left them out, then hides the button, moves focus to the text it revealed and shows the Translate control, which is rendered hidden on a gated card so that a translation cannot show the text first. If the request fails the button comes back with "The post could not be shown. Try again.", or with "Reload the page and try again." when the session has ended.

The history page applies the same rule to its versions, and to every one of them when any version, the current one included, has a warning: a version stored before a warning was added is the text the warning hides. Each shows "The text of this version is hidden by a content warning." until the viewer opens `?show=1` ("Show all versions") or has `show_cw_always`.

The JSON API is not gated: `content_warning` is a key on the post object (null when there is none) and the client decides what to show. It is also on the post embedded in a bookmark.

## Admin warnings

`POST /post/<id>/warning` (field `warning`) and `POST /post/<id>/warning/remove`, admin only (403 otherwise), call `set_content_warning`. The author gets a `content_warning_added` or `content_warning_removed` notice unless the admin is the author, and an audit entry is written. A blank text on the add route is refused with a message before the service is called (the service would read it as a removal). Both routes go back to `next` with `#post<id>`.

A warning an admin put on a post (the newest `content_warning_added` or `content_warning_removed` entry of the post is an add by someone other than its author) cannot be changed or removed from the author's edit page; see Editing and history. `edit_post` writes the same two entries, with the author as actor, whenever an edit changes the warning (a replacement is a `content_warning_added` with the new text), so once the author has cleared or replaced an admin's warning the newest entry is theirs and the warning they set afterwards counts as theirs, not the admin's.

## Translate

`POST /post/<id>/translate` (signed in, JSON body `{lang, csrf_token}`) is what the card calls. It answers `{text, cached, lang}`, or `{error}` with the status of the service's error: 400 for an unsupported language or your own post, 404 for a hidden post, 429 "Slow down" for the 31st request of the hour (counted cached or not), 503 "Translation unavailable right now" for a Gemini failure, a missing key or an unusable answer. A subscriber-only post the viewer cannot read is 403 and is never sent to Gemini, and its card has no Translate button. A body that is not a JSON object (`5`, `"x"`, `[]`, `null`), a `lang` or `csrf_token` that is not text, or a CSRF token that is missing or has expired is 400 (`{error, reload: true}` for the CSRF case).

The script shows "Translating..." while it waits, gives up after 70 seconds (Gemini answers in 30 to 50 and the server's own timeout is 60), and on success replaces the text with the translation, shows "Translated by AI" and turns the button into "Show original" (then "Show translation"). The original stays in the page until the answer arrives, and stays when the answer is an error, which is shown next to the button. The server's own message is shown for a 403, a 404 and a 429 ("Slow down"), and "Reload the page and try again." for an expired CSRF token; every other failure shows "Translation unavailable right now".

Known limit: the 429 does not say when to try again. `usage.reserve` answers with a bool, not a retry time, so the response has no `retry_after` and no `Retry-After` header and the page cannot show a countdown.

`app/translate.py` and `POST /translate` are unchanged and no post links to them any more.

## Editing and history

`GET`/`POST /post/<id>/edit` is the author's page (403 for anyone else, admins included; 404 for a post the viewer cannot see). Saving calls `edit_post` and goes to the post.

The warning is decided on the server when the form is saved (`warning_to_save`), from the post as it stands then, not from what the browser sends. When an admin set the warning (`warning_locked`) the page hands `edit_post` `None`, which keeps it, whatever the form holds: a missing, blank or changed field and any `shown_warning` all leave it and write no `content_warning_removed` entry. The field is read-only with the sentence "An admin added this content warning, so it cannot be changed or removed here." (`edit-content-warning-locked`), and the sentence holds for a crafted request and for a form opened before the admin added the warning, not only for the page as rendered. For a warning the author wrote, or none, the form carries the warning it was rendered with in a hidden field `shown_warning`; a field that still holds it is not an edit, so the page hands `edit_post` the warning as it stands (which `edit_post` does not check again) or `None` when there is none. A changed field is an explicit edit, a blank one removes the warning, and so does a form with no `shown_warning`. A warning is one line: a line break or tab inside it is a 400 ("A content warning cannot contain line breaks or tabs."), and surrounding whitespace is trimmed. A 409 (window passed, hidden, removed, an article's companion) shows the reason and no form; a 400 (empty, over 140 characters, a warning over 60) shows the reason above the form with what was typed.

`GET /post/<id>/history` is open to any signed-in viewer and lists every version oldest first, the current one marked. Test ids are keyed to the post and the version number: `history-version-<post id>-<version>`, `history-body-<post id>-<version>`, `history-warning-<post id>-<version>`, `history-current-<post id>-<version>`. A post hidden for everyone has no history (404), and neither does a subscriber-only post to a viewer who cannot read it (403).

## Settings

`/settings` has a "Language and content warnings" section (`settings/_language.html`): the preferred language (English, Vietnamese, Spanish, French, Japanese, or "Same as the page language"; `settings-language-select`) and "Always show posts with content warnings" (`settings-show-cw-always`), saved with `POST /settings/language`. The select shows the stored language, "Same as the page language" for a person who never chose one, so saving only the switch does not pin the language of the page; choosing it again clears the preference.

## API

All of these use token auth, oversize ids are 404 and errors are `{"error": message}` through the `ServiceError` handler.

| Request | Answer |
| --- | --- |
| `GET /api/posts/<id>/translation?lang=<code>` | `{post_id, lang, text, cached}`. Errors as for the Translate route above. |
| `PUT /api/posts/<id>` with `{body, content_warning}` | The post object after the edit. 400 for a body that is not a JSON object, empty, over 140 characters or a warning over 60, or text with a NUL, a lone surrogate or a control character other than a line break or tab; 403 for anyone but the author; 409 after 30 minutes, for a hidden or removed post and for an article's companion. Leaving `content_warning` out removes a warning the author wrote and keeps one an admin put there; an explicit blank string removes either. A warning with a line break or tab inside it is 400. A change to the warning is also written to the audit log as `content_warning_added` or `content_warning_removed` with the author as actor. |
| `GET /api/posts/<id>/history` | `{items: [{version, body, content_warning, timestamp, current}]}`, oldest first. 404 for a hidden post. |

Tests are in `test_post_ext_web.py`; the services' are in `test_post_ext.py`.
