# Tips, refunds, payouts and earnings (M0N-130)

Code: `app/creator/tips.py`, `refunds.py`, `payouts.py`, `earnings.py` and
`app/api/earnings.py`. Tests: `test_tips_payouts.py`. It sits on the payments
core (`docs/payments.md`): every cent below is a ledger row, and nothing here
edits or deletes one.

## Tips

`POST /api/posts/<id>/tips` (bearer token) takes `{amount, card_token, note?,
key?}`.

- `amount` is whole dollars from 1 to 200 as a JSON integer (the presets 1, 3,
  5 and 10 are part of that range). A string, a float or `true` is a 400.
- `note` is optional, at most 140 characters after runs of white space are
  collapsed; a control character is a 400.
- `card_token` must be one of the tipper's own cards (404 otherwise, 400 when
  missing).
- A tip on your own post is a 403, on a post you may not read a 404, and on a
  post whose author does not have Creator mode on a 409.
- At most 20 tips per tipper per UTC day, counted in the usage counter scope
  `tip`; the 21st is a 429 with `Retry-After` (seconds to UTC midnight). A
  request that is refused for any other reason, and a repeat of a key that
  already went through, use no slot.
- The payment key is `key` in the body or the `Idempotency-Key` header (none
  means a fresh one). The provider payment and the ledger group are both
  `tip:<tipper id>:<key>`. The same key again answers 200 with the first tip
  and charges nothing; the same key with another amount, card or post is a 409.
  A new tip is a 201.
- The charge posts the four rows of `ledger.post_charge` (external -A, creator
  +A, creator -F, platform +F with F = 10% rounded half up), creates the `tip`
  row, calls `record_event('tip', creator_id, post_id=..., actor_id=...)` and
  tells the creator with a `payment_tip_received` notice that carries no name
  and no amount, all in one commit.
- A post shows only how many tips it has: `tips.tip_count(post_id)` and
  `tips.tip_counts(post_ids)` count the paid ones. The tip response carries the
  tipper's own amount and `tip_count`; no post JSON gains an amount.

## Refunds

`POST /api/payments/<id>/refund` refunds the whole payment `<id>` (the
`payment_id` of a tip, also in the creator's notice and the earnings payload).

- The creator who earned it may refund a tip, or the last subscription charge
  (`initial`, `renewal` or `change`) its payer made to them, within 14 days of
  the charge; after that, or for an earlier subscription charge, it is a 409.
- An admin may refund any tip or subscription charge at any time.
- Anyone else gets a 404, the same answer as for an id that does not exist.
  A top-up, a payout, a refund or a declined payment is a 409 for an admin.
- A second refund of one payment is a 409. The key is fixed, `refund:<payment
  id>`.
- The refund follows the call order of `docs/payments.md` and posts the
  reversal as new rows: external +A, creator -(A - fee), platform -fee. The tip
  becomes `refunded` and stops counting, the payer gets a `payment_refunded`
  notice, and the refund is audited. A creator who was already paid out is left
  with a negative balance, which the next payout nets.

## Earnings

`GET /api/me/earnings` and `GET /api/me/earnings.csv` read the ledger only
(`app/creator/earnings.py` explains the formulas):

- `earned` = the creator's `earning`, `fee` and `refund` rows; `paid out` =
  their `payout` rows.
- `pending` = the net earnings credited in the last 7 days, with the refunds
  of those same charges.
- `available` = `max(0, min(balance, earned - paid out) - pending)`. A brand
  top-up is in the balance but never in `earned`, so it cannot be paid out.
- `weeks` has one entry per ISO week (UTC) with what was earned, refunded and
  paid out; the CSV has one row per week with the same numbers.
- `payments` lists the newest charges with the payment id to refund.

`GET /api/admin/ledger?user=<id>` (admin only) lists that user's account rows,
newest first, with `balance_cents` and `entries_sum_cents`, which are equal.
No route changes a row.

## The payouts job

`payouts` (`PAYOUTS_JOB_SECONDS`, 300) calls `app.creator.payouts:payouts_job`.
From Monday 06:00 UTC it handles the ISO week once: every creator whose
available balance is at least 2,000 cents is paid all of it (under that they
are skipped until a later week). The week is marked done in a usage counter
(`payouts_week`) only when no creator failed, so a failed run is repeated;
the payout key `payout:<user id>:<ISO week>` stops a second payment in a
week. Each payout takes the locks in the order of `docs/payments.md`
(`ledger.lock_for_payout`) and commits on its own. It returns
`{due, paid, paid_cents, skipped, failed}`.
