# Creator payments pages (M0N-143)

These are the pages a person uses to take and make payments on the site: turning on Creator mode and setting up tiers, subscribing to a creator, managing subscriptions, tipping a post, and a creator's Earnings. They sit on the services described in `creator-tiers.md`, `subscriptions.md`, `tips-payouts.md` and `payments.md`, and add no rules of their own: when a service refuses, the page shows the service's message.

Code: `app/main/creator_routes.py`, `subscription_routes.py`, `tip_routes.py`, `earnings_routes.py` and the helpers in `creator_web.py`; templates in `app/templates/creator/` and `post/actions/_tip.html`; the writing help script is `app/static/tiers.js`. Tests: `test_creator_web.py`.

## How the pages reach the services

A page is signed in with the session, so it cannot call `/api/...`, which takes a bearer token. The pages call the same service functions the API calls, through routes on the main blueprint. The one JSON route is `POST /creator/tiers/help`, which the writing help script calls. It has no form to carry a CSRF token, so the page puts one on each tier form (`data-csrf-token`) and the script sends it back as the `X-CSRFToken` header; a request without a good token is a 400 "The form has expired. Reload the page and try again." and calls nothing. Every form posts to the page's own route, which answers with a redirect: a refused form shows its message on the page it came from and never renders again, so a card number or a security code is never put back into a page.

A refusal that is a 404 is the error page. Any other refusal (a bad amount, a declined card, a tier cap, a daily tip cap) is a message above the page. When a form added a new card and the payment is then refused, the new card is rolled back too, so a declined card creates nothing. There are two exceptions. A tip counts its daily limit before the charge and saves the count at once, together with everything the request staged, so a card typed into a tip form that is then refused for the daily limit, or declined at the charge, stays on file. A retry of an overdue subscription saves the attempt before it answers "Your card was declined.", so a typed card that is declined at that charge (the test card 4000 0000 0000 0341) stays on file too.

A form that is sent twice, by a double click or by going Back and sending it again, never charges or creates anything twice, and the second answer says the work was already done instead of showing an error: "That tip was already sent.", "That tier was already added.", "You have no such tier. It may already have been deleted.", "That change was already made", "That subscription was already cancelled." and "That payment was already made". The forms that change something also disable their buttons once sent (`data-submit-once`), so a double click normally sends one request. Two copies that do reach the server together are settled the same way: the one that loses meets the result of the other, and when the work turns out to be done (a tip, or a retry that made the subscription active) its refusal is replaced by the same message. A tip that loses the race can still leave the card typed into it on file and use up one of the day's tips, because the daily limit is saved before the charge. A tier that is not the creator's, and one that no longer exists, are answered alike, so the answer does not say whether another creator has a tier with that number.

## Creator mode and tiers (`/creator`)

A person who has not turned Creator mode on sees the creator terms and a checkbox to accept them. Turning the mode on without accepting the terms is refused with the service's message. A person who accepted the terms once and turned the mode off sees the date they accepted and a single button to turn it back on.

With the mode on, the page lists up to three tiers and a form to add one while there is room. A tier has a name (up to 30 characters), a price in whole dollars from 1 to 100, a description of up to 500 characters and perks. The tier form carries every field each time. When a tier has a pending price, because subscribers are already on it, the price field starts with the pending price and a note says what the price is now and that the new one applies from each subscriber's next renewal. Saving the form without touching the price keeps the pending price.

"Help me write" asks the writing help for a name and a description. It sends the perks that are ticked and the optional notes, one per line, and fills in only the name and the description for the creator to edit; it never sets a price and saves nothing. Without a Gemini key, or when the answer is not usable, it shows "Writing help unavailable" and the tier can still be saved by hand. A creator can ask five times an hour and twenty times a day; past that the page shows the service's message. An answer can take up to a minute, so the button shows a working state, and `deployment/nginx/microblog` lets `/creator/tiers/help` and `/api/me/tiers/help` wait 130 seconds, as it does for the article planner.

## Subscribing (`/user/<username>/subscribe`)

A profile of a creator has a Subscribe link. The page lists the creator's tiers with the price a new subscriber pays today, the description and the perks, and a card to pay with. A person who already has a live subscription to the creator sees a link to manage it instead. A creator with no tiers shows a plain message, and a creator's own page links to Creator mode.

A card is chosen from the cards on file, or typed once into the new-card fields. When a number is typed, it is used instead of the chosen saved card. The number goes to the server in that one request, where the payments core checks it and keeps only a token and the last four digits. A declined card shows "Your card was declined." and creates no subscription, no payment and no card. A subscription is charged at once and again every 30 days. The form carries the price it showed for each tier. The payment checks it after the tier is locked, in the same transaction as the charge, so a price the creator changed since the page was drawn, even a moment before the charge, charges nothing and the page says what the price is now: a person only ever pays the price they saw. A form that carries no price is refused the same way.

