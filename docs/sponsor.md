# Brands, campaigns and the creator marketplace (M0N-131)

A user applies to run campaigns as a brand and an admin approves them; an
approved brand tops up a balance, writes campaigns and launches them, which
reserves the budget; a creator opts in to the marketplace with a rate and
topics. Code: `app/sponsor/` (`brands.py`, `budget.py`, `campaigns.py`,
`market.py`, `topics.py`, `text.py`, `rules.py`) and `app/api/sponsor_brand.py`.
Tests: `test_sponsor_campaigns.py`. Offers, settlement and the
sponsored-post review are other cards and have their own files in the package.
Pacing, promoted posts and the campaign figures are described under "Pacing and
promoted posts" below (`pacing.py`, `promote.py`, `stats.py`,
`app/api/sponsor_stats.py`; tests in `test_sponsor_pacing.py`).

Money is integer cents everywhere. Nothing in the package commits: the API
views do, so a service call and the money it moves stand or fall together.
Every route needs the bearer token (401 without), the brand routes need an
admin-approved brand (403 otherwise) and the admin routes an admin (403).
Every error is `{"error": "<status text>", "message": "..."}`. An id that is
zero, negative or beyond the database range is a 404, like one that does not
exist, and so is another brand's campaign.

## Routes

| Route | Who | Answer |
| --- | --- | --- |
| `POST /api/brand/apply` `{brand_name}` | any user | 200 brand |
| `POST /api/admin/brands/<id>/approve`, `.../reject` | admin | 200 brand |
| `GET /api/brand` | any user | 200 brand and `balance_cents` |
| `POST /api/brand/topup` `{amount_cents, card_token}` | brand | 201 `{amount_cents, balance_cents}` |
| `GET`, `PUT /api/me/marketplace` `{enabled, rate_cents, topics}` | creator | 200 marketplace profile |
| `GET`, `PUT /api/me/topics` `{topics}` | any user | 200 `{topics, available}` |
| `GET /api/brand/creators?topic=...` | brand | 200 page of creators |
| `GET /api/brand/campaigns?status=...` | brand | 200 page of campaigns, newest first |
| `POST /api/brand/campaigns` | brand | 201 campaign, `Location` header |
| `GET`, `PUT`, `DELETE /api/brand/campaigns/<id>` | brand | 200 campaign, 200 campaign, 204 |
| `POST /api/brand/campaigns/<id>/launch`, `pause`, `resume`, `cancel` | brand | 200 campaign |

- A **brand** is `{id, username, brand_status, brand_name}`; `brand_status` is
  `none`, `pending`, `approved` or `rejected`. A user who is `none` or
  `rejected` may apply; a `pending` or `approved` one gets a 409, and only a
  `pending` application can be approved or rejected (409 naming the status
  otherwise).
- A **marketplace profile** is `{enabled, rate_cents, topics}`. A field a PUT
  leaves out keeps its value, opting in needs a rate, and a refused save
  changes nothing. A creator who is also the brand looking is not listed to
  themselves.
- A **creator** in the listing is `{id, username, rate_cents, topics}`, by
  username. `topic` may repeat or be comma-separated and matches a creator who
  carries any of them. A creator who blocked the brand, and one the brand
  blocked, are not listed. Pages take `page` and `per_page` (at most 100) and
  answer `{items, _meta, _links}` like every list in the API.
- A **campaign** is `{id, name, brief, topics, required_words, status,
  budget_cents, daily_cap_cents, starts_on, ends_on, reserved_cents,
  spent_cents, settled_cents, returned_cents, launched_at, paused_at,
  cancelled_at, completed_at, created_at}`. A PUT is applied to the draft as a
  whole: a field it leaves out keeps its value and the limits are checked on
  the result, so an edit cannot leave the daily cap above a lowered budget.

## Limits

Every limit is a 400 and writes nothing.

