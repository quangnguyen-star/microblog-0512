"""admin role and hidden posts

Revision ID: a7c3e91d4b06
Revises: 5d2f8a1c9e47
Create Date: 2026-12-05 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a7c3e91d4b06'
down_revision = '5d2f8a1c9e47'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('is_admin', sa.Boolean(), server_default=sa.false(), nullable=False))

    with op.batch_alter_table('post', schema=None) as batch_op:
        batch_op.add_column(sa.Column('hidden', sa.Boolean(), server_default=sa.false(), nullable=False))

    user = sa.table('user', sa.column('id', sa.Integer()), sa.column('is_admin', sa.Boolean()))
    bind = op.get_bind()
    first_user_id = bind.execute(sa.select(sa.func.min(user.c.id))).scalar()
    if first_user_id is not None:
        bind.execute(user.update().where(user.c.id == first_user_id).values(is_admin=True))


def downgrade():
    with op.batch_alter_table('post', schema=None) as batch_op:
        batch_op.drop_column('hidden')

    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('is_admin')
