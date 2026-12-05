"""user country and post gif url

Revision ID: d3f1a8b25c70
Revises: a7c3e91d4b06
Create Date: 2026-12-05 14:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd3f1a8b25c70'
down_revision = 'a7c3e91d4b06'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('country', sa.String(length=2), nullable=True))

    with op.batch_alter_table('post', schema=None) as batch_op:
        batch_op.add_column(sa.Column('gif_url', sa.String(length=512), nullable=True))


def downgrade():
    with op.batch_alter_table('post', schema=None) as batch_op:
        batch_op.drop_column('gif_url')

    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('country')
