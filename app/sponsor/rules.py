"""The fixed lists and limits of brands, campaigns and the marketplace.

Money is integer cents everywhere; the limits below say dollars in their names
only where a person reads them.
"""

# The topics a user follows, a creator opts in with and a campaign carries.
# A topic is stored as this slug.
TOPICS = (
    'technology', 'science', 'business', 'finance', 'health', 'fitness',
    'food', 'travel', 'fashion', 'beauty', 'gaming', 'music', 'movies',
    'sports', 'education', 'art', 'parenting', 'home', 'pets',
    'environment',
)

BRAND_NAME_MAX = 80

# A creator's rate per sponsored post: 10 to 5,000 USD.
RATE_MIN_CENTS = 10 * 100
RATE_MAX_CENTS = 5000 * 100
CREATOR_TOPICS_MAX = 5

# A campaign: the brief, its topics, the total budget (100 to 50,000 USD),
# the days between its start and end, and the words a post must contain.
CAMPAIGN_NAME_MAX = 80
DEFAULT_CAMPAIGN_NAME = 'Untitled campaign'
BRIEF_MAX = 2000
CAMPAIGN_TOPICS_MAX = 5
BUDGET_MIN_CENTS = 100 * 100
BUDGET_MAX_CENTS = 50000 * 100
CAMPAIGN_DAYS_MAX = 60
REQUIRED_WORDS_MAX = 10
REQUIRED_WORD_MAX = 40

# No list in a request is read past this many items, before repeats are
# dropped, so a huge list is refused and never cleaned.
LIST_ITEMS_MAX = 50

# One top-up of a brand's balance: 1 to 50,000 USD.
TOPUP_MIN_CENTS = 1 * 100
TOPUP_MAX_CENTS = BUDGET_MAX_CENTS
TOPUP_KEY_MAX = 48

CAMPAIGN_STATES = ('draft', 'running', 'paused', 'cancelled', 'completed')

# The state table: an action, the states it may start from and the state it
# ends in. Anything else is a 409 that names the current state. A draft holds
# no money, so cancelling one returns nothing.
MOVES = {
    'launch': (('draft',), 'running'),
    'pause': (('running',), 'paused'),
    'resume': (('paused',), 'running'),
    'cancel': (('draft', 'running', 'paused'), 'cancelled'),
    'complete': (('running', 'paused'), 'completed'),
}

# The offers a campaign has promised money to: every open offer
# (models.OPEN_OFFER_STATES, since a creator's rate is a commitment from the
# moment it is sent) and the approved or posted ones that are not settled yet
# (settled_at is null). Approval settles in the same transaction, so the
# second kind is never seen at rest.
COMMITTED_OFFER_STATUSES = ('approved', 'posted')
MOVE_PAST = {
    'launch': 'launched', 'pause': 'paused', 'resume': 'resumed',
    'cancel': 'cancelled', 'complete': 'completed',
}