| Field | Limit |
| --- | --- |
| brand name | 1 to 80 characters |
| creator rate | 1,000 to 500,000 cents (10 to 5,000 USD), a whole number |
| creator topics | at most 5, from the fixed list of 20 in `rules.TOPICS` |
| campaign name | 1 to 80 characters; left out on create it is `Untitled campaign`, and `null` is a 400 |
| brief | 1 to 2,000 characters |
| topics | at most 5 from the list |
| required words | at most 10 different words (a word once, whatever its case) of 1 to 40 characters |
| total budget | 10,000 to 5,000,000 cents (100 to 50,000 USD) |
| daily cap | above 0 and no more than the budget |
| dates | `YYYY-MM-DD`, the end not before the start, at most 60 days apart, and the end not in the past |
| top-up | 100 to 5,000,000 cents, a whole number |
| list in a request | a topic or word list of more than 50 items (repeats counted) is refused before it is cleaned |

The end date is checked on create, on an edit that names it, and again on
launch (a draft that waited past its end date cannot be launched).

Text (names, briefs, words) goes through `text.clean_text`: it is stripped, and
anything that does not encode to UTF-8 (a lone surrogate), a control character
(category Cc, a NUL included) or a bidirectional override or isolate is a 400.
Only a brief keeps a newline (`\n`) and a tab; a carriage return is refused,
so send `\n`.

## The state table

A move the table does not allow is a 409 whose message names the current state
("This campaign is paused and cannot be launched.") and nothing changes.

| Action | From | To |
| --- | --- | --- |
| `launch` | draft | running |
| `pause` | running | paused |
| `resume` | paused | running |
| `cancel` | draft, running, paused | cancelled |
| complete (the pacing job; no route) | running, paused | completed |
| `PUT` (edit) | draft | draft |
| `DELETE` | draft | gone |

A draft holds no money, so cancelling or deleting one returns nothing; a
draft that was cancelled stays as a cancelled row, a deleted one is gone (its
audit row stays). A campaign that was launched can no longer be edited or
deleted (409). Every move locks the campaign row first and the ledger accounts
after, so two moves of one campaign are taken one after the other.

## Budget

A brand's money is its ledger account `user:<id>` (see `docs/payments.md`).

- **Top-up** charges the brand's own card (`cards.card_for`, 404 for any other)
  through the test-mode provider and posts external -T, brand +T. A declined
  charge is a 402 and writes nothing.
- **Launch** reserves the whole budget once: brand -B, campaign +B, under the
  group key `campaign:<id>:launch`. `reserve` locks `campaign:<id>` and
  `user:<brand>` together with `ledger.lock_accounts`, in sorted order, before
  it reads the balance, which is the order `post_campaign_launch` takes them
  in. A balance that is short is a 409 that says by how much, and the campaign
  stays a draft.
- **Ending** (cancel, or complete by the pacing job) withdraws the offers still
  open (`sent`, `accepted`, `submitted`, `in_review`, `changes_requested`
  become `cancelled`), closes the admin reviews of those that waited for one
  (status `void`, so the queue holds nothing for an offer that ended) and
  returns what the campaign does not owe: campaign -U, brand +U, group key
  `campaign:<id>:return`, once.

### What the campaign has promised: `budget.committed_cents`

A creator's rate is a **commitment** from the moment the offer is sent
(contract decision 7), not from the moment it is approved. `remaining =
reserved - settled - committed offers - view spend`, and the ledger already
holds `reserved - settled - view spend` in `campaign:<id>`, so

    remaining = balance(campaign:<id>) - committed_cents(campaign)
    committed_cents = SUM(rate_cents) of
        every OPEN offer (sent, accepted, submitted, in_review,
                          changes_requested)
      + the offers in (approved, posted) with settled_at IS NULL

`budget.committed_cents(campaign, excluding=None)` is the one place that rule
is written (`models.OPEN_OFFER_STATES`, the one list of open statuses, which
also spells the condition of the partial unique index, and
`rules.COMMITTED_OFFER_STATUSES`). It
takes the campaign row, as the landed callers do, not its id; `excluding` is
an offer id to leave out. Everything that spends the campaign's account reads
it:

