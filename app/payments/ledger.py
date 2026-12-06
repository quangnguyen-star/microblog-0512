"""The double-entry ledger.

Every money event is one group of rows that sum to zero across accounts:
`user:<id>`, `campaign:<id>`, `platform` and `external` (the world outside the
app). Amounts are signed integer cents, never floats. `post` writes a group;
the `post_*` functions below write the group of one named event, so a card
calls one function per event and never builds rows by hand.

Nothing here commits. A group is written in the caller's transaction, so it
stands or falls with the rest of the money event (the subscription row, the
tip row) and the account locks it takes are held until the caller commits.
The rows of a group are flushed before `post` returns.

Balances are serialised per account: `post` inserts the account's
`ledger_account` row if it is missing and locks it with SELECT ... FOR UPDATE,
the accounts of one group in sorted order, so two groups that share accounts
never wait on each other in a cycle. SQLite ignores FOR UPDATE and has one
writer anyway. Every event touches `external` or `platform` or both, so money
events of all callers queue on those two rows until the first commits: a job
that posts many events (the renewals) must commit once per subscription, never
once for the whole run. A caller that checks a balance before posting (a payout
needs money available) must lock every account the posting will take, in that
one sorted order, and check after, or two requests both pass the check: a
payout calls `lock_for_payout(creator_id)` (which locks `external` and the
creator's account) before it reads the balance. Locking the creator's account
alone and letting `post_payout` take `external` after it is the reverse of the
order a tip, refund or top-up takes (`external`, `platform`, `user:<id>`), a
cycle that PostgreSQL ends by aborting one side.

The lock order across the package is the charge's `payment` row first (what
`provider.refund` locks), then the ledger accounts in sorted order.

A group key is written once. Posting it again with the same rows is a repeat
and writes nothing; posting it again with different rows is a 409 `key_in_use`,
and so is an idem_key that another group holds.

A `user:` account is never taken below zero by anything but a `refund` row,
whatever the user is (a creator, a brand, both or neither): a refund after a
payout takes back money that was already withdrawn. `external` may go negative
because it is the world. `platform` and `campaign:` accounts never do.

`MAX_CENTS` is a technical bound (the columns are 64-bit and the platform
account adds up every movement), not a business limit: the callers that take an
amount from a person, a tip or a top-up, cap it themselves, far lower.

`LedgerEntry` refuses updates and deletes in the ORM; Core statements and raw
SQL bypass that, as they do for AuditLog.
"""
import re
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from app import db
from app.models import LedgerAccount, LedgerEntry
from app.payments import errors

PLATFORM = 'platform'
EXTERNAL = 'external'
ACCOUNT_PATTERN = re.compile(
    r'(platform|external|(user|campaign):[1-9][0-9]{0,17})')

# Row types. A creator's gross credit is `earning` and the platform's cut of it
# is `fee` on both sides, whether it came from a charge or a settlement, so
# net earnings are the sum of a creator account's `earning` and `fee` rows.
CHARGE = 'charge'
EARNING = 'earning'
FEE = 'fee'
REFUND = 'refund'
PAYOUT = 'payout'
TOPUP = 'topup'
CAMPAIGN_LAUNCH = 'campaign_launch'
PROMOTED_VIEW = 'promoted_view'
SETTLEMENT = 'settlement'
UNSPENT_RETURN = 'unspent_return'

# The row types that may take a `user:` account below zero.
OVERDRAWS = (REFUND,)

FEE_PERCENT = 10
MAX_CENTS = 10 ** 12
# One past the largest id ACCOUNT_PATTERN reads (eighteen digits).
MAX_ACCOUNT_ID = 10 ** 18
# The largest user_id and related_id: both columns are 32-bit integers, far
# narrower than an account id, and an id beyond them fails on PostgreSQL at
# flush rather than here.
MAX_ROW_ID = 2 ** 31 - 1
# Room for ':<row number>' in the 96-character idem_key column.
GROUP_KEY_MAX = 90
IDEM_KEY_MAX = 96
TYPE_MAX = 24
PROVIDER_REF_MAX = 64


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def account_id(value):
    """`value` when it is a real int from 1 up: a bool, a float, None or a
    string would format into an account name that names someone else."""
    if not is_int(value) or not 0 < value < MAX_ACCOUNT_ID:
        raise ValueError('an account is named by a positive whole-number id')
    return value