A post limited to a tier shows "Subscribe to see this post" to everyone who is not subscribed to that tier or a dearer one, in every list and on its own page. Under it is a link to the subscribe page of its author with the tier already chosen.

## Your subscriptions (`/subscriptions`)

Each subscription is a block with the creator, the tier, the price and the card it pays with. There are four states:

- Active: renews on the date shown. A creator's other tiers can be chosen, each with the price a change to it is made at and what is charged now: a dearer tier starts now and the difference for the rest of the period is charged to the card on file (the amount shown can differ by a few cents from the charge, because it is worked out when the page is drawn); a cheaper tier starts at the next renewal, and the page says which tier is coming. The form carries the monthly price it showed, and a change whose tier costs something else by the time it is sent changes and charges nothing and says what the price is now. The subscription can be cancelled, which ends it at the end of the paid period.
- Ending (cancelled at the end of the period): access stays until the date shown and there are no controls.
- Past due: the last renewal was declined. The page shows the date by which it must be paid, a form to pay the overdue period with a new card or a saved one, and a cancel button, which ends the subscription at once.
- Cancelled: the date it ended and a link to subscribe again.

## Tips

The page of one post (`/post/<id>`) has the tip form for any post by a creator, except the viewer's own and a post the viewer cannot read. A tip can name the same posts the page of a post shows and no others: a hidden post (for anyone but an admin) and the announcement of an article that is not published are a 404, even to a form sent by hand. The amount is $1, $3, $5 or $10, or another whole number of dollars from 1 to 200. The note is optional, public and up to 140 characters. The form carries a payment key made fresh each time the page is drawn, so a double click or a reload of the answer is one charge. A viewer can tip up to 20 times a day.

A post shows a tip count and never an amount. In a list of posts the count shows with a link to the post's page, where the form is. A refunded tip is not counted. A locked post shows no count and no form.

## Earnings (`/earnings`)

Only a creator sees this page and its CSV; anyone else is sent to the Creator mode page. It shows what is pending, what is available and what has been paid out, the total earned, the date of the next payout and the smallest payout, then the weeks (Monday to Sunday, UTC) with the amount earned, refunded and paid out, and the newest charges. `/earnings.csv` downloads the weeks as a file. All the figures come from the ledger, so they match the API.

A charge has a Refund button for 14 days when the service would allow it: a tip, or the last subscription charge of that subscriber. An earlier subscription charge has no button. A refund is always the whole charge, and a refused refund shows the service's message. A refunded charge is marked as refunded. The CSV is sent with `Cache-Control: no-store`, since it holds a person's earnings.

## Cards, fees and payouts

Money is whole cents, and the payment provider is a test one. Three card numbers work; anything else is refused with "That card number is not accepted. Use one of the test cards." These are for testing only and are not shown on the pages.

| Card number | What happens |
| --- | --- |
| 4242 4242 4242 4242 | Added. Every charge works. |
| 4000 0000 0000 0002 | Refused when it is added, with "Your card was declined." Nothing is created. |
| 4000 0000 0000 0341 | Added. Every charge works except a renewal, which is declined, so the subscription becomes past due. |

Use any expiry date that is not in the past and a security code of three or four digits.

The platform keeps 10% of every tip and every subscription charge, rounded half up to the cent, and the creator earns the rest. Money from a charge is pending for 7 days and is then available. Payouts are made once a week, from Monday 06:00 UTC, to every creator who has at least $20.00 available, and what is paid out is the whole of what is available. A refund takes back the creator's share and the platform's fee, so a creator who was already paid out can have a negative balance that the next payout takes into account.

## Test ids

Every id in a test id is the id of the record: `subscription-<id>`, `subscription-status-<id>`, `tier-<id>`, `tier-pending-<id>`, `tip-count-<post id>`, `tip-form-<post id>`, `earnings-payment-<payment id>`, `refund-<payment id>` and `earnings-week-<week label>`. Nothing is numbered by its position in a list. Each field has a label tied to it with `for`, and every control is a real button or link. A button that acts on one record has an accessible name that says which: "Cancel subscription to <creator>", "Subscribe again to <creator>", "Change tier of your subscription to <creator>", "Pay with this card for your subscription to <creator>", "Refund the <amount> tip of <day>", "Save tier <name>", "Delete tier <name>" and "Help me write the name and description of <name>".

The navigation has a Subscriptions link for every signed-in person, and the Creator mode page links to it for someone who has not turned the mode on.