- sending an offer is a 409 when the rate is more than `remaining`;
- approving is a 409 when the rate is more than `remaining` with the offer
  being approved left out (`excluding=offer.id`), so a view charge that was
  let through cannot make an approval spend what another open offer was
  promised;
- `return_unspent` on ending gives back `balance - committed_cents`, never
  below 0. The open offers have been withdrawn first, so only what approved or
  posted offers that are not settled are owed stays;
- **M0N-133's pacing must use it too: a view charge is allowed only when
  `balance(campaign:<id>) - committed_cents(campaign)` is at least its price,
  so view spend never draws `campaign:<id>` below what is committed.**
  `pacing.remaining_cents` on that branch already reads the helper in that
  way, and nothing there needs to change.

**Settlement happens at approval.** When the brand approves, the post goes
live and the creator is paid in the same transaction (AC-3.7, see
`docs/sponsor-offers.md`): the offer goes from `submitted` straight to
`posted` with `settled_at` set, and **`approved` is never persisted**. That is
accepted: nothing is waiting between approval and payment, so the
approved-and-unsettled kind of commitment is empty at rest and exists only as a
guard for a row written by hand. What a creator was promised and is not yet
paid is therefore the open offers, and ending a campaign gives all of it back
(the offers are withdrawn).

The return of what is left is its own posting under its own key:
`campaign:<id>:return` is written once, and writing it again with another
amount is a 409 `key_in_use`.

### The top-up key

A top-up must carry an idempotency key: the `Idempotency-Key` header, or an
`idempotency_key` in the body when there is no header. Without one, or with a
blank one, one longer than 48 characters, or one with a character other than a
letter, a digit or `._:-` (a NUL included), it is a 400 and nothing is charged.
The same key with the same amount and card charges once and answers the same
way, and writes one `brand_topup` audit row (only the request that posted the
charge writes it, so two requests of one key at the same moment still leave
one). A client that wants a second identical top-up sends a new key; a key
reused for another amount or card is a 409.

### Cross-card note: a top-up is not an earning

A top-up credits `user:<id>`, the same account a creator's earnings and
payouts use (a creator can also be an approved brand: one user, one account).
The balance of that account is therefore not a creator's earnings. The payout
availability check (S4, M0N-130) must count only `earning`-type rows (with the
`fee` rows that net them, as the 7-day figure does), never a top-up, or a
brand's own money could be paid out as earnings.

## Notices and audit actions

| Notice kind | When | Link |
| --- | --- | --- |
| `brand_approved`, `brand_rejected` | an admin decides the application | `/brand` |
| `brand_campaign_ended` | a campaign is cancelled or completed | `/brand` |

`/brand` is the brand dashboard, which is still the 501 page; the link stays so
that it works the day the page does.

| Audit action | Actor | Detail |
| --- | --- | --- |
| `brand_applied` | the user | `brand_name` |
| `brand_approved`, `brand_rejected` | the admin | `brand_name` |
| `brand_topup` | the brand | `amount_cents` |
| `brand_campaign_launched` | the brand | `budget_cents` |
| `brand_campaign_ended` | the brand for a cancel or a delete, none for a completion by the pacing job | `outcome` (`cancelled`, `completed` or `deleted`), `returned_cents` |

## Pacing and promoted posts (M0N-133)

A promoted view is a sponsored post shown to a user who follows one of the
campaign's topics. It costs 0.01 USD (`pacing.VIEW_CENTS`, 1 cent): campaign
`-c`, platform `+c` (`ledger.post_promoted_view`, group key
`promoted_view:<post>:<user>:<day>`), and one `promoted_view` row, UNIQUE per
post, user and day, so a user is charged once for a post a day and sees it
again free.

### Slots

