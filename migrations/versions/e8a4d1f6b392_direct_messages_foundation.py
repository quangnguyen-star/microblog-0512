"""direct messages foundation: conversations, messages, blocks, reports and the privacy setting

The legacy message table and user.last_message_read_time are left alone, so
the downgrade drops only what this revision created and the old private
messages are exactly as they were.

Revision ID: e8a4d1f6b392
Revises: c2f6a9d83e15
Create Date: 2026-12-06 14:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'e8a4d1f6b392'
down_revision = 'c2f6a9d83e15'
branch_labels = None
depends_on = None


legacy_message = sa.table(
    'message',
    sa.column('id', sa.Integer()),
    sa.column('sender_id', sa.Integer()),
    sa.column('recipient_id', sa.Integer()),
    sa.column('body', sa.String()),
    sa.column('timestamp', sa.DateTime()),
)
user = sa.table(
    'user',
    sa.column('id', sa.Integer()),
    sa.column('last_message_read_time', sa.DateTime()),
)
conversation = sa.table(
    'conversation',
    sa.column('id', sa.Integer()),
    sa.column('user_low_id', sa.Integer()),
    sa.column('user_high_id', sa.Integer()),
    sa.column('created_by_id', sa.Integer()),
    sa.column('created_at', sa.DateTime()),
    sa.column('last_message_at', sa.DateTime()),
)
participant = sa.table(
    'conversation_participant',
    sa.column('conversation_id', sa.Integer()),
    sa.column('user_id', sa.Integer()),
)
direct_message = sa.table(
    'direct_message',
    sa.column('conversation_id', sa.Integer()),
    sa.column('sender_id', sa.Integer()),
    sa.column('body', sa.String()),
    sa.column('created_at', sa.DateTime()),
    sa.column('seen_at', sa.DateTime()),
)


def backfill_conversations(bind):
    """One conversation per user pair, from the legacy messages.

    The rows come oldest first, so the first one seen for a pair gives
    created_by_id and created_at and the last one gives last_message_at.
    A message to oneself has no pair and is skipped.
    """
    pairs = {}
    legacy = bind.execute(
        sa.select(legacy_message.c.sender_id, legacy_message.c.recipient_id,
                  legacy_message.c.timestamp)
        .where(legacy_message.c.sender_id != legacy_message.c.recipient_id)
        .order_by(legacy_message.c.timestamp, legacy_message.c.id))
    for sender_id, recipient_id, sent_at in legacy:
        key = (min(sender_id, recipient_id), max(sender_id, recipient_id))
        if key in pairs:
            pairs[key]['last_message_at'] = sent_at
        else:
            pairs[key] = {
                'user_low_id': key[0],
                'user_high_id': key[1],
                'created_by_id': sender_id,
                'created_at': sent_at,
                'last_message_at': sent_at,
            }
    if not pairs:
        return
    bind.execute(sa.insert(conversation), list(pairs.values()))
    for column in (conversation.c.user_low_id, conversation.c.user_high_id):
        bind.execute(sa.insert(participant).from_select(
            ['conversation_id', 'user_id'],
            sa.select(conversation.c.id, column)))


def backfill_messages(bind):
    """One direct message per legacy message, with its original timestamp.

    A legacy message is unread only when it is newer than the recipient's
    last_message_read_time (or that is NULL). Otherwise seen_at is that read
    time, which is what the old unread count amounted to.
    """
    sender = legacy_message.c.sender_id
    recipient = legacy_message.c.recipient_id
    read_time = user.c.last_message_read_time
    low = sa.case((sender < recipient, sender), else_=recipient)
    high = sa.case((sender < recipient, recipient), else_=sender)
    seen_at = sa.case(
        (sa.or_(read_time.is_(None), legacy_message.c.timestamp > read_time),
         sa.null()),
        else_=read_time)
    source = (
        sa.select(conversation.c.id, sender, legacy_message.c.body,
                  legacy_message.c.timestamp, seen_at)
        .select_from(
            legacy_message
            .join(conversation, sa.and_(conversation.c.user_low_id == low,
                                        conversation.c.user_high_id == high))
            .outerjoin(user, user.c.id == recipient))
        .where(sender != recipient)
        .order_by(legacy_message.c.timestamp, legacy_message.c.id))
    bind.execute(sa.insert(direct_message).from_select(
        ['conversation_id', 'sender_id', 'body', 'created_at', 'seen_at'],
        source))


def upgrade():
    op.create_table('conversation',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_low_id', sa.Integer(), nullable=False),
    sa.Column('user_high_id', sa.Integer(), nullable=False),
    sa.Column('created_by_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('last_message_at', sa.DateTime(), nullable=True),
    sa.CheckConstraint('user_low_id < user_high_id', name='ck_conversation_user_low_id_lt_user_high_id'),
    sa.ForeignKeyConstraint(['created_by_id'], ['user.id'], name='fk_conversation_created_by_id_user'),
    sa.ForeignKeyConstraint(['user_high_id'], ['user.id'], name='fk_conversation_user_high_id_user'),
    sa.ForeignKeyConstraint(['user_low_id'], ['user.id'], name='fk_conversation_user_low_id_user'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_low_id', 'user_high_id', name='uq_conversation_user_low_id_user_high_id')
    )

    with op.batch_alter_table('conversation', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_conversation_last_message_at'), ['last_message_at'], unique=False)

    op.create_table('conversation_participant',
    sa.Column('conversation_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('cleared_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversation.id'], name='fk_conversation_participant_conversation_id_conversation'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_conversation_participant_user_id_user'),
    sa.PrimaryKeyConstraint('conversation_id', 'user_id')
    )

    op.create_table('direct_message',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('conversation_id', sa.Integer(), nullable=False),
    sa.Column('sender_id', sa.Integer(), nullable=False),
    sa.Column('body', sa.String(length=1000), server_default='', nullable=False),
    sa.Column('gif_url', sa.String(length=512), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('seen_at', sa.DateTime(), nullable=True),
    sa.Column('deleted_at', sa.DateTime(), nullable=True),
    sa.Column('deleted_by_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['conversation_id'], ['conversation.id'], name='fk_direct_message_conversation_id_conversation'),
    sa.ForeignKeyConstraint(['deleted_by_id'], ['user.id'], name='fk_direct_message_deleted_by_id_user'),
    sa.ForeignKeyConstraint(['sender_id'], ['user.id'], name='fk_direct_message_sender_id_user'),
    sa.PrimaryKeyConstraint('id')
    )

    with op.batch_alter_table('direct_message', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_direct_message_conversation_id'), ['conversation_id'], unique=False)
        batch_op.create_index('ix_direct_message_conversation_id_created_at', ['conversation_id', 'created_at'], unique=False)
        batch_op.create_index('ix_direct_message_sender_id_created_at', ['sender_id', 'created_at'], unique=False)

    op.create_table('direct_message_image',
    sa.Column('message_id', sa.Integer(), nullable=False),
    sa.Column('mime', sa.String(length=32), nullable=False),
    sa.Column('width', sa.Integer(), nullable=False),
    sa.Column('height', sa.Integer(), nullable=False),
    sa.Column('data', sa.LargeBinary(), nullable=False),
    sa.ForeignKeyConstraint(['message_id'], ['direct_message.id'], name='fk_direct_message_image_message_id_direct_message', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('message_id')
    )

    op.create_table('user_block',
    sa.Column('blocker_id', sa.Integer(), nullable=False),
    sa.Column('blocked_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['blocked_id'], ['user.id'], name='fk_user_block_blocked_id_user'),
    sa.ForeignKeyConstraint(['blocker_id'], ['user.id'], name='fk_user_block_blocker_id_user'),
    sa.PrimaryKeyConstraint('blocker_id', 'blocked_id')
    )

    op.create_table('message_decision',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('message_id', sa.Integer(), nullable=True),
    sa.Column('moderator_id', sa.Integer(), nullable=False),
    sa.Column('action', sa.String(length=16), nullable=False),
    sa.Column('reason', sa.String(length=32), nullable=True),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['message_id'], ['direct_message.id'], name='fk_message_decision_message_id_direct_message'),
    sa.ForeignKeyConstraint(['moderator_id'], ['user.id'], name='fk_message_decision_moderator_id_user'),
    sa.PrimaryKeyConstraint('id')
    )

    op.create_table('message_report',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('message_id', sa.Integer(), nullable=True),
    sa.Column('reporter_id', sa.Integer(), nullable=False),
    sa.Column('reason', sa.String(length=32), nullable=False),
    sa.Column('note', sa.String(length=300), nullable=True),
    sa.Column('status', sa.String(length=16), server_default='open', nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('decided_at', sa.DateTime(), nullable=True),
    sa.Column('decision_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['decision_id'], ['message_decision.id'], name='fk_message_report_decision_id_message_decision'),
    sa.ForeignKeyConstraint(['message_id'], ['direct_message.id'], name='fk_message_report_message_id_direct_message'),
    sa.ForeignKeyConstraint(['reporter_id'], ['user.id'], name='fk_message_report_reporter_id_user'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('reporter_id', 'message_id', name='uq_message_report_reporter_id_message_id')
    )

    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('message_privacy', sa.String(length=16), server_default='follow_back', nullable=False))

    bind = op.get_bind()
    backfill_conversations(bind)
    backfill_messages(bind)


def downgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('message_privacy')

    op.drop_table('message_report')
    op.drop_table('message_decision')
    op.drop_table('user_block')
    op.drop_table('direct_message_image')

    with op.batch_alter_table('direct_message', schema=None) as batch_op:
        batch_op.drop_index('ix_direct_message_sender_id_created_at')
        batch_op.drop_index('ix_direct_message_conversation_id_created_at')
        batch_op.drop_index(batch_op.f('ix_direct_message_conversation_id'))

    op.drop_table('direct_message')
    op.drop_table('conversation_participant')

    with op.batch_alter_table('conversation', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_conversation_last_message_at'))

    op.drop_table('conversation')
