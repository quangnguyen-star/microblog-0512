# Sponsored posts on the web (M0N-144)

This page describes the web pages of the sponsored posts: what a brand, a
creator, an admin and an ordinary reader see, and where each page lives. The
rules behind them are in `docs/sponsor.md` (brands, campaigns, budget, the
marketplace, topics), `docs/sponsor-offers.md` (offers, the safety check, the
admin review, settlement) and `docs/payments.md` (money). The pages call the
same services as the API in `app/sponsor/`; they read a form, call a service,
commit, and show what the service says. Nothing on a page decides a rule, so a
limit changed in `app/sponsor/rules.py` changes the page too.

The pages are plain forms: each action is a form POST that runs a service,
commits and redirects back to a page with a message. They do not call the JSON
API or any session-authed JSON helper over it, which the contract's decision 14
allowed because both sit on the same services, and they need no script beyond
the one that stops a double submit. A refusal of a service is a message on the
page the person comes back to. That holds for a refusal that says something is
gone (a creator who opted out since the list was drawn, a campaign that ended)
as well as for one that says a limit was broken; only a page whose own id in the
address does not exist, or is not the person's, is a 404 page.

Code: `app/main/sponsor_web.py` (what the pages share),
`sponsor_routes.py`, `sponsor_campaign_routes.py`, `sponsor_offer_routes.py`,
`sponsor_market_routes.py` and the templates in `app/templates/sponsor/`.
Tests: `test_sponsor_web.py`.

## Who sees what

Every page needs a signed-in user; a visitor is sent to the sign-in page. A user
who lacks the role a page needs gets a page that says so, with the status 403.
A campaign or an offer whose id is in the address of the page and that is not
the user's, or does not exist, is a 404, and so is an id too large for the
database. A form that names a record that is gone does not get an error page:
an admin who decides an application or a sponsored post that no longer waits, or
a brand that sends an offer for a campaign or to a creator that is gone, is sent
back to the list with a message that says so. A form that carries no valid CSRF
token is refused with a message that the form expired.

| Page | Who | What it does |
| --- | --- | --- |
| `/brand` | any user | A user who is not a brand sees the application form; a pending brand sees that the application waits; a rejected user may apply again. An approved brand sees the balance, the top-up form, the posts waiting for approval and the list of campaigns. |
| `/admin/brands` | admin | The applications that wait, with Approve and Reject. |
| `/brand/campaigns/new`, `/brand/campaigns/<id>/edit` | approved brand | The campaign form. A draft can be edited; a launched campaign cannot. |
| `/brand/campaigns/<id>` | the brand that owns it | The campaign, its Launch, Pause, Resume and Cancel buttons, the dashboard and its offers. |
| `/brand/creators` | approved brand | The creators who opted in, filtered by topic, each with a Send offer button for the chosen running campaign. |
| `/offers`, `/offers/<id>` | creator | The offers the creator was sent, with Accept and Decline, and the page where the post is written and sent. |
| `/admin/sponsor-review` | admin | The sponsored posts that wait for an admin, with the safety check's verdict. Pass sends the post on to the brand; Reject returns it to the creator. |
| `/settings/topics` | any user | The topics the user follows. Sponsored posts on the home timeline match them. |
| `/settings/marketplace` | creator | Opt in to the marketplace, the rate per post and up to 5 topics. |

The settings page links to the two settings pages, and the navigation bar
links to Offers for a creator and to Brands and Sponsor review for an admin.

## The limits the forms show

The forms state the limits next to the field and the service enforces them, so
a form that breaks one is shown again with the reason and what was typed. Money
is typed in dollars and kept in cents. A brief is at most 2,000 characters, a
campaign budget is from $100 to $50,000, the daily cap is more than nothing and
no more than the budget, the start and end dates are at most 60 days apart, a
campaign has up to 10 required words and up to 5 topics, a creator's rate is
from $10 to $5,000 with up to 5 topics, and a top-up is from $1 to $50,000.

## Top-ups and test cards

The top-up form takes a card number, an expiry and a security code. The server
sends them to the test payment provider once and keeps only the provider's
token and the last four digits, so a number is never stored or logged. Use
4242 4242 4242 4242 with any expiry in the future and any security code; the
card 4000 0000 0000 0002 is declined and nothing is credited. The form carries a
hidden key, so a repeated submission of the same form (a double click, the Back
button, a retry) cannot charge twice: the second one says the top-up was already
added and shows the balance, and it does not tokenize the card again or save
another card. That holds when two submissions arrive at the same moment, too:
the one that loses finds the first one's payment and says the same. The same key
with another amount is refused before the card is read, with a message to reload
the page for a new form, and so is a form whose key is blank or was changed. A
brand launches a campaign from the balance, and what the campaign does not spend
or promise comes back when it ends.

## Offers on the pages

A brand makes an offer from the creators page at the creator's own rate. The
creator has 72 hours to accept or decline, then writes the post on the offer
page; the page shows the brief, the required words and any note the brand sent
back. A post that misses a required word is refused and stays in the form. A
post the safety check passes goes to the brand; one that is risky, off brief or
could not be checked goes to an admin first, and the brand sees the offer as it
was before the post was sent. When Gemini has no key, the admin sees "AI check
unavailable" on the post instead of a verdict, and every post waits for an
admin. The brand approves a post, which makes it live and pays the creator, or
asks for changes with a note, at most twice. An admin who rejects a post sends
it back without using one of the brand's two rounds.

## The promoted item

On the home timeline a promoted post follows every tenth post. It is the same
post card as any other, with a "Promoted" caption above it and the "Sponsored by
@brand" label on the card, which a creator cannot remove and which shows
wherever the post is shown. A brand the reader blocked or muted, and a brand
that blocked the reader, is never promoted to them.

## Testids

Every list item and button carries a test id built from the record's own id, for
example `campaign-12`, `campaign-launch-12`, `offer-7`, `offer-approve-7`,
`creator-3`, `offer-send-3` and `review-pass-7`; the dashboard figures are
`stats-spent-12`, `stats-remaining-12`, `stats-views-12`, `stats-clicks-12` and
`stats-cpc-12`, and each day of spend is `stats-day-12-2026-12-07`. No test id
holds a position in a list.

## Names, notices and paging

A button that repeats down a list carries an accessible name that says which
record it acts on, such as "Accept the offer from Brandy for Spring launch" or
"Send offer to @cora", and each name starts with the words the button shows. The
card fields of the top-up form carry the autocomplete values for a card number,
an expiry and a security code.

The notices of an offer that go to a creator (an offer received, changes asked
for, a post sent back, an offer expired or settled) link to `/offers`. A page
that lists records keeps only the topic, campaign and status of its address from
one page to the next; any other part of the address is dropped from the paging
links. A page number below 1 is page 1 and one above a million is a million.