def user_account(user_id):
    return 'user:%d' % account_id(user_id)


def campaign_account(campaign_id):
    return 'campaign:%d' % account_id(campaign_id)


def check_cents(cents):
    """Refuse an amount that is not a whole number of cents above zero."""
    if not is_int(cents) or not 0 < cents <= MAX_CENTS:
        raise ValueError('an amount is a whole number of cents above zero')
    return cents


def fee_for(cents):
    """The platform's 10% of `cents`, rounded half up to the cent, in integer
    arithmetic: 1255 gives 126 and 1245 gives 125."""
    if not is_int(cents) or cents < 0:
        raise ValueError('a fee is taken on whole cents, zero or more')
    return (cents * FEE_PERCENT + 50) // 100


def balance(account):
    """The balance of `account` in cents, 0 for one nothing has moved."""
    return db.session.scalar(
        sa.select(LedgerAccount.balance_cents)
        .where(LedgerAccount.account == account)) or 0


def check_group_key(group_key):
    """A group key is text a caller or a client may have supplied, so it is
    refused here (ValueError) rather than failing in the database: PostgreSQL
    cannot store a NUL character."""
    if (not isinstance(group_key, str) or not group_key.strip()
            or len(group_key) > GROUP_KEY_MAX or '\x00' in group_key):
        raise ValueError(
            'a group key is a non-blank string of at most %d characters, '
            'without NUL' % GROUP_KEY_MAX)
    return group_key


def check_provider_ref(provider_ref):
    if provider_ref is not None and (not isinstance(provider_ref, str)
                                     or len(provider_ref) > PROVIDER_REF_MAX
                                     or '\x00' in provider_ref):
        raise ValueError('a provider_ref is a string of at most %d '
                         'characters, without NUL' % PROVIDER_REF_MAX)
    return provider_ref


def check_row_id(value, what):
    """`value` when it is None or a real int from 1 up to what the 32-bit
    user_id and related_id columns hold; `what` names it in the error."""
    if value is not None and (not is_int(value)
                              or not 0 < value <= MAX_ROW_ID):
        raise ValueError('a %s is a positive whole-number id of at most %d, '
                         'or None' % (what, MAX_ROW_ID))
    return value


def clean_row(group_key, index, row):
    """The checked values of one row, or ValueError. A missing idem_key is
    `<group_key>:<index>`, and a `user:<id>` row without a user_id gets that
    id. A caller's balance_after is ignored: the ledger computes it."""
    account = row.get('account')
    if not isinstance(account, str) or not ACCOUNT_PATTERN.fullmatch(account):
        raise ValueError('unknown ledger account')
    amount = row.get('amount_cents')
    if not is_int(amount) or amount == 0 or abs(amount) > MAX_CENTS:
        raise ValueError('a row moves a whole number of cents, not zero')
    kind = row.get('type')
    if (not isinstance(kind, str) or not 0 < len(kind) <= TYPE_MAX
            or '\x00' in kind):
        raise ValueError('a row has a type of at most %d characters, '
                         'without NUL' % TYPE_MAX)
    idem_key = row.get('idem_key') or '%s:%d' % (group_key, index)
    if (not isinstance(idem_key, str) or len(idem_key) > IDEM_KEY_MAX
            or '\x00' in idem_key):
        raise ValueError('an idem_key is a string of at most %d characters, '
                         'without NUL' % IDEM_KEY_MAX)
    user_id = row.get('user_id')
    if user_id is None and account.startswith('user:'):
        user_id = int(account[len('user:'):])
    check_row_id(user_id, 'user_id')
    provider_ref = check_provider_ref(row.get('provider_ref'))
    related_id = check_row_id(row.get('related_id'), 'related_id')
    return {'account': account, 'user_id': user_id, 'type': kind,
            'amount_cents': amount, 'idem_key': idem_key,
            'provider_ref': provider_ref, 'related_id': related_id}


