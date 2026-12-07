# Subscriptions

A user subscribes to one tier of a creator and is charged every 30 days. The service is `app/creator/subscriptions.py`, the renewals job is `app/creator/jobs.py` (`renewals_job(now=None) -> dict`, registered as `renewals`, `RENEWALS_JOB_SECONDS`, 3600 when unset) and the API is `app/api/subscriptions.py`. Every route takes the bearer token and answers errors as `{"error": <status text>, "message": <text>}`. Money moves through `app/payments` (see `docs/payments.md`); tiers are described in `docs/creator-tiers.md`.

## States

`subscription.status` is `active`, `past_due` or `cancelled`. `cancel_at_period_end` is a flag of its own (an active subscription that ends with the period). A user has at most one live (not cancelled) subscription per creator: a second one is a 409, checked first and backed by the partial unique index. `past_due` keeps access until the subscription is cancelled; `cancel_at_period_end` keeps it until the period ends.

## Routes

| Route | What it does |
| --- | --- |
| `POST /api/subscriptions` | `{creator_id, tier_id, card_token}`. Charges the price a new subscriber pays (`tiers.price_for_new_subscriber`, so a pending price already applies) as kind `initial`, creates the subscription, its first paid period and the ledger rows in one transaction, tells the creator (`sub_new`), audits `sub_created` and calls `analytics.events.record_event('subscriber_new', creator_id, actor_id=..., occurred_at=...)`. 201 with the subscription. A declined card is a 402 and creates nothing; a live subscription to the creator is a 409. The key of the charge is `initial:<subscriber>:<creator>:<n>`, `n` being the number of subscriptions the pair has had before (cancelled ones included): a subscribe repeated after a crash replays the charge, and one after a cancel is a new charge. |
| `GET /api/subscriptions` | The caller's own subscriptions, newest first, paged, optionally `?status=active\|past_due\|cancelled`. |
| `GET /api/subscriptions/<id>` | One of the caller's subscriptions. |
| `PUT /api/subscriptions/<id>` | `{tier_id}` and optionally `{card_token}`, and an optional `Idempotency-Key` header (1 to 32 characters, no NUL, else 400). Change tier. |
| `DELETE /api/subscriptions/<id>` | Cancel. Answers 200 with the subscription. |
| `POST /api/subscriptions/<id>/retry` | `{card_token}`. Pay an overdue period with a new card. A repeat of a retry that worked is a 200 with the subscription and charges nothing. |

A subscription is `{id, creator: {id, username}, tier: {id, name}, pending_tier, status, cancel_at_period_end, price, price_cents, current_period_start, current_period_end, grace_until, cancelled_at, card_last4, created_at, _links}`. A card is named by its token (from `POST /api/payments/cards`) in a request and shows as `card_last4` in an answer; no answer carries a token. The card must be the caller's own: another user's token is a 404. An id that is not a positive integer below 2**63, another user's subscription and one that does not exist are all a 404. The creator must be in Creator mode and not in a block with the subscriber (a 404 otherwise); subscribing to yourself is a 400.

## Changing tier

Only an active subscription that is not ending can change tier (a past due, ending or ended one is a 409). The new tier must be one of the same creator.

- A tier that costs at least what the subscriber pays now applies at once. The difference is prorated for the rest of the period, **rounded half up to the cent**, in integer arithmetic (`prorated`), charged as kind `change` to the card on file (or to `card_token`, which then becomes the card on file, also when the difference rounds to nothing) and posted to the ledger. A difference that rounds to nothing changes the tier without a charge. A declined card is a 402 and changes nothing.
- A cheaper tier is stored as `pending_tier_id` (`pending_tier` in the answer) and applies at the next renewal, with no refund. It is paid with the card on file at the renewal, so a `card_token` sent with a downgrade is a 400 and changes nothing (it would otherwise be dropped silently). The same goes for a `card_token` sent when the current tier is chosen to drop a pending downgrade.
- The current tier again is a 409, unless a downgrade is pending, which it drops.
- A tier that a subscription is moving down to cannot be deleted (409); the tier routes of S1 refuse it as they refuse a tier with subscribers.

The key of a change charge is `change:<subscription>:<from tier>:<to tier>:<start of the current period, epoch seconds>:<Idempotency-Key header, or auto>`. The same request repeated (same tiers, same period, same header) is the same charge and replays; a different change in the period is another key. Without a header the key ends in `auto`, so the same change repeated in a period is a replay too: a client that means a second charge for the same two tiers in one period (it needs the price of a tier to have risen in between) must send a header. The prorated amount depends on the clock: a repeat that computes another amount under the same key is a 409 `key_in_use`, never a second charge. With the test-mode provider the `payment` row is written in the same transaction as the change, so a crash rolls everything back and the repeat starts again; a real provider would need the prorated amount pinned (stored on the change) before the first `provider.charge`, so that every repeat charges the same cents. The whole change is one transaction: a failure leaves no payment behind.

## Cancelling

`DELETE` sets `cancel_at_period_end`: access runs to the end of the paid period, the creator gets a `sub_cancelled` notice and an audit row, and the renewals job then ends the subscription without charging (the subscriber gets `sub_ended`). A past due subscription has no paid time left, so it ends at once. Cancelling one that is already ending or over is a 409.