Views are served only from 08:00 up to, not including, 22:00 UTC (14 hours).
Every campaign day has a `pacing_slot` row for each of those hours with the
allowance `floor(daily_cap / 14 * 1.2)` (worked in integers as `cap * 12 //
140`) and at least 1 cent, and one sentinel row with `hour = 24` and the daily
cap as its allowance. The hourly allowances add up to 1.2 times the daily cap
(more when the minimum applies: a cap of 1 to 11 cents would round to 0 and
never serve), so the sentinel is what keeps a day within its cap: a cap of 5
cents serves at most 5 views a day, one in each of 5 hours.

`pacing.serve(campaign_id, post, viewer, now=None)` takes the price from the
hour's slot and the sentinel with ONE conditional UPDATE (`spent + price <=
allowance` on each row). It needs both rows to take it (`rowcount == 2`);
otherwise it undoes the savepoint and nothing was taken. It also refuses a view
that would leave `campaign:<id>` holding less than the offers it owes
(`remaining = balance - committed offers` must be at least the price), so
views and settlements together never pass the budget. Answers: `'charged'`,
`'repeat'` (charged earlier today) or `None` (not served).

A repeat view is answered before anything is locked (`servable`, a plain read of
the campaign and the offer, then `charged_today`): it moves no money and must
not queue behind the viewers being charged. Only the charging path takes the
campaign row lock first and the ledger accounts after, as every offer step does,
and it reads `servable` again under the lock. `serve` does not record an
analytics event: the page's render hook already records the view of every post it
shows, the promoted one included, and nothing outside the money transaction
belongs in its savepoint.

The committed offers come from `budget.committed_cents(campaign)`, read in the
one place `pacing.remaining_cents`. That is the M0N-131 function, which M0N-132
has widened to every open offer (sent, accepted, submitted, in review or changes
requested) as well as the approved or posted ones not yet settled
(`m0n-97-campaign-money-seams`). It keeps its name and takes the campaign, so
`serve` and the stats read the wider sum with no change here; if it changes its
argument `remaining_cents` is the one call to adapt.

### The job

`sponsor_pacing` (`app.sponsor.pacing:sponsor_pacing_job(now=None)`, every 5
minutes) only does three things, for each running or paused campaign, in a
transaction of its own:

- creates today's missing slots of a running campaign inside its dates (a
  slot that exists is never touched, so a rerun cannot reset its spend);
- completes a campaign whose end date has passed or whose account is empty
  (`campaigns.complete`), which withdraws its open offers and returns what
  it does not owe (see "Budget");
- counts: `{slots_created, completed, returned_cents, skipped, failed,
  deferred}`. A campaign that fails is logged by exception class and left for
  the next run.

It never serves, so running it twice, or at the same moment as a request,
cannot overspend.

`sponsor_pacing_job(now=None, budget_seconds=300, clock=time.monotonic)` has a
wall-clock budget, as `digest_tick` does: it stops STARTING campaigns once
`budget_seconds` of `clock` are spent and reports the rest as `deferred`. It
goes through the campaigns least recently paced first (the ones it never looked
at, by id, then by the time it last did), so what one run defers comes first in
the next and a campaign with a high id is never starved of its completion and
its refund. The time of the last look is kept in the job's own state, one
`job_run` row per campaign named `sponsor_pacing:<campaign id>` whose
`last_finished_at` is the run's `now` (no migration; the row is dropped when the
campaign is completed). A campaign that failed or was skipped is noted too, so
one that always fails cannot keep the head of the list. A campaign that ended
another way (the brand cancelled it) never reaches the job's completion, so at
the start of every run, before the budget is looked at, `drop_stale_notes`
deletes the `sponsor_pacing:<id>` row of every campaign that is not running or
paused; it commits on its own, logs a failure by the exception's class alone
and never stops the run. No other `job_run` row is touched.

### Which posts are promoted

`promote.page_items(viewer, post_ids, now=None)` picks the items of one page of
the home timeline (`/` and `/index`, on a GET; not `/explore`): at most one
for every 10 posts on the page (`len // 10`, so a page of 9 has none) and none
outside the serving hours. A post is a candidate when its offer is `posted`, its
campaign is `running` and in its dates, the campaign carries a topic the viewer
follows (`user_topic`), the post is visible, and neither the brand nor the
creator blocked the viewer or is blocked by them. The post must also pass
`feed_filter(viewer, strict=True, mutes=True, blocks=True)`, the filter of the
timelines, so a creator, a word or a tag the viewer muted keeps it out and is
never charged, and a brand the viewer muted is skipped as well. The viewer's own
posts, the posts of their own campaigns and the posts already on the page are
skipped.