def clean_rows(group_key, rows):
    """The checked rows of a group: at least two, no repeated idem_key, and
    summing to zero. Refused before the database is touched."""
    if not isinstance(rows, (list, tuple)) or len(rows) < 2:
        raise ValueError('a ledger group has at least two rows')
    cleaned = [clean_row(group_key, index, row)
               for index, row in enumerate(rows)]
    if len({row['idem_key'] for row in cleaned}) != len(cleaned):
        raise ValueError('the rows of a group have different idem_keys')
    if sum(row['amount_cents'] for row in cleaned) != 0:
        raise ValueError('a ledger group sums to zero')
    return cleaned


def locked_account_query(account):
    return (sa.select(LedgerAccount)
            .where(LedgerAccount.account == account)
            .with_for_update()
            .execution_options(populate_existing=True))


def lock_account(account):
    """The ledger_account row of `account`, created at 0 if it is missing,
    locked until the transaction ends and read fresh from the database."""
    insert = (postgresql.insert
              if db.session.get_bind().dialect.name == 'postgresql'
              else sqlite.insert)
    db.session.execute(
        insert(LedgerAccount).values(account=account, balance_cents=0)
        .on_conflict_do_nothing(index_elements=['account']))
    return db.session.scalars(locked_account_query(account)).one()


def lock_accounts(names):
    """Lock the accounts in `names` in sorted order and return their
    ledger_account rows by name."""
    return {name: lock_account(name) for name in sorted(names)}


def lock_for_payout(creator_id):
    """Lock what a payout of `creator_id` takes, `external` and the creator's
    account, in sorted order (`external` first), and return the creator's
    ledger_account row, read fresh. Call it BEFORE the availability check and
    keep the check, `provider.payout` and `post_payout` in the same
    transaction: `post_payout` then finds both rows already held. Locking the
    creator's account alone first is the reverse of the order a tip, refund or
    top-up locks in and deadlocks against them."""
    creator = user_account(creator_id)
    return lock_accounts({EXTERNAL, creator})[creator]


def group_entries(group_key):
    return list(db.session.scalars(
        sa.select(LedgerEntry).where(LedgerEntry.group_key == group_key)
        .order_by(LedgerEntry.id)))


def check_not_overdrawn(accounts, cleaned):
    """A group may not take an account below zero (and further below, for one
    already there) unless it is `external`, or a `user:` account and the rows
    that do it are `refund` rows. What kind of user owns the account does not
    matter: a creator who is also a brand has one account, `user:<id>`, and a
    campaign launch from it must not borrow against future earnings. A
    campaign spending more than it holds and a platform account going short
    are 409s too. `accounts` are the locked ledger_account rows by name and
    `cleaned` the rows of the group."""
    for name, account in accounts.items():
        if name == EXTERNAL:
            continue
        counted = [row['amount_cents'] for row in cleaned
                   if row['account'] == name
                   and not (name.startswith('user:')
                            and row['type'] in OVERDRAWS)]
        ends = account.balance_cents + sum(counted)
        if ends < 0 and ends < account.balance_cents:
            raise errors.insufficient_funds()


def same_rows(entries, cleaned):
    """Whether the stored `entries` of a group are what `cleaned` would write:
    the same rows in the same order, whatever the balances became since."""
    return len(entries) == len(cleaned) and all(
        all(getattr(entry, field) == value for field, value in row.items())
        for entry, row in zip(entries, cleaned))


def post(group_key, rows):
    """Write the `rows` of one money event under `group_key` and return the
    LedgerEntry rows of the group in order.

    A row is a dict with account, type, amount_cents (signed), and optionally
    user_id, idem_key, provider_ref and related_id. The group must sum to zero
    (ValueError otherwise, before anything is written). Posting a group whose
    key is already written with the same rows writes nothing and returns the
    rows it holds; the same key with different rows is a 409 `key_in_use`, as
    is an idem_key that another group already uses. A group that takes an
    account below zero is a 409 `insufficient_funds` (see
    `check_not_overdrawn` for who may). Either way nothing is written. Each
    row's balance_after is the account's balance once that row is applied.
    """
    group_key = check_group_key(group_key)
    cleaned = clean_rows(group_key, rows)
    accounts = lock_accounts({row['account'] for row in cleaned})
    existing = group_entries(group_key)
    if existing:
        if not same_rows(existing, cleaned):
            raise errors.key_in_use()
        return existing
    keys = [row['idem_key'] for row in cleaned]
    if db.session.scalar(sa.select(LedgerEntry.id).where(
            LedgerEntry.idem_key.in_(keys)).limit(1)) is not None:
        raise errors.key_in_use()
    check_not_overdrawn(accounts, cleaned)
    balances = {name: row.balance_cents for name, row in accounts.items()}
    entries = []
    for row in cleaned:
        balances[row['account']] += row['amount_cents']
        entries.append(LedgerEntry(
            group_key=group_key, balance_after=balances[row['account']],
            **row))
    for name, row in accounts.items():
        row.balance_cents = balances[name]
    db.session.add_all(entries)
    db.session.flush()
    return entries