## The renewals job

For each subscription the clock makes due, the one that has waited longest first, each in its own transaction (every charge queues on the `external` and `platform` ledger rows until it commits):

1. **Active, period over.** The next period is added as an unpaid `subscription_period` row. UNIQUE (subscription, period_start) is the once-only guard, and the amount is fixed on that row: the price of the tier the subscriber will be on (a pending tier from a downgrade; a pending price of the tier once its `pending_from` has come). The price is the one in force when the period fell due (the end of the paid period), not when the job got to it, so a price edit made after that is not applied back in time. If the pending tier is gone (its row was removed, which `delete_tier` refuses while a subscription points at it), the subscriber stays on the current tier, gets a `sub_cancelled` notice that says so and the audit trail gets `sub_tier_changed` with `applies` `kept` and reason `tier_removed`. The row is charged as kind `renewal` to the card on file. Paid: the subscription moves into the period, takes the pending tier and price, and a pending price becomes the tier's price. A period row that is already paid is never charged again.
2. **Declined.** The subscription is `past_due` with `grace_until` = the end of the paid period + 3 days, the subscriber gets `sub_past_due` and the audit trail `sub_past_due`.
3. **Past due.** About once an hour (an attempt less than 55 minutes old is not repeated, so a run a little early still counts) the overdue period is tried again with the card on file. Paid: active again, `grace_until` cleared. Once `grace_until` has passed the subscription is cancelled without another attempt; both sides get `sub_ended` and the audit trail `sub_cancelled` with reason `unpaid`.
4. **Active, ending.** `cancel_at_period_end` and the period is over: cancelled.

Every attempt has its own idempotency key, `renewal:<subscription>:<period start, epoch seconds>:<payment method id>:<attempt number>`, so an attempt repeated after a crash replays its first result, while a new card or a later attempt is never a replay (a key made of the subscription and period alone would replay the declined first attempt as declined, and be a 409 with a new card). The ledger group of a charge uses the same key. A new period begins where the paid one ended, so a late payment shortens the period it pays for rather than moving the dates.

Order: `due_page` sorts by when a subscription became due, the end of its period for an active one and the time of its latest attempt for a past due one, then by id, and pages with a keyset on (due time, id). A past due subscription tried less than 55 minutes ago is left out in SQL (unless its grace period has passed, then it is ended), so rows a run would only skip do not spend its 240 seconds, and a run that stops at its limit leaves the subscriptions it did not reach first in the next. One that was just tried goes to the back.

`renewals_job` returns `{renewed, past_due, retried, recovered, ended, failed}`. A run is safe to repeat and to run from two processes: the subscription row is locked and looked at again, and only an unpaid period is charged. A subscription that raises is counted in `failed`, logged by exception class name, and left for the next run. One run stops starting subscriptions after 240 seconds.

## Retrying with a new card

`POST /api/subscriptions/<id>/retry {card_token}` pays the overdue period (the amount fixed when it was added) with the named card, which becomes the card on file. In time (before `grace_until`) the subscription is active again; a declined card is a 402 and leaves it past due, with the attempt counted. A subscription that is not past due, or whose grace period has passed, is a 409, with one exception: a repeat of a retry that worked (the subscription is active and its latest paid period was paid with the card named) is a replay, a 200 with the subscription and no charge.

## Notices and audit rows

Notices: `sub_new` (creator), `sub_cancelled` (creator; the subscriber too when a pending downgrade is dropped because its tier is gone, no other registered kind says that), `sub_past_due` (subscriber), `sub_ended` (subscriber, and the creator when it was not paid). Audit: `sub_created`, `sub_tier_changed` (`applies` is `now`, `renewal` or `kept`), `sub_cancelled` (reason `requested` or `unpaid`), `sub_past_due`. Notice text is plain English stored as data; error messages are lazy and only turned into text inside a request, so the service and the job run without one.

## Known limits

- **Renewals keep charging after the creator leaves Creator mode or blocks the subscriber.** The job does not look at either: turning Creator mode off leaves tiers and subscriptions as they are (see `docs/creator-tiers.md`), and a block made after subscribing does not end the subscription. Whether it should is open for the coordinator to decide.
- **A subscription whose processing raises on every run is not escalated.** The job logs it by exception class name and leaves it for the next run, counted in `failed`. Moving it to `past_due` after three failed runs needs an error counter that survives a rolled back transaction, and neither `subscription` nor `subscription_period` has a column for it (adding one is a migration). Until there is one, someone has to read the log; the failing row sorts by its unchanged due time, so it stays at the front of each run.
- **A pending downgrade is protected by `delete_tier`, not by the foreign key.** `pending_tier_id` is `ON DELETE SET NULL`, so a tier that is removed by anything but `delete_tier` loses the downgrade without a trace, and the subscriber is charged the current tier. The renewal's notice only covers a pending id that points at a missing row.
- **A replay needs the same amount.** The initial and change keys are strict (see `docs/payments.md`): a retry after a crash that finds the tier priced differently, or a different prorated amount, is a 409 `key_in_use`.