The candidates come in this order: a post the viewer has not been charged for
today before one they have, then the campaign that has used the smaller share of
today's cap (`spent / allowance` of its day sentinel slot; a campaign without
today's slots counts as full), then `viewer_hash(post id, viewer id)`, a fixed
integer mix that differs from one viewer to the next, then the newest.

Each served item is committed at once, and the commit does not expire the
page's posts (a plain commit would have the template reload each post and
author left to show, a query apiece). `page_items` never raises: the candidates
are chosen in one savepoint and each candidate is served in one of its own, and
a failure in either, or in the commit, is logged by the exception's class
alone and ends the choosing, so the page shows the items chosen before it, or
none, and renders as usual. A savepoint cannot be committed alone, so the commit
takes whatever else the session has staged: that is why the items are chosen
before the page renders, not while it does (below).

The page is served in two steps, both in `app/main/sponsor_hooks.py`. Flask's
`before_render_template` signal runs `choose_promoted_items` for `index.html` on
a GET of `main.index` for a signed-in user, after the view and before a single
post is rendered: it calls `page_items`, keeps the result on `g.promoted_page`
and adds the promoted posts to the context's `bookmarked_ids` (the view only
looked up the posts of the page; that lookup runs in a savepoint, and a failure
of it is logged by the exception's class alone and leaves the promoted posts
shown without their bookmark state). The route and `index.html` are untouched. At
that point the home view has staged nothing (`before_request` committed
`last_seen`), and what the render stages after it, such as analytics events, is
never committed by this code. Then `promoted_after(post, posts)` (used by
`_promoted_item.html`, which `index.html` includes after every post) only reads
`g.promoted_page` and answers the item that follows the 10th, 20th, ... post; it
never touches the session. `sponsored_by(post)` answers the brand of a
sponsored post. `post/badges/_sponsored.html` shows "Sponsored by @brand" (testid
`sponsored-label-<post id>`, the name escaped) on every post that has a
`sponsor_offer_id`, and a promoted item is wrapped in `promoted-item-<post id>`.

### The campaign figures

`GET /api/brand/campaigns/<id>/stats` (the brand that owns the campaign; another
brand's campaign and an id out of range are a 404):

```
{"campaign_id": 7, "status": "running", "budget_cents": 20000,
 "daily_cap_cents": 5000, "spent_cents": 3, "remaining_cents": 18997,
 "views": 3, "clicks": 1, "cost_per_click_cents": 3,
 "spend_by_day": [{"day": "2026-12-07", "spent_cents": 3, "views": 3}]}
```

`spend_by_day` lists the days that had a view, oldest first. It is read from the
ledger (the `promoted_view` debits of `campaign:<id>`, grouped by the day they
were written, which is the day of the view), not from the `promoted_view` rows,
which are deleted with their post; the ledger never changes. `clicks` counts ALL
the `link_click` analytics events on the posts of the campaign's offers, whoever
clicked and however they got to the post, not only the clicks that followed a
promoted view. `cost_per_click_cents` is the spend on views (`spent_cents`)
divided by `clicks`, rounded half up to whole cents (so a click that cost less
than half a cent reads 0), and `null` while there is no click. `remaining_cents`
is what `campaign:<id>` holds less the offers it owes, so it is 0 for a draft
(nothing reserved) and for a campaign that ended (what was left went back to the
brand).
