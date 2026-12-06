# Payments core (M0N-124)

The test-mode payment provider, the cards endpoint and the double-entry ledger
that the subscription, tip, refund, payout and campaign cards post their money
through. Code: `app/payments/` (`provider.py`, `ledger.py`, `cards.py`,
`errors.py`) and `app/api/payments.py`. Tests: `test_payments_core.py`.

Money is integer cents everywhere, never a float. Nothing in the package
commits: a provider call or a ledger group is written in the caller's
transaction, so it stands or falls with the rest of the money event.

## Cards

`POST /api/payments/cards` (bearer token) takes `{number, exp_month, exp_year,
cvc}` and answers 201 `{id, token, last4, created_at}`. The number is read once
by `provider.tokenize` and kept nowhere: the `payment_method` row holds the
provider token and the last four digits, and no log line or error message
carries a number. Expiry must not be in the past.

| Number | Result |
| --- | --- |
| `4242 4242 4242 4242` | added; charges succeed |
| `4000 0000 0000 0002` | 402, nothing is created |
| `4000 0000 0000 0341` | added; charges succeed except `renewal`, which is declined |
| any other | 400 |

Tokens say how their card behaves (`tok_ok_<24 hex>`, `tok_norenew_<24 hex>`),
so a charge needs no card table to decide. `cards.card_for(user, token)` is how
a service finds the user's own live card behind a token (404 for anything else).

**`provider.charge` takes any card by its token and never asks whose it is.**
A service that charges a token it got from a client MUST resolve it with
`cards.card_for(user, token)` first and charge `card.token`; skipping that lets
anyone who learns a token charge somebody else's card.

## Provider calls

- `charge(token, cents, idem_key, kind)` with kind `initial`, `renewal` or
  `change` (`tip` and `topup` are accepted too) returns
  `ChargeResult(status, provider_ref)`; status is `succeeded` or `declined`
  (a declined result has no `provider_ref`). A declined charge is a result, not
  an error. An unknown token is a 404. Resolve the token with
  `cards.card_for(user, token)` first (see Cards).
- `refund(provider_ref, cents, idem_key)` adds to the charge's `refunded_cents`
  and marks it `refunded` when it is all given back; more than is left is a 409.
  It locks the charge's `payment` row (`FOR UPDATE`) before anything else.
- `payout(user, cents, idem_key)` always pays in test mode. It does not check
  that the creator has the money (see Locks and commits).
- Each call is one `payment` row with a UNIQUE `idem_key` (`kind` is the charge
  kind, `refund` or `payout`). `provider.payment_for(idem_key)` finds the row to
  link from a subscription period or a tip. `payment.error` is a short code
  (`card_declined`, `card_removed`), never a message.
- A key repeated for the SAME request returns the first result and does
  nothing. A key repeated for a different one is a 409 (`key_in_use`) and
  writes nothing: the amount, the kind or the card of a charge differs, the
  amount, the charge or the user of a refund, the amount or the user of a
  payout, or the key holds another kind of operation. A charge's repeat names
  its token, so an unknown token is a 404 even on a repeat.
- A refund's `provider_ref` is `re_` plus twenty hex digits, the first ten of
  which are a tag of the charge's ref (`provider.ref_tag`): the `payment` table
  has no column linking a refund to its charge, and this is how a repeat naming
  another charge is told apart.
- A key (`idem_key` here, group key or row `idem_key` in the ledger) containing
  a NUL character is a `ValueError`, like one that is blank or too long, so a
  client-supplied key never reaches the database and becomes a 500.

## Ledger

`ledger.post(group_key, rows)` writes one money event: rows with `account`,
`type`, signed `amount_cents`, and optionally `user_id`, `idem_key` (default
`<group_key>:<n>`), `provider_ref` and `related_id`. Accounts are `user:<id>`,
`campaign:<id>`, `platform` and `external`; `user_account(id)` and
`campaign_account(id)` take a positive real int only (a bool, float, None or
string is a `ValueError`). The group must sum to zero (`ValueError` otherwise,
nothing written). Posting a group key again with the same rows writes nothing
and returns the rows already there; posting it with different rows (an
amount, account, type, user, ref, related id, idem_key or row count) is a 409
`key_in_use` and writes nothing. An `idem_key` another group holds is a 409.
`balance_after` is computed. `balance(account)` reads a balance.

Each account has a `ledger_account` row, inserted if missing and locked with
SELECT ... FOR UPDATE in sorted account order, so balances are serialised per
account.

