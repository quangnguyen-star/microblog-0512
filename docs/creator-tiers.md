# Creator mode and tiers

A creator turns on Creator mode, then offers up to three subscription tiers. The services are in `app/creator/profile.py`, `app/creator/tiers.py` and `app/creator/helper.py`; the API is in `app/api/creator.py`. Every route takes the bearer token and answers errors as `{"error": <status text>, "message": <text>}`.

## Creator mode

`GET /api/me/creator` answers `{"is_creator": bool, "terms_at": <ISO time or null>}`.

`PUT /api/me/creator` takes `{"is_creator": bool, "accept_terms": bool}`; either key may be left out, and a body with neither is a 400. Turning the mode on while the terms were never accepted, in this call or before, is a 400 and changes nothing. `accept_terms: true` stores the moment in `user.creator_terms_at` once and keeps the first moment on a second acceptance. Turning the mode off keeps `creator_terms_at`, so turning it back on needs no second acceptance, and leaves tiers and subscriptions as they are. A value that is not `true` or `false` is a 400.

The tier routes below need Creator mode (`creator_required`): a user without it gets the JSON 403.

## Tiers

| Route | What it does |
| --- | --- |
| `GET /api/me/tiers` | `{"items": [tier, ...], "max_tiers": 3}`, in the order they were set up. |
| `POST /api/me/tiers` | Creates a tier (201, the tier). A fourth tier is a 409, and so is a name another of the creator's tiers has (capitals and the blanks around and between words do not count). |
| `PUT /api/me/tiers/<id>` | Changes the fields named in the body and leaves the rest. A key that is not a tier field is a 400 that names it; `name: null` and `perks: null` are 400s. |
| `DELETE /api/me/tiers/<id>` | 204. A tier that a subscription (of any status) or a post points at is a 409. |

A tier is `{"id", "name", "description", "price", "price_cents", "pending_price", "pending_price_cents", "pending_from", "perks", "position"}`. The body of a create or an edit takes `name` (1 to 30 characters, on one line), `description` (up to 500 characters, or null), `price` (a whole number of dollars from 1 to 100, sent as a JSON integer: a float is a 400 even with no fraction, so `5.0` and `1e2` are refused like `5.5`, and so are a string and a boolean) and `perks` (a list of keys from `app.creator.tiers.PERKS`: `subscriber_posts`, `badge`, `dms_open`; stored once each, in that order). Text in `name`, `description` and the helper's notes is refused with a 400, not cleaned, when it holds a control character (Unicode category Cc, NUL included), a bidirectional override or isolate (U+202A to U+202E, U+2066 to U+2069) or a lone surrogate; only a description (and a note) may hold a newline or a tab, and a name may not. `price_cents` is `price * 100`. An id that is not the creator's, or does not exist, or is out of the integer range, is a 404.

### A price change is pending

While a live subscription (any status but `cancelled`) is on the tier, a price edit never changes `price_cents`. It is stored as `pending_price_cents` with `pending_from` set to the moment of the edit. The renewal job applies it: a renewal charged at or after `pending_from` pays the pending price and then makes it the tier's price, so a change takes effect at each subscriber's next renewal and not before. A second edit replaces the pending price (and `pending_from`); saving the same pending price again keeps `pending_from`; editing back to the current price clears both columns.

With no live subscription on the tier there is nobody to wait for: the edit sets `price_cents` at once and clears any pending price, so a typo fixed before the first subscriber takes effect. The check and the write are made under the tier's row lock (`get_tier(..., lock=True)`); the subscriptions card should take the same lock when it creates a subscription.

`app.creator.tiers.price_for_new_subscriber(tier, now)` is the price in cents for someone who subscribes at `now`: the pending price when one is set and `pending_from <= now`, else `price_cents`. **The subscriptions card must charge a NEW subscriber that price** and record it on the subscription. An existing subscriber keeps the price they have until their next renewal at or after `pending_from`, which is the renewals card's rule above.

## The writing helper

`POST /api/me/tiers/help` takes `{"perks": [...], "bullets": [...]}` and answers `{"name", "description"}` for the creator to edit. It sends Gemini (feature `tier_helper`, prompt version `p1`) the perks and at most 5 notes of up to 200 characters, never a price, and keeps only the name (cut to 30 characters) and the description (cut to 500) of the answer. It never changes a tier. Naming no perk and no note is a 400. A creator may ask 5 times an hour and 20 times a day (UTC, counted in `usage` under the scope `tier_helper`); the next request is a 429 with a `Retry-After` header holding the seconds until that hour or day rolls over. A request that is a 400, or a 503 for a missing key, counts toward neither. Without a Gemini key, on a failed call, or when the answer is not an object with a text `name` and a text `description` without a link, an amount of money (`$`, `EUR`, `USD`, "dollars") or a promise about money ("guarantee", "refund", "money-back") (after the one repair call of `gemini.generate_json`), it is a 503 with the message `Writing help unavailable`; tiers still save by hand. An answer takes 30 to 50 seconds, so a screen that calls it needs a working state. No database transaction or pooled connection is held while Gemini answers.
