# Direct messages

Two users who follow each other can send each other text, a GIF or an image in a private conversation. The workflow lives in `app/messaging/`. The web routes and the JSON API are thin callers of its services, which raise `MessagingError(status, message[, retry_after])` for a refusal. A conversation holds exactly two users, and there is one conversation per pair. The rows of the old one-way `Message` table were copied into conversations by the migration `e8a4d1f6b392`, and that table stays.

## Rules

The limits are constants in `app/messaging/rules.py`.

- **Who may message.** `can_message(sender, recipient)` is true when they are two different users, each follows the other, the recipient's `message_privacy` is not `nobody`, and neither has blocked the other. The privacy setting is `follow_back` (the default, "Everyone I follow back") or `nobody`, and a user changes it on the edit profile page.
- **The generic 403.** Every one of those refusals, on starting a conversation and on sending, is the same 403 with the text `You can't message this user.` (`GENERIC_REFUSAL`), so a sender cannot tell a block from a privacy setting or a missing follow.
- **Blocks.** A block is private to the blocker. It never notifies the blocked user, never touches a follow and writes no audit row. For the blocker the conversation is gone: it is left out of the list and every thread, send, unsend and image request for it is a 404. The blocked user still reads the thread and gets the generic 403 when sending. Unblocking brings the conversation back as it was. Blocking yourself is a 400.
- **Body.** At most `BODY_MAX` (1000) characters after the surrounding spaces are stripped. A message needs a body, a GIF or an image.
- **One GIF or image.** A message carries at most one of them, and never both. A GIF is a Giphy URL (`is_giphy_url`). Sending one needs no `GIPHY_API_KEY`: the key is only for the picker's search.
- **Unsend.** Only the sender, and only within `UNSEND_WINDOW_MINUTES` (10) of sending. A later try, or a second one, is a 409. An unsent message stays in both threads as a tombstone with no content. Its row keeps the content until the purge.
- **Rate limits.** A user may send `RATE_MESSAGES` (30) messages in `RATE_MESSAGES_WINDOW_SECONDS` (60) seconds and start `RATE_CONVERSATIONS` (10) conversations in `RATE_CONVERSATIONS_WINDOW_HOURS` (24) hours. Messages that were unsent count. Starting a conversation that already exists is not counted. The 429 carries `retry_after`, the seconds until one more fits.
- **Clearing.** `clear_conversation` hides everything sent so far from the one user who cleared, and not from the other. It no longer counts toward their unread number, and a conversation with nothing left to show drops from their list. Only messages sent after the clear show again.
- **Seen.** Reading a thread stamps `seen_at` on the messages the other user sent that have none yet. An unsent message, and one the reader cleared, is skipped.
- **Unread number.** Sending, reading, unsending and clearing refresh the `unread_message_count` notification of the user concerned.
- **Order of checks.** 404, 403, 409, 400, 413 and then 429, so a rate limit is the last thing asked.

## Web routes

All of these need a signed-in user.

| Endpoint | Method and path | What it does |
| --- | --- | --- |
| `main.block_user` | POST `/block/<username>` | Blocks the user and goes back to their profile. |
| `main.unblock_user` | POST `/unblock/<username>` | Removes the block. |
| `main.message_image` | GET `/messages/image/<id>` | The image of a message, see Images. |
| `main.report_message` | GET and POST `/messages/message/<id>/report` | The form to report a message, see Message reports. |
| `main.message_reports` | GET `/moderation/messages` | The queue of reported messages, for admins. |
| `main.moderation_message` | GET and POST `/moderation/message/<id>` | One reported message and the decision on it, for admins. |

## API endpoints

All of these are under `/api` and need a bearer token from `POST /api/tokens`. A request without one gets 401. A failure raised by a messaging service has the shape `{"error": "<status text>", "message": "<reason>"}`; a 401, a 413 for a request over the size limit and a 404 for an unknown username carry only `error`, and a request that matches no route or method is answered by the app's own 404/405 handling. A 429 also has a `Retry-After` header with the seconds to wait. Timestamps are timezone-aware ISO 8601 strings. The API follows the same rules as the web pages, through the same services.

| Endpoint | Success | Errors |
| --- | --- | --- |
| `GET /api/conversations?page=&per_page=` | 200 the viewer's conversations, newest last message first | |
| `POST /api/conversations` with `{username}` | 201 the conversation, or 200 when the pair already had one | 400 a body that is not a JSON object, or no text `username`, 403 the generic refusal, 404 unknown username, 429 |
| `GET /api/conversations/<id>/messages?page=` | 200 the messages, newest first, 50 to a page | 403 not in the conversation, 404 unknown id or hidden by the viewer's block |
| `POST /api/conversations/<id>/messages` with JSON `{body?, gif_url?}`, or multipart `body`, `gif_url` and an `image` file | 201 the message | 400 bad input, 403 not in the conversation or the generic refusal, 404, 413 an image over 5 MiB, 429 |
| `DELETE /api/conversations/<id>/messages/<message_id>` | 200 the message as a tombstone | 403 not in the conversation or not the sender, 404 unknown id or a message of another conversation, 409 after 10 minutes or already unsent |
| `POST /api/users/<username>/block` | 200 `{"blocked": true}` | 400 yourself, 404 unknown username |
| `DELETE /api/users/<username>/block` | 200 `{"blocked": false}` | 404 unknown username |
| `GET /api/messages/<id>/image` | 200 the image bytes | 403, 404, see Images |

