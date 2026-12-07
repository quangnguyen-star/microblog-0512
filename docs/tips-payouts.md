# Tips, refunds, payouts and earnings (M0N-130)

Code: `app/creator/tips.py`, `refunds.py`, `payouts.py`, `earnings.py` and
`app/api/earnings.py`. Tests: `test_tips_payouts.py`. It sits on the payments
core (`docs/payments.md`): every cent below is a ledger row, and nothing here
edits or deletes one.

## Tips

`POST /api/posts/<id>/tips` (bearer token) takes `{amount, card_token, note?,
idempotency_key}` and an `Idempotency-Key` header may carry the key instead.

- `amount` is whole dollars from 1 to 200 as a JSON integer (the presets 1, 3,
  5 and 10 are part of that range). A string, a float or `true` is a 400.
- `note` is optional, at most 140 characters after runs of white space are
  collapsed; a control character is a 400.
- `card_token` must be one of the tipper's own cards (404 otherwise, 400 when
  missing).
- A tip on your own post is a 403, on a post you may not read a 404, and on a
  post whose author does not have Creator mode on a 409. A post whose author
  and the tipper block each other, whichever of them made the block, is a 404
  too (`app.messaging.service.is_blocked_either_way`), answered before a slot
  is taken and before any charge.
- At most 20 tips per tipper per UTC day, counted in the usage counter scope
  `tip`; the 21st is a 429 with `Retry-After` (seconds to UTC midnight). The
  slot is taken after every plain refusal (a bad amount, note or key, a post
  that is not found or not tippable, a card that is not the tipper's) and
  never for a repeat of a key that already went through. **Once it is taken it
  is spent**: a declined card, a provider error or any other exception after
  that point does not give it back, so a script cannot test card after card
  for free. The decline test card `4000 0000 0000 0002` is refused when it is
  added (402, nothing created), so a tip can only be declined when the card
  is removed after it was looked up; that tip is a 402, uses a slot, keeps its
  `declined` payment row and writes no ledger row, no tip and no notice.
- The payment key is **required**: the `Idempotency-Key` header, or
  `idempotency_key` in the body when the header is absent. A missing, blank,
  over 48 characters or malformed key (letters, digits and `._:-` only, so no
  NUL) is a 400 and charges nothing, so a double click is never two charges;
  a client that wants a second identical tip sends a new key. The provider
  payment and the ledger group are both `tip:<tipper id>:<key>`. The same key
  again answers 200 with the first tip and charges nothing; the same key with
  another amount, card or post is a 409. A new tip is a 201.
- The charge posts the four rows of `ledger.post_charge` (external -A, creator
  +A, creator -F, platform +F with F = 10% rounded half up), creates the `tip`
  row, calls `record_event('tip', creator_id, post_id=..., actor_id=...)` and
  tells the creator with a `payment_tip_received` notice that carries no name
  and no amount, all in one commit. The event is recorded in a savepoint: if
  `record_event` raises, what it staged is dropped, only the exception class
  is logged, and the tip still lands.
- A post shows only how many tips it has, never an amount, and no post JSON
  gains a key (the key sets are pinned). `GET /api/posts/<id>/tips` (bearer
  token) answers `{tip_count}`: the paid tips only, a refunded one not
  counted; a hidden post, a post the viewer may not read or an unknown or
  oversize id is a 404. `tips.tip_count(post_id)` and the batched
  `tips.tip_counts(post_ids)` (post id to count, 0 for none) are the functions
  behind it, for a page that shows many posts. The tip response carries the
  tipper's own amount and `tip_count`.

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

`GET /api/me/earnings` and `GET /api/me/earnings.csv` are for creators
(`creator_required`: a user without Creator mode, an admin included, gets a
403, so a brand's top-up balance is never shown there). They read the ledger
only (`app/creator/earnings.py` explains the formulas):

- `earned` = the creator's `earning`, `fee` and `refund` rows; `paid out` =
  their `payout` rows.
- `pending` = the net earnings credited in the last 7 days, with the refunds
  of those same charges.
- `available` = `max(0, min(balance, earned - paid out) - pending)`. A brand
  top-up is in the balance but never in `earned`, so it cannot be paid out.
- `weeks` has one entry per ISO week (UTC) that has a row, with what was
  earned, refunded and paid out; the CSV has one row per week with the same
  numbers. The overview covers the last 52 weeks and the CSV the last 104,
  cut in SQL.
- Nothing reads the account's rows into Python. The totals (`earned`, `paid
  out`), the `pending` sum and the weekly figures are grouped sums in the
  database (by row type, and by ISO week and row type), so the cost does not
  grow with the account's history; `earned` and `paid out` always cover the
  whole history, whatever the weeks shown. `test_tips_payouts.py` checks the
  figures against the old per-row computation on a mixed ledger.
- `payments` lists the newest charges with the payment id to refund.

`GET /api/admin/ledger?user=<id>` (admin only) lists that user's account rows,
newest first, with `balance_cents` and `entries_sum_cents`, which are equal.
No route changes a row.

## The payouts job

`payouts` (`PAYOUTS_JOB_SECONDS`, 300) calls `app.creator.payouts:payouts_job`.
From Monday 06:00 UTC it handles the ISO week: every creator whose available
balance is at least 2,000 cents is paid all of it (under that they are skipped
until a later week). Only users with `earning` rows are candidates, so an
account that only holds a brand top-up is never looked at.

A run is bounded: at most 200 creators (`RUN_LIMIT`) and 300 seconds
(`RUN_SECONDS`) on an injectable monotonic clock (`payouts_job(now=None,
clock=time.monotonic, limit=200, seconds=300)`), checked before each creator,
and it then stops cleanly. A creator who was handled (paid, or found with
nothing available) gets a usage counter of their own for the week
(`payout_done`, bucket `week:<ISO week>`), written in the same commit as the
payout. The week itself is marked done (`payouts_week`) only when no
candidate is left unhandled, so the next tick continues with the creators not
reached, lowest id first, and pays nobody twice. A creator whose payout fails
is rolled back, logged by exception class, counted in `failed` and left
unmarked: the rest of the run goes on, and the next tick tries them again.
The payout key `payout:<user id>:<ISO week>` stops a second payment in a
week by any other route. Each payout takes the locks in the order of
`docs/payments.md` (`ledger.lock_for_payout`) and commits on its own. It
returns `{due, paid, paid_cents, skipped, failed, deferred}`; `deferred` is
the number of creators a bounded run left for the next tick.
