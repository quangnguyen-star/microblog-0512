"""creator economy foundation: rooms, subscriptions and tips, sponsored posts, analytics, lists and collections

One revision for every table and column the epic's cards build on. The user
table gains the creator and brand columns (created_at is backfilled from the
user's first post, the migration time for a user with none), the post table
gains the tier and sponsor-offer pointers, and nothing existing is rewritten,
so the downgrade drops only what this revision created. user.timezone, the
post_like, gemini_call, usage_counter and job_run tables and the single head
all come from a5c9e2b73d18 and are not touched here.

Revision ID: b6d1f3a89c24
Revises: a5c9e2b73d18
Create Date: 2026-12-07 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b6d1f3a89c24'
down_revision = 'a5c9e2b73d18'
branch_labels = None
depends_on = None

# The offer statuses that count as open, spelled out here because a revision
# never imports the app: the condition of uq_offer_campaign_id_creator_id_open.
OPEN_OFFER_STATUSES = ("status IN ('sent', 'accepted', 'submitted', "
                       "'in_review', 'changes_requested')")


# ON DELETE of every foreign key this revision adds, decided once here and
# mirrored in app/models.py (the precedent is a5c9e2b73d18):
#
#   CASCADE   a row that means nothing without its parent: stored_file,
#             payment_method, user_topic, marketplace_profile, tier, campaign,
#             rollup_day, rollup_dirty, rollup_post_day, analytics_export,
#             insight_week, user_list, collection, promoted_view and
#             audio_room (user, or post for a promoted_view); audio_room_member,
#             audio_room_chat, audio_room_interest, audio_room_signal,
#             audio_room_token and audio_room_recap (room or user);
#             subscription (subscriber or creator); subscription_period
#             (subscription); tip (tipper or creator); offer (campaign, brand
#             or creator); sponsor_review (offer); pacing_slot and
#             promoted_view (campaign); list_member and list_follow (list or
#             user); collection_item and collection_follow (collection, user
#             or post); content_report and analytics_event (reporter or
#             creator).
#   SET NULL  a nullable pointer that must outlive its target:
#             ledger_entry.user_id, payment.user_id,
#             payment.payment_method_id, subscription.pending_tier_id,
#             subscription.payment_method_id, subscription_period.payment_id,
#             tip.payment_id, tip.post_id (the ledger keeps the money, so the
#             tip row survives its post), analytics_event.post_id and
#             actor_id, audio_room_chat.deleted_by_id,
#             audio_room_recap.post_id, offer.post_id,
#             sponsor_review.reviewer_id, analytics_export.file_id,
#             content_report.decided_by_id.
#   RESTRICT  post.required_tier_id, post.sponsor_offer_id and
#             subscription.tier_id. Deleting a tier or an offer that a post
#             still points at fails, instead of silently making a
#             subscriber-only post public or dropping the "Sponsored by"
#             label the creator cannot remove. Deleting a tier that a
#             subscription still holds fails too, instead of silently
#             deleting live subscriptions and their period history (the
#             service answers 409).
#
# A hard DELETE of a user or a post (posts only after their own pointers are
# gone) trips no foreign key check on the new tables, apart from the RESTRICT
# pointers above. Deleting a user cascades to their tiers and subscriptions
# together, which PostgreSQL accepts (the RESTRICT is checked once those
# cascades are done); deleting a tier on its own while a subscription holds it
# fails.
#
# PostgreSQL does not index a foreign key column, so the ones the app filters
# by or deletes through and that do not lead a primary key or a unique
# constraint get a named index here (ix_<table>_<columns>). Two partial unique
# indexes keep a rule true under concurrency, on SQLite and PostgreSQL alike:
# uq_subscription_subscriber_id_creator_id_live allows one live (not
# cancelled) subscription per subscriber and creator, and
# uq_offer_campaign_id_creator_id_open one open offer (sent, accepted,
# submitted, in_review or changes_requested) per campaign and creator.
#
# Every NOT NULL audit timestamp (created_at, updated_at and the like) has a
# CURRENT_TIMESTAMP server default, so a raw INSERT that leaves it out still
# works. A business-time column has none, so a service that forgets it fails
# instead of getting now(): audio_room.starts_at, subscription.
# current_period_start and current_period_end, subscription_period.
# period_start and period_end, and offer.expires_at.
#
# Prices are integer cents. Money that accumulates is BigInteger, because the
# platform and external accounts add up every movement and pass 2147483647
# cents: ledger_entry.amount_cents and balance_after, ledger_account.
# balance_cents, payment.amount_cents and refunded_cents, the four campaign
# totals and rollup_day.earnings_cents. payment.error, audio_room_recap.error,
# audio_room_recap.summary, analytics_export.error, offer.change_note,
# sponsor_review.note and campaign.brief are Text so a caller that forgets to
# cut a message cannot raise on PostgreSQL.


def upgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('is_creator', sa.Boolean(), server_default=sa.false(), nullable=False))
        batch_op.add_column(sa.Column('creator_terms_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('brand_status', sa.String(length=16), server_default='none', nullable=False))
        batch_op.add_column(sa.Column('brand_name', sa.String(length=80), nullable=True))
        batch_op.add_column(sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False))
        batch_op.add_column(sa.Column('email_insights', sa.Boolean(), server_default=sa.false(), nullable=False))

    # A user keeps the migration time (the column default) unless they have
    # posted, in which case their first post says when they joined.
    user_table = sa.table(
        'user',
        sa.column('id', sa.Integer()),
        sa.column('created_at', sa.DateTime()),
    )
    post_table = sa.table(
        'post',
        sa.column('user_id', sa.Integer()),
        sa.column('timestamp', sa.DateTime()),
    )
    first_post = sa.select(sa.func.min(post_table.c.timestamp)).where(
        post_table.c.user_id == user_table.c.id).correlate(
        user_table).scalar_subquery()
    has_post = sa.exists().where(
        post_table.c.user_id == user_table.c.id).correlate(user_table)
    op.execute(user_table.update().values(created_at=first_post)
               .where(has_post))

    op.create_table('stored_file',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=False),
    sa.Column('filename', sa.String(length=255), nullable=False),
    sa.Column('content_type', sa.String(length=100), nullable=False),
    sa.Column('size', sa.Integer(), nullable=False),
    sa.Column('data', sa.LargeBinary(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['user.id'], name='fk_stored_file_owner_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_stored_file_owner_id', 'stored_file', ['owner_id'], unique=False)

    op.create_table('ledger_entry',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('group_key', sa.String(length=96), nullable=False),
    sa.Column('account', sa.String(length=40), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('type', sa.String(length=24), nullable=False),
    sa.Column('amount_cents', sa.BigInteger(), nullable=False),
    sa.Column('balance_after', sa.BigInteger(), nullable=False),
    sa.Column('idem_key', sa.String(length=96), nullable=False),
    sa.Column('provider_ref', sa.String(length=64), nullable=True),
    sa.Column('related_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_ledger_entry_user_id_user', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('idem_key', name='uq_ledger_entry_idem_key')
    )
    op.create_index('ix_ledger_entry_account_id', 'ledger_entry', ['account', 'id'], unique=False)
    op.create_index('ix_ledger_entry_account_created_at', 'ledger_entry', ['account', 'created_at'], unique=False)
    op.create_index('ix_ledger_entry_group_key', 'ledger_entry', ['group_key'], unique=False)
    op.create_index('ix_ledger_entry_user_id', 'ledger_entry', ['user_id'], unique=False)

    op.create_table('ledger_account',
    sa.Column('account', sa.String(length=40), nullable=False),
    sa.Column('balance_cents', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.PrimaryKeyConstraint('account')
    )

    op.create_table('payment_method',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('token', sa.String(length=64), nullable=False),
    sa.Column('last4', sa.String(length=4), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('deleted_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_payment_method_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_payment_method_user_id', 'payment_method', ['user_id'], unique=False)

    op.create_table('payment',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='pending', nullable=False),
    sa.Column('amount_cents', sa.BigInteger(), nullable=False),
    sa.Column('refunded_cents', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('idem_key', sa.String(length=96), nullable=False),
    sa.Column('provider_ref', sa.String(length=64), nullable=True),
    sa.Column('payment_method_id', sa.Integer(), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['payment_method_id'], ['payment_method.id'], name='fk_payment_payment_method_id_payment_method', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_payment_user_id_user', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('idem_key', name='uq_payment_idem_key')
    )
    op.create_index('ix_payment_user_id', 'payment', ['user_id'], unique=False)
    op.create_index('ix_payment_payment_method_id', 'payment', ['payment_method_id'], unique=False)

    op.create_table('analytics_event',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=24), nullable=False),
    sa.Column('creator_id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=True),
    sa.Column('actor_id', sa.Integer(), nullable=True),
    sa.Column('occurred_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('recorded_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('dedupe_key', sa.String(length=96), nullable=True),
    sa.ForeignKeyConstraint(['actor_id'], ['user.id'], name='fk_analytics_event_actor_id_user', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['creator_id'], ['user.id'], name='fk_analytics_event_creator_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_analytics_event_post_id_post', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('dedupe_key', name='uq_analytics_event_dedupe_key')
    )
    op.create_index('ix_analytics_event_creator_id_occurred_at', 'analytics_event', ['creator_id', 'occurred_at'], unique=False)
    op.create_index('ix_analytics_event_occurred_at', 'analytics_event', ['occurred_at'], unique=False)
    op.create_index('ix_analytics_event_recorded_at', 'analytics_event', ['recorded_at'], unique=False)
    op.create_index('ix_analytics_event_post_id', 'analytics_event', ['post_id'], unique=False)
    op.create_index('ix_analytics_event_actor_id', 'analytics_event', ['actor_id'], unique=False)

    op.create_table('user_topic',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('topic', sa.String(length=32), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_user_topic_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'topic')
    )

    op.create_table('audio_room',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('host_id', sa.Integer(), nullable=False),
    sa.Column('title', sa.String(length=80), nullable=False),
    sa.Column('tags_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('audience', sa.String(length=16), server_default='public', nullable=False),
    sa.Column('status', sa.String(length=16), server_default='scheduled', nullable=False),
    sa.Column('starts_at', sa.DateTime(), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=True),
    sa.Column('ended_at', sa.DateTime(), nullable=True),
    sa.Column('cancelled_at', sa.DateTime(), nullable=True),
    sa.Column('end_reason', sa.String(length=24), nullable=True),
    sa.Column('last_staff_seen_at', sa.DateTime(), nullable=True),
    sa.Column('followers_notified_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['host_id'], ['user.id'], name='fk_audio_room_host_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_audio_room_host_id', 'audio_room', ['host_id'], unique=False)
    op.create_index('ix_audio_room_status_starts_at', 'audio_room', ['status', 'starts_at'], unique=False)

    op.create_table('audio_room_member',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('room_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('role', sa.String(length=12), server_default='listener', nullable=False),
    sa.Column('muted', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('hand_raised_at', sa.DateTime(), nullable=True),
    sa.Column('joined_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('left_at', sa.DateTime(), nullable=True),
    sa.Column('removed_at', sa.DateTime(), nullable=True),
    sa.Column('last_seen_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['room_id'], ['audio_room.id'], name='fk_audio_room_member_room_id_audio_room', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_audio_room_member_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('room_id', 'user_id', name='uq_audio_room_member_room_id_user_id')
    )
    op.create_index('ix_audio_room_member_user_id', 'audio_room_member', ['user_id'], unique=False)

    op.create_table('audio_room_chat',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('room_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('body', sa.String(length=280), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('deleted_at', sa.DateTime(), nullable=True),
    sa.Column('deleted_by_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['deleted_by_id'], ['user.id'], name='fk_audio_room_chat_deleted_by_id_user', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['room_id'], ['audio_room.id'], name='fk_audio_room_chat_room_id_audio_room', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_audio_room_chat_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_audio_room_chat_room_id_id', 'audio_room_chat', ['room_id', 'id'], unique=False)
    op.create_index('ix_audio_room_chat_user_id_created_at', 'audio_room_chat', ['user_id', 'created_at'], unique=False)
    op.create_index('ix_audio_room_chat_created_at', 'audio_room_chat', ['created_at'], unique=False)
    op.create_index('ix_audio_room_chat_deleted_by_id', 'audio_room_chat', ['deleted_by_id'], unique=False)

    op.create_table('audio_room_interest',
    sa.Column('room_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('notified_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['room_id'], ['audio_room.id'], name='fk_audio_room_interest_room_id_audio_room', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_audio_room_interest_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('room_id', 'user_id')
    )
    op.create_index('ix_audio_room_interest_user_id', 'audio_room_interest', ['user_id'], unique=False)

    op.create_table('audio_room_signal',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('room_id', sa.Integer(), nullable=False),
    sa.Column('from_user_id', sa.Integer(), nullable=False),
    sa.Column('to_user_id', sa.Integer(), nullable=True),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('payload', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['from_user_id'], ['user.id'], name='fk_audio_room_signal_from_user_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['room_id'], ['audio_room.id'], name='fk_audio_room_signal_room_id_audio_room', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['to_user_id'], ['user.id'], name='fk_audio_room_signal_to_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_audio_room_signal_room_id_id', 'audio_room_signal', ['room_id', 'id'], unique=False)
    op.create_index('ix_audio_room_signal_from_user_id', 'audio_room_signal', ['from_user_id'], unique=False)
    op.create_index('ix_audio_room_signal_to_user_id', 'audio_room_signal', ['to_user_id'], unique=False)
    op.create_index('ix_audio_room_signal_created_at', 'audio_room_signal', ['created_at'], unique=False)

    op.create_table('audio_room_token',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('room_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('token', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('revoked_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['room_id'], ['audio_room.id'], name='fk_audio_room_token_room_id_audio_room', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_audio_room_token_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('room_id', 'user_id', name='uq_audio_room_token_room_id_user_id'),
    sa.UniqueConstraint('token', name='uq_audio_room_token_token')
    )
    op.create_index('ix_audio_room_token_user_id', 'audio_room_token', ['user_id'], unique=False)

    op.create_table('audio_room_recap',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('room_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='pending', nullable=False),
    sa.Column('summary', sa.Text(), nullable=True),
    sa.Column('topics_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=True),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('generated_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_audio_room_recap_post_id_post', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['room_id'], ['audio_room.id'], name='fk_audio_room_recap_room_id_audio_room', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('room_id', name='uq_audio_room_recap_room_id')
    )
    op.create_index('ix_audio_room_recap_post_id', 'audio_room_recap', ['post_id'], unique=False)

    op.create_table('tier',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('creator_id', sa.Integer(), nullable=False),
    sa.Column('position', sa.Integer(), server_default='0', nullable=False),
    sa.Column('name', sa.String(length=30), nullable=False),
    sa.Column('description', sa.String(length=500), nullable=True),
    sa.Column('price_cents', sa.Integer(), nullable=False),
    sa.Column('pending_price_cents', sa.Integer(), nullable=True),
    sa.Column('pending_from', sa.DateTime(), nullable=True),
    sa.Column('perks_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['creator_id'], ['user.id'], name='fk_tier_creator_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_tier_creator_id', 'tier', ['creator_id'], unique=False)

    op.create_table('subscription',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('subscriber_id', sa.Integer(), nullable=False),
    sa.Column('creator_id', sa.Integer(), nullable=False),
    sa.Column('tier_id', sa.Integer(), nullable=False),
    sa.Column('pending_tier_id', sa.Integer(), nullable=True),
    sa.Column('payment_method_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=24), server_default='active', nullable=False),
    sa.Column('cancel_at_period_end', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('price_cents', sa.Integer(), nullable=False),
    sa.Column('current_period_start', sa.DateTime(), nullable=False),
    sa.Column('current_period_end', sa.DateTime(), nullable=False),
    sa.Column('grace_until', sa.DateTime(), nullable=True),
    sa.Column('cancelled_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['creator_id'], ['user.id'], name='fk_subscription_creator_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['payment_method_id'], ['payment_method.id'], name='fk_subscription_payment_method_id_payment_method', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['pending_tier_id'], ['tier.id'], name='fk_subscription_pending_tier_id_tier', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['subscriber_id'], ['user.id'], name='fk_subscription_subscriber_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tier_id'], ['tier.id'], name='fk_subscription_tier_id_tier', ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('uq_subscription_subscriber_id_creator_id_live', 'subscription', ['subscriber_id', 'creator_id'], unique=True, sqlite_where=sa.text("status != 'cancelled'"), postgresql_where=sa.text("status != 'cancelled'"))
    op.create_index('ix_subscription_subscriber_id', 'subscription', ['subscriber_id'], unique=False)
    op.create_index('ix_subscription_creator_id', 'subscription', ['creator_id'], unique=False)
    op.create_index('ix_subscription_tier_id', 'subscription', ['tier_id'], unique=False)
    op.create_index('ix_subscription_pending_tier_id', 'subscription', ['pending_tier_id'], unique=False)
    op.create_index('ix_subscription_payment_method_id', 'subscription', ['payment_method_id'], unique=False)
    op.create_index('ix_subscription_status_current_period_end', 'subscription', ['status', 'current_period_end'], unique=False)

    op.create_table('subscription_period',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('subscription_id', sa.Integer(), nullable=False),
    sa.Column('period_start', sa.DateTime(), nullable=False),
    sa.Column('period_end', sa.DateTime(), nullable=False),
    sa.Column('amount_cents', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='unpaid', nullable=False),
    sa.Column('payment_id', sa.Integer(), nullable=True),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('last_attempt_at', sa.DateTime(), nullable=True),
    sa.Column('paid_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['payment_id'], ['payment.id'], name='fk_subscription_period_payment_id_payment', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['subscription_id'], ['subscription.id'], name='fk_subscription_period_subscription_id_subscription', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('subscription_id', 'period_start', name='uq_subscription_period_subscription_id_period_start')
    )
    op.create_index('ix_subscription_period_payment_id', 'subscription_period', ['payment_id'], unique=False)

    op.create_table('tip',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=True),
    sa.Column('tipper_id', sa.Integer(), nullable=False),
    sa.Column('creator_id', sa.Integer(), nullable=False),
    sa.Column('amount_cents', sa.Integer(), nullable=False),
    sa.Column('note', sa.String(length=140), nullable=True),
    sa.Column('status', sa.String(length=16), server_default='paid', nullable=False),
    sa.Column('payment_id', sa.Integer(), nullable=True),
    sa.Column('refunded_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['creator_id'], ['user.id'], name='fk_tip_creator_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['payment_id'], ['payment.id'], name='fk_tip_payment_id_payment', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_tip_post_id_post', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['tipper_id'], ['user.id'], name='fk_tip_tipper_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_tip_post_id', 'tip', ['post_id'], unique=False)
    op.create_index('ix_tip_creator_id', 'tip', ['creator_id'], unique=False)
    op.create_index('ix_tip_tipper_id_created_at', 'tip', ['tipper_id', 'created_at'], unique=False)
    op.create_index('ix_tip_payment_id', 'tip', ['payment_id'], unique=False)

    op.create_table('marketplace_profile',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('enabled', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('rate_cents', sa.Integer(), nullable=True),
    sa.Column('topics_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_marketplace_profile_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id')
    )

    op.create_table('campaign',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('brand_id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=80), nullable=False),
    sa.Column('brief', sa.Text(), nullable=False),
    sa.Column('topics_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('required_words_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('status', sa.String(length=16), server_default='draft', nullable=False),
    sa.Column('budget_cents', sa.Integer(), nullable=False),
    sa.Column('daily_cap_cents', sa.Integer(), nullable=False),
    sa.Column('starts_on', sa.Date(), nullable=False),
    sa.Column('ends_on', sa.Date(), nullable=False),
    sa.Column('reserved_cents', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('spent_cents', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('settled_cents', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('returned_cents', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('launched_at', sa.DateTime(), nullable=True),
    sa.Column('paused_at', sa.DateTime(), nullable=True),
    sa.Column('cancelled_at', sa.DateTime(), nullable=True),
    sa.Column('completed_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['brand_id'], ['user.id'], name='fk_campaign_brand_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_campaign_brand_id', 'campaign', ['brand_id'], unique=False)
    op.create_index('ix_campaign_status_ends_on', 'campaign', ['status', 'ends_on'], unique=False)

    op.create_table('offer',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('campaign_id', sa.Integer(), nullable=False),
    sa.Column('brand_id', sa.Integer(), nullable=False),
    sa.Column('creator_id', sa.Integer(), nullable=False),
    sa.Column('rate_cents', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=24), server_default='sent', nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=False),
    sa.Column('responded_at', sa.DateTime(), nullable=True),
    sa.Column('submitted_body', sa.String(length=140), nullable=True),
    sa.Column('submitted_gif_url', sa.String(length=512), nullable=True),
    sa.Column('change_rounds', sa.Integer(), server_default='0', nullable=False),
    sa.Column('change_note', sa.Text(), nullable=True),
    sa.Column('post_id', sa.Integer(), nullable=True),
    sa.Column('settled_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['brand_id'], ['user.id'], name='fk_offer_brand_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaign.id'], name='fk_offer_campaign_id_campaign', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['creator_id'], ['user.id'], name='fk_offer_creator_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_offer_post_id_post', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('uq_offer_campaign_id_creator_id_open', 'offer', ['campaign_id', 'creator_id'], unique=True, sqlite_where=sa.text(OPEN_OFFER_STATUSES), postgresql_where=sa.text(OPEN_OFFER_STATUSES))
    op.create_index('ix_offer_campaign_id', 'offer', ['campaign_id'], unique=False)
    op.create_index('ix_offer_brand_id', 'offer', ['brand_id'], unique=False)
    op.create_index('ix_offer_creator_id_status', 'offer', ['creator_id', 'status'], unique=False)
    op.create_index('ix_offer_status_expires_at', 'offer', ['status', 'expires_at'], unique=False)
    op.create_index('ix_offer_post_id', 'offer', ['post_id'], unique=False)

    op.create_table('sponsor_review',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('offer_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='pending', nullable=False),
    sa.Column('check_json', sa.Text(), nullable=True),
    sa.Column('reviewer_id', sa.Integer(), nullable=True),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('decided_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['offer_id'], ['offer.id'], name='fk_sponsor_review_offer_id_offer', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['reviewer_id'], ['user.id'], name='fk_sponsor_review_reviewer_id_user', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_sponsor_review_offer_id', 'sponsor_review', ['offer_id'], unique=False)
    op.create_index('ix_sponsor_review_status_id', 'sponsor_review', ['status', 'id'], unique=False)
    op.create_index('ix_sponsor_review_reviewer_id', 'sponsor_review', ['reviewer_id'], unique=False)

    op.create_table('pacing_slot',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('campaign_id', sa.Integer(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('hour', sa.Integer(), nullable=False),
    sa.Column('allowance_cents', sa.Integer(), nullable=False),
    sa.Column('spent_cents', sa.Integer(), server_default='0', nullable=False),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaign.id'], name='fk_pacing_slot_campaign_id_campaign', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('campaign_id', 'day', 'hour', name='uq_pacing_slot_campaign_id_day_hour')
    )

    op.create_table('promoted_view',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('campaign_id', sa.Integer(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('cost_cents', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaign.id'], name='fk_promoted_view_campaign_id_campaign', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_promoted_view_post_id_post', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_promoted_view_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('post_id', 'user_id', 'day', name='uq_promoted_view_post_id_user_id_day')
    )
    op.create_index('ix_promoted_view_campaign_id_day', 'promoted_view', ['campaign_id', 'day'], unique=False)
    op.create_index('ix_promoted_view_user_id', 'promoted_view', ['user_id'], unique=False)

    op.create_table('rollup_day',
    sa.Column('creator_id', sa.Integer(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('followers_gained', sa.Integer(), server_default='0', nullable=False),
    sa.Column('followers_lost', sa.Integer(), server_default='0', nullable=False),
    sa.Column('post_views', sa.Integer(), server_default='0', nullable=False),
    sa.Column('profile_visits', sa.Integer(), server_default='0', nullable=False),
    sa.Column('likes', sa.Integer(), server_default='0', nullable=False),
    sa.Column('replies', sa.Integer(), server_default='0', nullable=False),
    sa.Column('reposts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('link_clicks', sa.Integer(), server_default='0', nullable=False),
    sa.Column('tips', sa.Integer(), server_default='0', nullable=False),
    sa.Column('new_subscribers', sa.Integer(), server_default='0', nullable=False),
    sa.Column('earnings_cents', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('computed_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['creator_id'], ['user.id'], name='fk_rollup_day_creator_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('creator_id', 'day')
    )

    op.create_table('rollup_dirty',
    sa.Column('creator_id', sa.Integer(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('marked_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['creator_id'], ['user.id'], name='fk_rollup_dirty_creator_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('creator_id', 'day')
    )

    op.create_table('rollup_post_day',
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('creator_id', sa.Integer(), nullable=False),
    sa.Column('views', sa.Integer(), server_default='0', nullable=False),
    sa.Column('likes', sa.Integer(), server_default='0', nullable=False),
    sa.Column('replies', sa.Integer(), server_default='0', nullable=False),
    sa.Column('reposts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('link_clicks', sa.Integer(), server_default='0', nullable=False),
    sa.Column('tips', sa.Integer(), server_default='0', nullable=False),
    sa.Column('computed_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['creator_id'], ['user.id'], name='fk_rollup_post_day_creator_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_rollup_post_day_post_id_post', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('post_id', 'day')
    )
    op.create_index('ix_rollup_post_day_creator_id_day', 'rollup_post_day', ['creator_id', 'day'], unique=False)

    op.create_table('analytics_export',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('creator_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('format', sa.String(length=8), nullable=False),
    sa.Column('range_start', sa.Date(), nullable=False),
    sa.Column('range_end', sa.Date(), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='queued', nullable=False),
    sa.Column('file_id', sa.Integer(), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('started_at', sa.DateTime(), nullable=True),
    sa.Column('ready_at', sa.DateTime(), nullable=True),
    sa.Column('expires_at', sa.DateTime(), nullable=True),
    sa.Column('emailed_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['creator_id'], ['user.id'], name='fk_analytics_export_creator_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['file_id'], ['stored_file.id'], name='fk_analytics_export_file_id_stored_file', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_analytics_export_creator_id_created_at', 'analytics_export', ['creator_id', 'created_at'], unique=False)
    op.create_index('ix_analytics_export_status', 'analytics_export', ['status'], unique=False)
    op.create_index('ix_analytics_export_file_id', 'analytics_export', ['file_id'], unique=False)

    op.create_table('insight_week',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('creator_id', sa.Integer(), nullable=False),
    sa.Column('iso_week', sa.String(length=10), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='ready', nullable=False),
    sa.Column('insights_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('emailed_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['creator_id'], ['user.id'], name='fk_insight_week_creator_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('creator_id', 'iso_week', name='uq_insight_week_creator_id_iso_week')
    )

    op.create_table('user_list',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=False),
    sa.Column('slug', sa.String(length=64), nullable=False),
    sa.Column('name', sa.String(length=40), nullable=False),
    sa.Column('description', sa.String(length=200), nullable=True),
    sa.Column('is_public', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('moderation_status', sa.String(length=16), server_default='visible', nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['user.id'], name='fk_user_list_owner_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('slug', name='uq_user_list_slug')
    )
    op.create_index('ix_user_list_owner_id', 'user_list', ['owner_id'], unique=False)

    op.create_table('list_member',
    sa.Column('list_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('added_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('removed_at', sa.DateTime(), nullable=True),
    sa.Column('left_by_self_at', sa.DateTime(), nullable=True),
    sa.Column('notified_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['list_id'], ['user_list.id'], name='fk_list_member_list_id_user_list', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_list_member_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('list_id', 'user_id')
    )
    op.create_index('ix_list_member_user_id', 'list_member', ['user_id'], unique=False)

    op.create_table('list_follow',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('list_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['list_id'], ['user_list.id'], name='fk_list_follow_list_id_user_list', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_list_follow_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'list_id')
    )
    op.create_index('ix_list_follow_list_id', 'list_follow', ['list_id'], unique=False)

    op.create_table('collection',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=False),
    sa.Column('slug', sa.String(length=64), nullable=False),
    sa.Column('name', sa.String(length=60), nullable=False),
    sa.Column('description', sa.String(length=200), nullable=True),
    sa.Column('cover_gif_url', sa.String(length=512), nullable=True),
    sa.Column('is_public', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('moderation_status', sa.String(length=16), server_default='visible', nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['user.id'], name='fk_collection_owner_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('slug', name='uq_collection_slug')
    )
    op.create_index('ix_collection_owner_id', 'collection', ['owner_id'], unique=False)

    op.create_table('collection_item',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('collection_id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('position', sa.Integer(), server_default='0', nullable=False),
    sa.Column('added_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['collection_id'], ['collection.id'], name='fk_collection_item_collection_id_collection', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_collection_item_post_id_post', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('collection_id', 'post_id', name='uq_collection_item_collection_id_post_id')
    )
    op.create_index('ix_collection_item_collection_id_position', 'collection_item', ['collection_id', 'position'], unique=False)
    op.create_index('ix_collection_item_post_id', 'collection_item', ['post_id'], unique=False)

    op.create_table('collection_follow',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('collection_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['collection_id'], ['collection.id'], name='fk_collection_follow_collection_id_collection', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_collection_follow_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'collection_id')
    )
    op.create_index('ix_collection_follow_collection_id', 'collection_follow', ['collection_id'], unique=False)

    op.create_table('content_report',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('reporter_id', sa.Integer(), nullable=False),
    sa.Column('target_type', sa.String(length=16), nullable=False),
    sa.Column('target_id', sa.Integer(), nullable=False),
    sa.Column('reason', sa.String(length=32), nullable=False),
    sa.Column('note', sa.String(length=300), nullable=True),
    sa.Column('status', sa.String(length=16), server_default='open', nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('decided_at', sa.DateTime(), nullable=True),
    sa.Column('decided_by_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['decided_by_id'], ['user.id'], name='fk_content_report_decided_by_id_user', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['reporter_id'], ['user.id'], name='fk_content_report_reporter_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('reporter_id', 'target_type', 'target_id', name='uq_content_report_reporter_id_target_type_target_id')
    )
    op.create_index('ix_content_report_target_type_target_id', 'content_report', ['target_type', 'target_id'], unique=False)
    op.create_index('ix_content_report_status', 'content_report', ['status'], unique=False)
    op.create_index('ix_content_report_decided_by_id', 'content_report', ['decided_by_id'], unique=False)

    with op.batch_alter_table('post', schema=None) as batch_op:
        batch_op.add_column(sa.Column('required_tier_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('sponsor_offer_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key('fk_post_required_tier_id_tier', 'tier', ['required_tier_id'], ['id'], ondelete='RESTRICT')
        batch_op.create_foreign_key('fk_post_sponsor_offer_id_offer', 'offer', ['sponsor_offer_id'], ['id'], ondelete='RESTRICT')
        batch_op.create_index('ix_post_required_tier_id', ['required_tier_id'], unique=False)
        batch_op.create_index('ix_post_sponsor_offer_id', ['sponsor_offer_id'], unique=False)


def downgrade():
    with op.batch_alter_table('post', schema=None) as batch_op:
        batch_op.drop_index('ix_post_sponsor_offer_id')
        batch_op.drop_index('ix_post_required_tier_id')
        batch_op.drop_constraint('fk_post_sponsor_offer_id_offer', type_='foreignkey')
        batch_op.drop_constraint('fk_post_required_tier_id_tier', type_='foreignkey')
        batch_op.drop_column('sponsor_offer_id')
        batch_op.drop_column('required_tier_id')

    op.drop_table('content_report')
    op.drop_table('collection_follow')
    op.drop_table('collection_item')
    op.drop_table('collection')
    op.drop_table('list_follow')
    op.drop_table('list_member')
    op.drop_table('user_list')
    op.drop_table('insight_week')
    op.drop_table('analytics_export')
    op.drop_table('rollup_post_day')
    op.drop_table('rollup_dirty')
    op.drop_table('rollup_day')
    op.drop_table('promoted_view')
    op.drop_table('pacing_slot')
    op.drop_table('sponsor_review')
    op.drop_table('offer')
    op.drop_table('campaign')
    op.drop_table('marketplace_profile')
    op.drop_table('tip')
    op.drop_table('subscription_period')
    op.drop_table('subscription')
    op.drop_table('tier')
    op.drop_table('audio_room_recap')
    op.drop_table('audio_room_token')
    op.drop_table('audio_room_signal')
    op.drop_table('audio_room_interest')
    op.drop_table('audio_room_chat')
    op.drop_table('audio_room_member')
    op.drop_table('audio_room')
    op.drop_table('user_topic')
    op.drop_table('analytics_event')
    op.drop_table('payment')
    op.drop_table('payment_method')
    op.drop_table('ledger_entry')
    op.drop_table('ledger_account')
    op.drop_table('stored_file')

    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('email_insights')
        batch_op.drop_column('created_at')
        batch_op.drop_column('brand_name')
        batch_op.drop_column('brand_status')
        batch_op.drop_column('creator_terms_at')
        batch_op.drop_column('is_creator')