def line(account, kind, cents, user_id=None, provider_ref=None,
         related_id=None):
    return {'account': account, 'type': kind, 'amount_cents': cents,
            'user_id': user_id, 'provider_ref': provider_ref,
            'related_id': related_id}


def post_event(group_key, lines):
    """`post` the lines of one event, without the rows that would move zero
    cents (a fee on an amount too small to carry one)."""
    return post(group_key, [one for one in lines if one['amount_cents']])


def post_charge(group_key, creator_id, cents, payer_id=None,
                provider_ref=None, related_id=None):
    """A tip or subscription charge of `cents` that the creator earns, less
    the platform fee: external -A, creator +A, creator -F, platform +F."""
    check_cents(cents)
    fee = fee_for(cents)
    creator = user_account(creator_id)
    return post_event(group_key, [
        line(EXTERNAL, CHARGE, -cents, payer_id, provider_ref, related_id),
        line(creator, EARNING, cents, None, provider_ref, related_id),
        line(creator, FEE, -fee, None, provider_ref, related_id),
        line(PLATFORM, FEE, fee, None, provider_ref, related_id)])


def refunds_held(group_key, provider_ref):
    """The cents of the charge `provider_ref` that refund groups already wrote
    to the ledger before the group `group_key`: all of them while that group
    is not written yet, and only the earlier ones once it is, so the figure
    for a group is the same when it is posted and when it is repeated.
    Reads the `external` rows of type refund that carry the charge's ref, a
    scan of the external account (nothing indexes provider_ref)."""
    total = (sa.select(sa.func.coalesce(sa.func.sum(LedgerEntry.amount_cents),
                                        0))
             .where(LedgerEntry.account == EXTERNAL,
                    LedgerEntry.type == REFUND,
                    LedgerEntry.provider_ref == provider_ref))
    first = db.session.scalar(sa.select(sa.func.min(LedgerEntry.id)).where(
        LedgerEntry.group_key == group_key))
    if first is not None:
        total = total.where(LedgerEntry.id < first)
    return int(db.session.scalar(total))


def charge_posted(provider_ref):
    """Whether a `charge` row on `external` carries `provider_ref`: the ref
    of a charge `post_charge` wrote, and no other (a refund's own ref is on
    `refund` rows only). Scans the `external` account, like `refunds_held`."""
    return db.session.scalar(
        sa.select(LedgerEntry.id)
        .where(LedgerEntry.account == EXTERNAL, LedgerEntry.type == CHARGE,
               LedgerEntry.provider_ref == provider_ref)
        .limit(1)) is not None


