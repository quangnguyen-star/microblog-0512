# Sponsored offers, disclosure, review and settlement (M0N-132)

A brand sends a creator an offer at the creator's own rate; the creator accepts
and writes the post; the post is checked; the brand approves it, and only then
is the post created and the creator paid. Code: `app/sponsor/offers.py`,
`checks.py`, `review.py`, `settlement.py`, `offer_jobs.py` and
`app/api/sponsor_offers.py`. Tests: `test_sponsor_offers.py`. Campaigns, budget
and the marketplace are in `docs/sponsor.md`; money is in `docs/payments.md`.

Money is integer cents. Nothing in the package commits except the API views
(and the job, which commits per offer), so a service call and the money it
moves stand or fall together. The one exception is the safety check: the Gemini
call writes its `gemini_call` row and commits the session (see below).

## The states of an offer

    sent -> accepted | declined | expired
    accepted, changes_requested -> submitted | in_review      (the creator submits)
                                -> expired                    (7 days, see below)
    in_review -> submitted                                    (an admin passes it)
              -> accepted, or changes_requested               (an admin rejects it)
    submitted -> changes_requested                            (the brand, at most twice)
              -> posted                                       (the brand approves)
    sent, accepted, in_review, changes_requested -> cancelled (the brand withdraws)

A campaign that ends turns every open offer into `cancelled` (`campaigns.end`).
`approved` is a status of the table but an offer is never left in it: approving
creates the post, marks the offer `posted` and settles it in one transaction,
so no offer is left holding money and the job has no stranded approvals to
release. A move the table does not allow is a 409 that names the state.

## Routes

All need the bearer token (401 without). An id that is zero, negative or above
2**31 - 1 is a 404, like one that does not exist, and so is another user's
offer. Errors are `{"error": ..., "message": ...}`.

| Route | Who | Answer |
| --- | --- | --- |
| `POST /api/brand/campaigns/<id>/offers` `{creator_id}` | approved brand | 201 offer, `Location` |
| `GET /api/offers?status=&campaign_id=` | any user | page of the offers they sent or were sent |
| `GET /api/offers/<id>` | the brand or the creator | 200 offer |
| `POST /api/offers/<id>/accept`, `.../decline` | the creator (Creator mode) | 200 offer |
| `POST /api/offers/<id>/submit` `{body, gif_url}` | the creator | 200 offer: `submitted` or `in_review` |
| `POST /api/offers/<id>/request-changes` `{note}` | the brand | 200 offer |
| `POST /api/offers/<id>/withdraw` | the brand | 200 offer, `cancelled` |
| `POST /api/offers/<id>/approve` | the brand | 200 offer, `posted`, with `post_id` |
| `GET /api/admin/sponsor-review?status=` | admin | page of reviews, `pending` by default |
| `POST /api/admin/sponsor-review/<offer_id>/pass`, `.../reject` `{note}` | admin | 200 review |

An **offer** is `{id, campaign_id, role, brand_id, creator_id, rate_cents,
status, expires_at, responded_at, body, gif_url, change_rounds, change_note,
post_id, settled_at, created_at}`; `role` is `brand` or `creator`, whichever
the caller is.

## Sending

The rate is the one on the creator's marketplace profile when the offer is
sent, and stays on the offer. Refused:

- 409 when the campaign is not running (a draft, paused or ended campaign takes
  no offers), when the creator already has an open offer for the campaign, or
  when the rate is more than the campaign has left to promise:
  `remaining = reserved - settled - committed offers - view spend`. The
  campaign's ledger account already holds `reserved - settled - view spend`, so
  `offers.remaining_cents` is that balance less `budget.committed_cents`: the
  rates of **every open offer** (sent, accepted, submitted, in review, changes
  requested) and of approved or posted ones that are not settled (the rule and
  its callers are in `docs/sponsor.md`). The same check runs again at approval,
  under the locks, with the offer being approved left out of what is committed.
- 404 when the creator is not listed to the brand: not a creator, not opted in,
  the brand itself, or blocked either way.

A sent offer expires after 72 hours. The creator cannot answer it from then on
(409), even before the job has run. An **accepted** offer whose post never comes,
and a **`changes_requested`** one whose changed post never comes, expire **7
days** after they last came back to the creator (`offers.ACCEPTED_TTL` and
`offers.CHANGES_TTL`, in `offers.CREATOR_TTLS`), so a creator who stalls does
not hold the campaign's money until the campaign ends. The 7 days are counted
from `responded_at`, which is set when the creator accepts, when the brand asks
for changes (`request_changes`) and when an admin rejects a post and sends it
back (`review.decide`): the time a post waits for the brand or for an admin is
not the creator's, so an offer accepted on day 0, submitted on day 1 and
rejected by an admin after day 7 still has 7 days from the rejection. Because
`responded_at` is on the offer, a brand that reads it sees it move when an admin
returns a post, though the status it sees does not change. A `submitted` or
`in_review` offer waits for the brand or an admin and has no TTL; the campaign's
end withdraws it.

