"""ai moderation foundation: rubric versions, scores, rescore batches, call log and usage

The decision table gains three nullable columns that remember which AI score a
moderator saw and whether the decision agreed with it. Nothing existing is
rewritten, so the downgrade drops only what this revision created.

Revision ID: f3b8c2e47a19
Revises: e8a4d1f6b392
Create Date: 2026-12-06 16:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'f3b8c2e47a19'
down_revision = 'e8a4d1f6b392'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('rubric_version',
    sa.Column('id', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('created_by_id', sa.Integer(), nullable=True),
    sa.Column('criteria_json', sa.Text(), nullable=False),
    sa.ForeignKeyConstraint(['created_by_id'], ['user.id'], name='fk_rubric_version_created_by_id_user'),
    sa.PrimaryKeyConstraint('id')
    )

    op.create_table('rescore_batch',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('rubric_version_id', sa.Integer(), nullable=False),
    sa.Column('requested_limit', sa.Integer(), nullable=False),
    sa.Column('total', sa.Integer(), server_default='0', nullable=False),
    sa.Column('skipped', sa.Integer(), server_default='0', nullable=False),
    sa.Column('status', sa.String(length=12), server_default='running', nullable=False),
    sa.Column('created_by_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['created_by_id'], ['user.id'], name='fk_rescore_batch_created_by_id_user'),
    sa.ForeignKeyConstraint(['rubric_version_id'], ['rubric_version.id'], name='fk_rescore_batch_rubric_version_id_rubric_version'),
    sa.PrimaryKeyConstraint('id')
    )

    op.create_table('moderation_score',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('rubric_version_id', sa.Integer(), nullable=False),
    sa.Column('prompt_version', sa.String(length=16), nullable=False),
    sa.Column('source', sa.String(length=8), nullable=False),
    sa.Column('batch_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=12), server_default='queued', nullable=False),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('next_attempt_at', sa.DateTime(), nullable=True),
    sa.Column('lease_until', sa.DateTime(), nullable=True),
    sa.Column('suggestion', sa.String(length=8), nullable=True),
    sa.Column('max_score', sa.Integer(), nullable=True),
    sa.Column('dropped_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('criteria_json', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('scored_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['batch_id'], ['rescore_batch.id'], name='fk_moderation_score_batch_id_rescore_batch'),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_moderation_score_post_id_post'),
    sa.ForeignKeyConstraint(['rubric_version_id'], ['rubric_version.id'], name='fk_moderation_score_rubric_version_id_rubric_version'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('post_id', 'rubric_version_id', name='uq_moderation_score_post_id_rubric_version_id')
    )

    with op.batch_alter_table('moderation_score', schema=None) as batch_op:
        batch_op.create_index('ix_moderation_score_status_next_attempt_at', ['status', 'next_attempt_at'], unique=False)

    op.create_table('ai_call_log',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('kind', sa.String(length=8), nullable=False),
    sa.Column('score_id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('rubric_version_id', sa.Integer(), nullable=False),
    sa.Column('prompt_version', sa.String(length=16), nullable=False),
    sa.Column('duration_ms', sa.Integer(), nullable=False),
    sa.Column('prompt_tokens', sa.Integer(), nullable=True),
    sa.Column('output_tokens', sa.Integer(), nullable=True),
    sa.Column('http_status', sa.Integer(), nullable=True),
    sa.Column('outcome', sa.String(length=24), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )

    op.create_table('ai_usage',
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('calls', sa.Integer(), server_default='0', nullable=False),
    sa.PrimaryKeyConstraint('day')
    )

    with op.batch_alter_table('decision', schema=None) as batch_op:
        batch_op.add_column(sa.Column('ai_score_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('ai_suggestion', sa.String(length=8), nullable=True))
        batch_op.add_column(sa.Column('ai_agreed', sa.Boolean(), nullable=True))
        batch_op.create_foreign_key('fk_decision_ai_score_id_moderation_score', 'moderation_score', ['ai_score_id'], ['id'])


def downgrade():
    with op.batch_alter_table('decision', schema=None) as batch_op:
        batch_op.drop_constraint('fk_decision_ai_score_id_moderation_score', type_='foreignkey')
        batch_op.drop_column('ai_agreed')
        batch_op.drop_column('ai_suggestion')
        batch_op.drop_column('ai_score_id')

    op.drop_table('ai_usage')
    op.drop_table('ai_call_log')

    with op.batch_alter_table('moderation_score', schema=None) as batch_op:
        batch_op.drop_index('ix_moderation_score_status_next_attempt_at')

    op.drop_table('moderation_score')
    op.drop_table('rescore_batch')
    op.drop_table('rubric_version')