A conversation is `{id, with {id, username}, last_message, unread_count, last_message_at}`. `with` is the other user. `last_message` is `{preview, sent_at, mine, deleted}`, or `null` when the viewer can see no message in it. `preview` is the whole body, `GIF` or `Image` for a message with no body, and `null` for an unsent one, whose `deleted` is then `true`. `last_message_at` is `null` for a conversation with no message yet.

A message is `{id, conversation_id, sender {id, username}, body, gif_url, image_url, sent_at, seen_at, deleted, mine}`. `body` is an empty string when there is none, and `gif_url` and `image_url` are `null` when there is none. `image_url` is the path of `GET /api/messages/<id>/image`. `mine` says the viewer sent it. `seen_at` is a time only on the viewer's own messages the other user has opened, and `null` on every other. An unsent message has `body`, `gif_url` and `image_url` all `null` and `deleted` true, in the thread and in the answer to the unsend.

The lists are paged by hand in the usual `items`, `_meta` and `_links` shape. `per_page` of the conversation list defaults to 10 and is held between 1 and 100, and the thread has a fixed 50 to a page. A page past the end has no items, and an empty list has `total_pages` 0.

Reading a thread marks every message the viewer received in it as seen before the answer is built, whatever page was asked for. A conversation is only visible to its two users: anyone else, an admin included, gets 403. A conversation the viewer hid by blocking is 404, like an unknown id or one past the database integer range. Unsending checks the conversation first and then that the message is in it.

A send takes either a JSON object or a multipart form. A refused sender gets the generic 403 before the body is parsed, so a body that is not an object, or one over the size limit, never answers in its place. For anyone else a body that is neither a multipart form nor a JSON object, or a JSON body that is not an object, is a 400, and the whole request may be at most 6 MiB (`MAX_CONTENT_LENGTH`): a larger one is a 413.

Blocking twice, and unblocking a user who was not blocked, both answer 200 with the new state.

## Images

`process_upload(file_storage)` in `app/messaging/images.py` checks an uploaded file before it is stored. It reads at most `IMAGE_MAX_BYTES` (5 MiB) and answers 413 for more. It decodes the file with Pillow and accepts only a JPEG or a PNG. Anything else, a corrupt file or one over `MAX_PIXELS` (30 million pixels) is a 400. It applies the EXIF orientation, shrinks the long side to `IMAGE_MAX_SIDE` (1600) pixels without enlarging, and encodes a fresh file, so no metadata of the upload is kept. The result is stored in the `direct_message_image` table next to the message.

`load_image_for(viewer, message_id)` decides who may read it, for the web route and the API alike:

- A message with no image, or no message, is a 404 for everyone.
- A participant gets it, except that an unsent message, or a conversation the viewer blocked the other side of, is a 404.
- A user who is not in the conversation gets 403, unless they are an admin and the message has an open report. A moderator who is not an admin gets 403.

The bytes are sent with the stored mime type, `Cache-Control: private, no-store` and `X-Content-Type-Options: nosniff`.

## Message reports

The other person in a conversation can report a message with a reason of `spam`, `harassment` or `other` and an optional note. Only an admin sees the queue (`main.message_reports`) and decides (`main.moderation_message`), with the same three actions as for a post: dismiss, remove or warn. A removal marks the message deleted and leaves its content in place until the purge. No notice, flash, queue or message page and no API answer names a reporter, and the admin audit log (`/audit`) shows the actor of `message_report_filed`. The full rules are in `docs/moderation.md`, under Reported direct messages.

## Retention and the purge

A message is purgeable when it has no open report and either was unsent or removed more than `PURGE_AGE_DAYS` (30) days ago, or both users cleared the conversation after it was created and the later of the two clears is more than 30 days old. Exactly 30 days is kept.

`purge_messages()` in `app/messaging/retention.py` deletes those messages and their image rows. The closed reports and the decisions of a purged message stay, with `message_id` set to `NULL`. It deletes the conversations that have no message left and that both users cleared, and it moves `last_message_at` back for a conversation that lost its newest message. A second run, or one that overlaps another, changes nothing twice.

`start_purge_scheduler(app)` runs it once a day, in a daemon thread started by `create_app()`, at the hour `MESSAGE_PURGE_HOUR_UTC` (0 to 23, default 3). A value outside 0 to 23, or `TESTING`, turns it off. `flask purge-messages` runs the purge once and prints the counts `messages`, `images` and `conversations`. The startup flow in `docs/architecture.md` has the rest.