The brand can take an offer back with `POST /api/offers/<id>/withdraw`
(`offers.withdraw`) while it is `sent`, `accepted` or `changes_requested`, and
so while it is `in_review`, which the brand sees as one of the last two; the
review is closed (`void`). The offer becomes `cancelled`, its rate stops being
committed and the creator is told (notice kind `offer_expired`, the text says
the brand withdrew it: the notice kinds and audit actions are listed in
`app/moderation/rules.py`, which this card does not edit, so there is no
`offer_withdrawn` kind or audit row yet). Any other offer is a 409 that names
its state as the brand sees it (`posted`, `submitted`, `declined`...). Another
brand's offer is a 404.

`sponsor_offers_job(now=None, clock=time.monotonic, budget=240, cap=1000)`
expires every offer past its time, sent ones first and each kind oldest first,
tells both sides and returns `{"expired": n, "failed": n}`. Each offer is
expired and committed on its own under the campaign's lock, so a second run, or
a creator answering at the same moment, changes nothing more. An offer that
raises is rolled back, logged by the name of its error's class alone (never its
message), skipped for the rest of the run and tried again by the next one, so
one bad offer cannot hold the others back. A run reads the offers in batches of
200 and handles at most `cap` offers, and starts none once `budget` seconds of
`clock` (injectable, for the tests) have passed: the rest wait for the next run
(the job's lease is 600 seconds).

## The post and its checks

`submit` takes `{body, gif_url}`: the body is 1 to 140 characters of text a
post may hold, the GIF (optional) a GIPHY link; either is a 400 otherwise.
Then, in this order:

1. **Required words.** The app itself checks every required word of the
   campaign (`checks.missing_words`): a word counts when it stands alone,
   whatever its case ("Acme" is in `#Acme!`, not in `Acmeville`). A post that
   misses one is a 409 that names them, and nothing is stored or sent to Gemini.
2. **Safety check.** Gemini feature `sponsor_check` (prompt version `p2`) is
   asked for `{risky, fits_brief, reason}`. The brief, the required words and
   the post are other people's text, so they go in as **one JSON document in a
   fenced block** (a backtick is written `\u0060`, so nothing can close the
   fence) and the instruction comes after it; the verdict is still read
   strictly (a real boolean for `risky` and `fits_brief`, else no verdict).
   The check is capped: **20 a creator and 300 in all per UTC day**
   (`usage.reserve('sponsor_check', 0, 300, 'day')` for all first, then
   `usage.reserve('sponsor_check', creator_id, 20, 'day')`, so a refusal of the
   shared slot does not spend the creator's; a creator already at 20 is read
   first and does not use a shared slot either). Past either cap nothing is
   sent and the post is treated as having no verdict. A post that is clean goes to the
   brand (`submitted`, and the brand is told). A post that is **risky or off
   brief**, or for which there is **no verdict** (no key set, the call failed,
   the answer was not that object), goes to the admin queue (`in_review`) and
   never to the brand directly. With the key unset nothing is sent and every
   submission waits for an admin; the queue shows `check: null` and
   `check_message: "AI check unavailable"`.

The session is rolled back right before the Gemini call, so no transaction is
held while it answers (up to a minute); the offer is locked again and its state
checked again afterwards, so two submissions at once leave one.

## Admin review

`GET /api/admin/sponsor-review` lists reviews (`{review_id, offer_id, status,
campaign: {id, name, brief}, brand, creator, body, gif_url, check,
check_message, note, reviewer_id, created_at, decided_at}`), the oldest first
while pending. A review is `pending`, `passed`, `rejected` or `void` (its offer
ended before an admin decided it: the campaign was cancelled or completed, see
`campaigns.void_reviews`); the pending queue lists only reviews whose offer is
still `in_review`. **The decision routes take the OFFER id** (`offer_id`, not
`review_id`): the review that decides is the offer's pending one, and the id of
another offer's review answers for the offer that has that number, or 409 when
that offer waits for nobody. An admin cannot pass or reject the post of an
offer of their own (403). **Pass** forwards the post to the brand (`submitted`). **Reject**
returns it to the creator, who is sent the optional note and writes it again:
the offer goes back to `accepted`, or to `changes_requested` if the brand had
already asked for changes, and **a rejection never uses one of the brand's two
change rounds**. A review that is not pending is a 409.

A post that waits for an admin is **invisible to the brand**. The brand sees
the offer as it was before the creator submitted (`accepted`, or
`changes_requested` after a round), `GET /api/offers?status=in_review` finds
nothing for it, and it may neither approve nor ask for changes (409). It reads
the text of a post only while it is `submitted` to it or `posted`, so a post
that an admin returned is not shown to it either.

## Change rounds

A brand may ask for changes to a submitted post twice (`note`, 1 to 500
characters). The creator then submits again and the same checks run. A third
request is a 409; the brand can approve the post as it is.

## Approval and settlement

`approve` locks the campaign row first, then the offer, then the ledger
accounts (the order of `docs/payments.md`, so an approval cannot race
`campaigns.end`). It refuses (409) a creator who is blocked from posting and a
campaign that cannot cover the rate any more (`remaining` with this offer's
own rate left out of what is committed). Then, in one transaction:

1. the post is created, by the creator, with `sponsor_offer_id` set. **The post
   exists only from this point.**
2. the offer becomes `posted`, with its `post_id`;
3. `settlement.settle` pays the creator once: campaign -R, creator +R, creator
   -F, platform +F, with F = `ledger.fee_for(R)` (10%, half up), under the
   ledger group key `settle:<offer id>`. `offer.settled_at` and
   `campaign.settled_cents` say the same from the offer's side, and a replay of
   the key writes nothing and counts nothing twice.

**Settlement happens here, when the post goes live (AC-3.7)**, so `approved`
is never persisted: the offer goes from `submitted` straight to `posted`, with
`settled_at` set. Settling is done once per post whatever happens next.

The creator is sent `offer_approved` (linking the post) and `offer_settled`
notices; the search index is told of the post after the commit, as for an
agent's post.

## Disclosure

The label "Sponsored by @brand" is read from `post.sponsor_offer_id`
(`post_view.sponsor_username`, and `checks.disclosure` for the label text), never
from the post's text. A listener on `Post.sponsor_offer_id` refuses (409) any
change of an offer id a post already has, to another id or to none, and
**`edit_post` refuses (409, "A sponsored post cannot be edited.") any edit of a
post that has an offer id**, whatever its age: the brand approved and paid for
the text it saw, and an edit after that could drop a required word or add what
the safety check never read. The author check still comes first (403).

The data is on every post: `post_view(post, viewer).sponsored_by` is the brand's
username (None for any other post), and `post_json` and `post_dicts` carry it as
`sponsored_by` (null for an ordinary post; `serialize.POST_KEYS` has it).
`post_dicts` fills it with **one lookup for the whole page**
(`post_view.sponsor_usernames(posts)`, passed on as `post_view(post, viewer,
sponsors)`), none when no post of the page is sponsored. A caller that shows one
post at a time still works: `post_view(post, viewer)` and `sponsor_username(post)`
look up that one post, and cost nothing for a post with no offer id.

The HTML pages get the same single lookup. `post_view` has a
`before_render_template` hook that, for a template given a `posts` list, runs
`load_sponsors(posts)`: one query for the brands of the sponsored posts of the
page, kept for the request in a map on `flask.g` (`request_sponsors()`, tied to
the request object, as `api.auth.token_user` does). `sponsor_username(post)`
reads that map, and looks up (once) only a post it does not hold, as on the
permalink page; outside a request it queries as before.

The label is drawn by the badge fragment `post/badges/_sponsored.html`, which
belongs to the pacing card (M0N-133). It reads `sponsored_by(post)`, a template
global (`app/main/sponsor_hooks.py`) that calls `sponsor_username(post)`, so the
label comes from `post.sponsor_offer_id` and from nothing the creator writes.
That function and its argument are the ones this card defines. A page that draws
many posts can pass the page's `sponsor_usernames(posts)` to `post_view` instead
of paying one query for each sponsored post.

Two seams belong to other cards and are not edited here. **M0N-119** owns the
edit page (`/post/<id>/edit`), its Edit link and `PUT /api/posts/<id>`; on
`main` today the page is a 501 stub and no `PUT /api/posts/<id>` exists. The
sponsored 409 lives in the **`edit_post` service** (`posts_ext.edits`), not in
a route, so M0N-119's web page and its API **must call `edit_post`** and let its
`PostExtError` through; a route that wrote the post itself would skip the 409.
M0N-119 must also hide the Edit link of a sponsored post: its
`edit_refusal(post)` needs one more case, `post.sponsor_offer_id is not None`
("A sponsored post cannot be edited.").

## Notices and audit rows

Notice kinds `offer_received` (creator), `offer_accepted`, `offer_declined`,
`offer_submitted` (brand; only once the post is with the brand),
`offer_changes_requested` (creator), `offer_returned` (creator, an admin
rejected the post), `offer_approved`, `offer_settled` (creator) and
`offer_expired` (both). They carry `{text, url, offer_id}`; the url is
`/offers` (the creator's offers inbox, see `docs/sponsored.md`) or `/brand` (the
brand's home page) and the post for `offer_approved`.

Audit actions `offer_sent`, `offer_accepted`, `offer_declined`,
`offer_expired`, `offer_submitted` (`in_review` says whether it went to an
admin), `offer_changes_requested`, `offer_approved`, `offer_review_passed`,
`offer_review_rejected` and `offer_settled` (`rate_cents`, `fee_cents`).