**Who may go below zero.** The rule keys on the row, not on the user. `external`
may end a group below zero (it is the world). A `user:<id>` account may be
taken below zero only by `refund` rows, whatever the user is: a creator who is
also an approved brand has one account `user:<id>`, and a campaign launch,
payout, top-up or any other kind of row must leave it at zero or more (a group
that raises an account already below zero is allowed, and a refund is the
exception for a former creator too). `platform` and `campaign:<id>` accounts
never go below zero. Anything else is a 409 `insufficient_funds` and nothing is
written. `LedgerEntry` refuses updates and deletes in the ORM; Core and raw SQL
bypass that, as they do for `AuditLog`.

One function per event, each returning the entries of its group (the fee is
10% rounded half up, `fee_for(cents)`):

| Function | Rows |
| --- | --- |
| `post_charge(key, creator_id, A, payer_id=None, ...)` | external -A (`charge`), creator +A (`earning`), creator -F (`fee`), platform +F (`fee`) |
| `post_refund(key, creator_id, r, refunded_before=None, payer_id=None, provider_ref=None, ...)` | external +r, creator -(r-f), platform -f (all `refund`); `f` is the fee share of the refund, so steps add up to the fee exactly (see Refunds) |
| `post_payout(key, creator_id, X, ...)` | creator -X, external +X (`payout`) |
| `post_topup(key, brand_id, T, ...)` | external -T, brand +T (`topup`) |
| `post_campaign_launch(key, brand_id, campaign_id, B, ...)` | brand -B, campaign +B (`campaign_launch`) |
| `post_promoted_view(key, campaign_id, c, ...)` | campaign -c, platform +c (`promoted_view`) |
| `post_settlement(key, campaign_id, creator_id, R, ...)` | campaign -R (`settlement`), creator +R (`earning`), creator -F, platform +F (`fee`) |
| `post_unspent_return(key, campaign_id, brand_id, U, ...)` | campaign -U, brand +U (`unspent_return`) |

A row that would move zero cents (a fee on a charge of 4 cents) is left out.
A creator's net earnings are the sum of their `earning` and `fee` rows, which
is what the 7-day available balance reads.

## Refunds: the one call order

The fee share `f` of a refund depends on how much of the charge was refunded
before it. `post_refund` reads that from the ledger: pass `provider_ref`, the
ref of the CHARGE (the one `post_charge` wrote on its rows, not the refund's
own ref), and it sums the `refund` rows on `external` that carry that ref. The
figure counts only the refunds written before the group when the group is
already there, so repeating a refund group later, after more refunds, writes
nothing. Because it comes from the ledger rather than from the `payment` row,
it is the same whether `post_refund` runs before or after `provider.refund`:
there is no figure to read at the wrong moment.

The correct sequence, in one transaction that the caller commits:

1. `provider.refund(charge_ref, cents, key)`: locks the charge's `payment` row
   and adds to `refunded_cents`.
2. `ledger.post_refund(group_key, creator_id, cents, payer_id=..., provider_ref=charge_ref)`.
3. Commit.

Never pass `Payment.refunded_cents` as `refunded_before`: read after step 1 it
includes this refund. If `refunded_before` is also given it must equal what the
ledger holds for that ref, else `ValueError` and nothing is written, so the
wrong figure fails loudly instead of posting a wrong fee share (the group would
still sum to zero). `refunded_before` alone, without a `provider_ref`, is for a
charge whose rows carry no ref; it then defaults to 0, which is right only for
the first refund. Reading the refund rows scans the `external` account (nothing
indexes `provider_ref`); refunds are rare.

## Locks and commits

Lock order, always: the charge's `payment` row first (what `provider.refund`
takes), then ledger accounts in sorted account order (what `post` takes).
Taking them the other way round can deadlock against a refund in the right
order.

- **Every event queues on `external` and/or `platform`.** Those rows are locked
  from the first posting until the caller commits, so every money event in the
  app waits behind an open transaction that has posted. A job that handles many
  items (the renewals) must commit once per subscription, never once for the
  whole run, or it blocks all other money for its duration.
- **Check after you lock.** A payout availability check (balance minus the last
  seven days of net earnings, at least 2,000 cents) must first
  `ledger.lock_account(ledger.user_account(creator_id))`, then read the balance
  and the window, then `provider.payout` and `ledger.post_payout`. A check made
  before the lock lets two requests both pass it and overdraw the account.
  `provider.payout` and `post_payout` do not check availability themselves, and
  a payout row cannot take a `user:` account below zero, so the second would
  be a 409 rather than silent.
- **Amounts are bounded technically, not by the business.** `MAX_CENTS` is
  10**12 cents, the room the 64-bit columns leave, enforced by `check_cents` so
  nothing can overflow. A tip or a top-up that a person types must be capped
  by its own service far below that.