def post_refund(group_key, creator_id, cents, refunded_before=None,
                payer_id=None, provider_ref=None, related_id=None):
    """A refund of `cents` of a charge: external +r, creator -(r - f),
    platform -f, where f is the part of the fee that the refund returns. The
    fee shares of successive refunds add up to the fee of the charge exactly,
    so a full refund in any number of steps leaves the creator and the
    platform at zero.

    `f` depends on what the charge had already refunded, so one of
    `provider_ref` and `refunded_before` is required (ValueError otherwise).
    Pass `provider_ref`, the provider_ref of the CHARGE being refunded (the ref
    `post_charge` wrote on its rows, not the ref of the refund), and the
    figure is read from the refund rows the ledger already holds for that ref:
    it does not depend on whether `provider.refund` ran before or after this
    call, nor on how many refunds came later when this group is repeated. A
    `provider_ref` that no `charge` row on `external` carries is a ValueError,
    which is what a refund's own `re_` ref is: it would count no earlier
    refund and give every step after the first a wrong fee share.
    `refunded_before`, if also given, must equal that figure (ValueError
    otherwise, nothing written): on its own it is for a charge whose rows
    carry no ref, where it is the cents refunded before this refund (0 for the
    first). Never pass `Payment.refunded_cents` read after `provider.refund`:
    that includes this refund.
    """
    check_cents(cents)
    creator = user_account(creator_id)
    group_key = check_group_key(group_key)
    check_provider_ref(provider_ref)
    if refunded_before is not None and (not is_int(refunded_before)
                                        or refunded_before < 0):
        raise ValueError('refunded_before is whole cents, zero or more')
    if provider_ref is None and refunded_before is None:
        raise ValueError(
            'a refund needs the charge\'s provider_ref, or refunded_before '
            'for a charge whose rows carry no ref')
    if provider_ref is not None:
        if not charge_posted(provider_ref):
            raise ValueError(
                'provider_ref is not the ref of a charge in the ledger: pass '
                'the CHARGE\'s ref, not the refund\'s own')
        lock_accounts({EXTERNAL, PLATFORM, creator})
        held = refunds_held(group_key, provider_ref)
        if refunded_before is not None and refunded_before != held:
            raise ValueError(
                'refunded_before is not what the ledger holds for that '
                'charge: pass the charge\'s provider_ref and let the ledger '
                'count the earlier refunds')
        refunded_before = held
    fee = fee_for(refunded_before + cents) - fee_for(refunded_before)
    return post_event(group_key, [
        line(EXTERNAL, REFUND, cents, payer_id, provider_ref, related_id),
        line(creator, REFUND, -(cents - fee), None, provider_ref, related_id),
        line(PLATFORM, REFUND, -fee, None, provider_ref, related_id)])


def post_payout(group_key, creator_id, cents, provider_ref=None,
                related_id=None):
    """A payout of `cents` to a creator: creator -X, external +X."""
    check_cents(cents)
    return post_event(group_key, [
        line(user_account(creator_id), PAYOUT, -cents, None, provider_ref,
             related_id),
        line(EXTERNAL, PAYOUT, cents, creator_id, provider_ref, related_id)])


def post_topup(group_key, brand_id, cents, provider_ref=None,
               related_id=None):
    """A brand top-up of `cents`: external -T, brand +T."""
    check_cents(cents)
    return post_event(group_key, [
        line(EXTERNAL, TOPUP, -cents, brand_id, provider_ref, related_id),
        line(user_account(brand_id), TOPUP, cents, None, provider_ref,
             related_id)])


def post_campaign_launch(group_key, brand_id, campaign_id, cents,
                         related_id=None):
    """A campaign launch reserving `cents` of the brand's balance: brand -B,
    campaign +B."""
    check_cents(cents)
    return post_event(group_key, [
        line(user_account(brand_id), CAMPAIGN_LAUNCH, -cents, None, None,
             related_id),
        line(campaign_account(campaign_id), CAMPAIGN_LAUNCH, cents, brand_id,
             None, related_id)])


def post_promoted_view(group_key, campaign_id, cents, related_id=None):
    """The price `cents` of one promoted view: campaign -c, platform +c."""
    check_cents(cents)
    return post_event(group_key, [
        line(campaign_account(campaign_id), PROMOTED_VIEW, -cents, None, None,
             related_id),
        line(PLATFORM, PROMOTED_VIEW, cents, None, None, related_id)])


def post_settlement(group_key, campaign_id, creator_id, cents,
                    related_id=None):
    """The settlement `cents` a campaign pays a creator, less the platform
    fee: campaign -R, creator +R, creator -F, platform +F."""
    check_cents(cents)
    fee = fee_for(cents)
    creator = user_account(creator_id)
    return post_event(group_key, [
        line(campaign_account(campaign_id), SETTLEMENT, -cents, None, None,
             related_id),
        line(creator, EARNING, cents, None, None, related_id),
        line(creator, FEE, -fee, None, None, related_id),
        line(PLATFORM, FEE, fee, None, None, related_id)])


def post_unspent_return(group_key, campaign_id, brand_id, cents,
                        related_id=None):
    """The `cents` a finished campaign gives back: campaign -U, brand +U."""
    check_cents(cents)
    return post_event(group_key, [
        line(campaign_account(campaign_id), UNSPENT_RETURN, -cents, brand_id,
             None, related_id),
        line(user_account(brand_id), UNSPENT_RETURN, cents, None, None,
             related_id)])
