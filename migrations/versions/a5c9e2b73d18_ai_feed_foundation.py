"""ai feed and creators foundation: tags, likes, mutes, for you, digests, articles, agents, practice

One revision for every table and column the epic's cards build on. The user
and post tables gain columns, the post table gains a foreign key to article
(article already points back at post through its companion post), and nothing
existing is rewritten, so the downgrade drops only what this revision created.

Revision ID: a5c9e2b73d18
Revises: f3b8c2e47a19
Create Date: 2026-12-07 09:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'a5c9e2b73d18'
down_revision = 'f3b8c2e47a19'
branch_labels = None
depends_on = None


# ON DELETE of every foreign key this revision adds, decided once here and
# mirrored in app/models.py (the precedent is post.event_id, SET NULL):
#
#   CASCADE   a row that means nothing without its parent: post_like, post_tag,
#             post_edit, post_translation, for_you_entry (post or user);
#             tag_follow, muted_term, user_mute, affinity, for_you_run, digest,
#             content_plan, author_cadence, practice_room (user); trending_entry,
#             tag_summary and the tag side of post_tag, tag_follow, article_tag;
#             digest_link, digest_open, digest_click (digest); article,
#             article_slug, article_revision, article_tag, article_view,
#             article_read, article_cta_click (author or article); agent (owner
#             and bot user); agent_draft (agent); practice_turn,
#             practice_report, practice_share (room).
#   SET NULL  a nullable pointer that must outlive its target: digest_link.post_id,
#             agent_draft.post_id, article.companion_post_id, post.article_id,
#             tag.trend_blocked_by_id, cta_domain.added_by_id,
#             gemini_call.user_id, user.owner_id.
#
# A hard DELETE of a post or a user therefore never trips a foreign key check
# on the tables below. post.user_id and the other keys of earlier revisions are
# left as they were.
#
# PostgreSQL does not index a foreign key column, so the ones the app filters
# by or deletes through and that do not lead a primary key get a named index
# here: for_you_entry.post_id, digest_link.post_id, agent_draft.post_id,
# user_mute.muted_user_id, tag_follow.tag_id, trending_entry.tag_id,
# tag.trend_blocked_by_id, cta_domain.added_by_id, and gemini_call.created_at.
# usage_counter.bucket holds 32 characters so a window-prefixed key such as
# hour:2026-12-07T09 fits; SQLite does not enforce the length, PostgreSQL does.
#
# Every NOT NULL timestamp has a CURRENT_TIMESTAMP server default, like every
# other defaulted column, so a raw INSERT that leaves it out still works.
# article.title holds 200 characters while the companion post body holds only
# what Post.body does, so the article service caps a title at 120.
# job_run.last_error, digest.error and agent.paused_reason are Text so a caller
# that forgets to cut a message cannot raise on PostgreSQL.


def upgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('timezone', sa.String(length=64), server_default='UTC', nullable=False))
        batch_op.add_column(sa.Column('preferred_language', sa.String(length=8), nullable=True))
        batch_op.add_column(sa.Column('show_cw_always', sa.Boolean(), server_default=sa.false(), nullable=False))
        batch_op.add_column(sa.Column('digest_enabled', sa.Boolean(), server_default=sa.false(), nullable=False))
        batch_op.add_column(sa.Column('digest_day', sa.Integer(), server_default='1', nullable=False))
        batch_op.add_column(sa.Column('practice_quota', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('is_bot', sa.Boolean(), server_default=sa.false(), nullable=False))
        batch_op.add_column(sa.Column('owner_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('avatar_gif_url', sa.String(length=512), nullable=True))
        batch_op.create_foreign_key('fk_user_owner_id_user', 'user', ['owner_id'], ['id'], ondelete='SET NULL')

    op.create_table('gemini_call',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('feature', sa.String(length=32), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('prompt_version', sa.String(length=16), nullable=True),
    sa.Column('duration_ms', sa.Integer(), nullable=False),
    sa.Column('prompt_tokens', sa.Integer(), nullable=True),
    sa.Column('output_tokens', sa.Integer(), nullable=True),
    sa.Column('http_status', sa.Integer(), nullable=True),
    sa.Column('outcome', sa.String(length=24), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_gemini_call_user_id_user', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_gemini_call_created_at', 'gemini_call', ['created_at'], unique=False)

    op.create_table('usage_counter',
    sa.Column('scope', sa.String(length=32), nullable=False),
    sa.Column('subject_id', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('bucket', sa.String(length=32), nullable=False),
    sa.Column('count', sa.Integer(), server_default='0', nullable=False),
    sa.PrimaryKeyConstraint('scope', 'subject_id', 'bucket')
    )

    op.create_table('job_run',
    sa.Column('name', sa.String(length=32), nullable=False),
    sa.Column('locked_until', sa.DateTime(), nullable=True),
    sa.Column('last_started_at', sa.DateTime(), nullable=True),
    sa.Column('last_finished_at', sa.DateTime(), nullable=True),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.PrimaryKeyConstraint('name')
    )

    op.create_table('post_like',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_post_like_post_id_post', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_post_like_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'post_id')
    )
    op.create_index('ix_post_like_post_id', 'post_like', ['post_id'], unique=False)

    op.create_table('user_mute',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('muted_user_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['muted_user_id'], ['user.id'], name='fk_user_mute_muted_user_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_user_mute_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'muted_user_id')
    )
    op.create_index('ix_user_mute_muted_user_id', 'user_mute', ['muted_user_id'], unique=False)

    op.create_table('tag',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=30), nullable=False),
    sa.Column('trend_blocked_at', sa.DateTime(), nullable=True),
    sa.Column('trend_blocked_by_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['trend_blocked_by_id'], ['user.id'], name='fk_tag_trend_blocked_by_id_user', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('name', name='uq_tag_name')
    )
    op.create_index('ix_tag_trend_blocked_by_id', 'tag', ['trend_blocked_by_id'], unique=False)

    op.create_table('post_tag',
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('tag_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_post_tag_post_id_post', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tag_id'], ['tag.id'], name='fk_post_tag_tag_id_tag', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('post_id', 'tag_id')
    )
    op.create_index('ix_post_tag_tag_id', 'post_tag', ['tag_id'], unique=False)

    op.create_table('tag_follow',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('tag_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['tag_id'], ['tag.id'], name='fk_tag_follow_tag_id_tag', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_tag_follow_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'tag_id')
    )
    op.create_index('ix_tag_follow_tag_id', 'tag_follow', ['tag_id'], unique=False)

    op.create_table('muted_term',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=8), nullable=False),
    sa.Column('value', sa.String(length=50), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_muted_term_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_id', 'kind', 'value', name='uq_muted_term_user_id_kind_value')
    )

    op.create_table('trending_entry',
    sa.Column('rank', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('tag_id', sa.Integer(), nullable=False),
    sa.Column('score', sa.Float(), nullable=False),
    sa.Column('post_count', sa.Integer(), nullable=False),
    sa.Column('computed_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['tag_id'], ['tag.id'], name='fk_trending_entry_tag_id_tag', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('rank')
    )
    op.create_index('ix_trending_entry_tag_id', 'trending_entry', ['tag_id'], unique=False)

    op.create_table('tag_summary',
    sa.Column('tag_id', sa.Integer(), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('generated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['tag_id'], ['tag.id'], name='fk_tag_summary_tag_id_tag', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('tag_id')
    )

    op.create_table('affinity',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=8), nullable=False),
    sa.Column('ref_id', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('score', sa.Float(), server_default='0', nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_affinity_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'kind', 'ref_id')
    )

    op.create_table('for_you_entry',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('rank', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('score', sa.Float(), nullable=False),
    sa.Column('factor', sa.String(length=8), nullable=False),
    sa.Column('factor_ref', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_for_you_entry_post_id_post', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_for_you_entry_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'rank')
    )
    op.create_index('ix_for_you_entry_post_id', 'for_you_entry', ['post_id'], unique=False)

    op.create_table('for_you_run',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('computed_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_for_you_run_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id')
    )

    op.create_table('digest',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('week_key', sa.String(length=8), nullable=False),
    sa.Column('token', sa.String(length=64), nullable=False),
    sa.Column('status', sa.String(length=10), server_default='sending', nullable=False),
    sa.Column('summary_status', sa.String(length=16), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('sent_at', sa.DateTime(), nullable=True),
    sa.Column('unsubscribed_at', sa.DateTime(), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_digest_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('token', name='uq_digest_token'),
    sa.UniqueConstraint('user_id', 'week_key', name='uq_digest_user_id_week_key')
    )

    op.create_table('digest_link',
    sa.Column('digest_id', sa.Integer(), nullable=False),
    sa.Column('n', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('url', sa.String(length=1024), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['digest_id'], ['digest.id'], name='fk_digest_link_digest_id_digest', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_digest_link_post_id_post', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('digest_id', 'n')
    )
    op.create_index('ix_digest_link_post_id', 'digest_link', ['post_id'], unique=False)

    op.create_table('digest_open',
    sa.Column('digest_id', sa.Integer(), nullable=False),
    sa.Column('opened_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['digest_id'], ['digest.id'], name='fk_digest_open_digest_id_digest', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('digest_id')
    )

    op.create_table('digest_click',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('digest_id', sa.Integer(), nullable=False),
    sa.Column('link_n', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('counted', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.ForeignKeyConstraint(['digest_id'], ['digest.id'], name='fk_digest_click_digest_id_digest', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_digest_click_digest_id'), 'digest_click', ['digest_id'], unique=False)

    op.create_table('article',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('author_id', sa.Integer(), nullable=False),
    sa.Column('title', sa.String(length=200), server_default='', nullable=False),
    sa.Column('slug', sa.String(length=120), nullable=False),
    sa.Column('body_md', sa.Text(), server_default='', nullable=False),
    sa.Column('cover_gif_url', sa.String(length=512), nullable=True),
    sa.Column('status', sa.String(length=12), server_default='draft', nullable=False),
    sa.Column('scheduled_for', sa.DateTime(), nullable=True),
    sa.Column('published_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('updated_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('cta_heading', sa.String(length=80), nullable=True),
    sa.Column('cta_text', sa.String(length=300), nullable=True),
    sa.Column('cta_label', sa.String(length=40), nullable=True),
    sa.Column('cta_url', sa.String(length=512), nullable=True),
    sa.Column('cta_token', sa.String(length=64), nullable=True),
    sa.Column('companion_post_id', sa.Integer(), nullable=True),
    sa.Column('companion_held', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.ForeignKeyConstraint(['author_id'], ['user.id'], name='fk_article_author_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['companion_post_id'], ['post.id'], name='fk_article_companion_post_id_post', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('slug', name='uq_article_slug')
    )
    op.create_index(op.f('ix_article_author_id'), 'article', ['author_id'], unique=False)
    op.create_index(op.f('ix_article_companion_post_id'), 'article', ['companion_post_id'], unique=False)

    op.create_table('article_slug',
    sa.Column('slug', sa.String(length=120), nullable=False),
    sa.Column('article_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['article_id'], ['article.id'], name='fk_article_slug_article_id_article', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('slug')
    )
    op.create_index(op.f('ix_article_slug_article_id'), 'article_slug', ['article_id'], unique=False)

    op.create_table('article_revision',
    sa.Column('article_id', sa.Integer(), nullable=False),
    sa.Column('number', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('title', sa.String(length=200), server_default='', nullable=False),
    sa.Column('body_md', sa.Text(), server_default='', nullable=False),
    sa.Column('cover_gif_url', sa.String(length=512), nullable=True),
    sa.Column('cta_json', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['article_id'], ['article.id'], name='fk_article_revision_article_id_article', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('article_id', 'number')
    )

    op.create_table('article_tag',
    sa.Column('article_id', sa.Integer(), nullable=False),
    sa.Column('tag_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['article_id'], ['article.id'], name='fk_article_tag_article_id_article', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['tag_id'], ['tag.id'], name='fk_article_tag_tag_id_tag', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('article_id', 'tag_id')
    )
    op.create_index('ix_article_tag_tag_id', 'article_tag', ['tag_id'], unique=False)

    op.create_table('cta_domain',
    sa.Column('domain', sa.String(length=255), nullable=False),
    sa.Column('added_by_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['added_by_id'], ['user.id'], name='fk_cta_domain_added_by_id_user', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('domain')
    )
    op.create_index('ix_cta_domain_added_by_id', 'cta_domain', ['added_by_id'], unique=False)

    op.create_table('content_plan',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('brief', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('ideas_json', sa.Text(), nullable=True),
    sa.Column('prompt_version', sa.String(length=16), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_content_plan_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_content_plan_user_id'), 'content_plan', ['user_id'], unique=False)

    op.create_table('author_cadence',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('per_week', sa.Integer(), nullable=False),
    sa.Column('weekdays_json', sa.Text(), server_default='[]', nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_author_cadence_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id')
    )

    op.create_table('article_view',
    sa.Column('article_id', sa.Integer(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('visitor_hash', sa.String(length=64), nullable=False),
    sa.ForeignKeyConstraint(['article_id'], ['article.id'], name='fk_article_view_article_id_article', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('article_id', 'day', 'visitor_hash')
    )

    op.create_table('article_read',
    sa.Column('article_id', sa.Integer(), nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('visitor_hash', sa.String(length=64), nullable=False),
    sa.ForeignKeyConstraint(['article_id'], ['article.id'], name='fk_article_read_article_id_article', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('article_id', 'day', 'visitor_hash')
    )

    op.create_table('article_cta_click',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('article_id', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['article_id'], ['article.id'], name='fk_article_cta_click_article_id_article', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_article_cta_click_article_id'), 'article_cta_click', ['article_id'], unique=False)

    op.create_table('agent',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('owner_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=64), nullable=False),
    sa.Column('persona', sa.String(length=500), server_default='', nullable=False),
    sa.Column('avoid_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('hashtags_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('schedule_json', sa.Text(), server_default='{}', nullable=False),
    sa.Column('mode', sa.String(length=8), server_default='human', nullable=False),
    sa.Column('status', sa.String(length=16), server_default='active', nullable=False),
    sa.Column('paused_reason', sa.Text(), nullable=True),
    sa.Column('cleared_at', sa.DateTime(), nullable=True),
    sa.Column('approved_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['owner_id'], ['user.id'], name='fk_agent_owner_id_user', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_agent_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_id', name='uq_agent_user_id')
    )
    op.create_index(op.f('ix_agent_owner_id'), 'agent', ['owner_id'], unique=False)

    op.create_table('agent_draft',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('agent_id', sa.Integer(), nullable=False),
    sa.Column('slot_key', sa.String(length=32), nullable=False),
    sa.Column('text', sa.Text(), server_default='', nullable=False),
    sa.Column('tags_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('based_on_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('mode_at_draft', sa.String(length=8), server_default='human', nullable=False),
    sa.Column('status', sa.String(length=16), server_default='drafting', nullable=False),
    sa.Column('edited', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=True),
    sa.Column('failures_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('expires_at', sa.DateTime(), nullable=True),
    sa.Column('decided_at', sa.DateTime(), nullable=True),
    sa.Column('deleted_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['agent_id'], ['agent.id'], name='fk_agent_draft_agent_id_agent', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_agent_draft_post_id_post', ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('agent_id', 'slot_key', name='uq_agent_draft_agent_id_slot_key')
    )
    op.create_index('ix_agent_draft_post_id', 'agent_draft', ['post_id'], unique=False)

    op.create_table('post_translation',
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('lang', sa.String(length=8), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_post_translation_post_id_post', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('post_id', 'lang')
    )

    op.create_table('post_edit',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('content_warning', sa.String(length=60), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name='fk_post_edit_post_id_post', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('post_id', 'version', name='uq_post_edit_post_id_version')
    )

    op.create_table('practice_room',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('role', sa.String(length=64), nullable=False),
    sa.Column('level', sa.String(length=16), nullable=False),
    sa.Column('skills_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('language', sa.String(length=8), nullable=False),
    sa.Column('length', sa.String(length=8), nullable=False),
    sa.Column('status', sa.String(length=12), server_default='open', nullable=False),
    sa.Column('plan_json', sa.Text(), nullable=True),
    sa.Column('plan_version', sa.String(length=16), nullable=True),
    sa.Column('prompt_version', sa.String(length=16), nullable=True),
    sa.Column('source', sa.String(length=4), server_default='ai', nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('last_activity_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('completed_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_practice_room_user_id_user', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_practice_room_user_id'), 'practice_room', ['user_id'], unique=False)

    op.create_table('practice_turn',
    sa.Column('room_id', sa.Integer(), nullable=False),
    sa.Column('number', sa.Integer(), autoincrement=False, nullable=False),
    sa.Column('speaker', sa.String(length=12), nullable=False),
    sa.Column('text', sa.Text(), server_default='', nullable=False),
    sa.Column('skill', sa.String(length=32), nullable=True),
    sa.Column('question_index', sa.Integer(), nullable=True),
    sa.Column('follow_up', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('quick', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('asked_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['room_id'], ['practice_room.id'], name='fk_practice_turn_room_id_practice_room', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('room_id', 'number')
    )

    op.create_table('practice_report',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('room_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=12), server_default='pending', nullable=False),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('overall', sa.Integer(), nullable=True),
    sa.Column('skills_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('strengths_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('improvements_json', sa.Text(), server_default='[]', nullable=False),
    sa.Column('prompt_version', sa.String(length=16), nullable=True),
    sa.Column('plan_version', sa.String(length=16), nullable=True),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.ForeignKeyConstraint(['room_id'], ['practice_room.id'], name='fk_practice_report_room_id_practice_room', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('room_id', name='uq_practice_report_room_id')
    )

    op.create_table('practice_share',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('room_id', sa.Integer(), nullable=False),
    sa.Column('token', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
    sa.Column('revoked_at', sa.DateTime(), nullable=True),
    sa.ForeignKeyConstraint(['room_id'], ['practice_room.id'], name='fk_practice_share_room_id_practice_room', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('token', name='uq_practice_share_token')
    )
    op.create_index(op.f('ix_practice_share_room_id'), 'practice_share', ['room_id'], unique=False)

    with op.batch_alter_table('post', schema=None) as batch_op:
        batch_op.add_column(sa.Column('content_warning', sa.String(length=60), nullable=True))
        batch_op.add_column(sa.Column('edited_at', sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column('article_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key('fk_post_article_id_article', 'article', ['article_id'], ['id'], ondelete='SET NULL')
        batch_op.create_index('ix_post_article_id', ['article_id'], unique=False)


def downgrade():
    with op.batch_alter_table('post', schema=None) as batch_op:
        batch_op.drop_index('ix_post_article_id')
        batch_op.drop_constraint('fk_post_article_id_article', type_='foreignkey')
        batch_op.drop_column('article_id')
        batch_op.drop_column('edited_at')
        batch_op.drop_column('content_warning')

    op.drop_table('practice_share')
    op.drop_table('practice_report')
    op.drop_table('practice_turn')
    op.drop_table('practice_room')
    op.drop_table('post_edit')
    op.drop_table('post_translation')
    op.drop_table('agent_draft')
    op.drop_table('agent')
    op.drop_table('article_cta_click')
    op.drop_table('article_read')
    op.drop_table('article_view')
    op.drop_table('author_cadence')
    op.drop_table('content_plan')
    op.drop_table('cta_domain')
    op.drop_table('article_tag')
    op.drop_table('article_revision')
    op.drop_table('article_slug')
    op.drop_table('article')
    op.drop_table('digest_click')
    op.drop_table('digest_open')
    op.drop_table('digest_link')
    op.drop_table('digest')
    op.drop_table('for_you_run')
    op.drop_table('for_you_entry')
    op.drop_table('affinity')
    op.drop_table('tag_summary')
    op.drop_table('trending_entry')
    op.drop_table('muted_term')
    op.drop_table('tag_follow')
    op.drop_table('post_tag')
    op.drop_table('tag')
    op.drop_table('user_mute')
    op.drop_table('post_like')
    op.drop_table('job_run')
    op.drop_table('usage_counter')
    op.drop_table('gemini_call')

    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_constraint('fk_user_owner_id_user', type_='foreignkey')
        batch_op.drop_column('avatar_gif_url')
        batch_op.drop_column('owner_id')
        batch_op.drop_column('is_bot')
        batch_op.drop_column('practice_quota')
        batch_op.drop_column('digest_day')
        batch_op.drop_column('digest_enabled')
        batch_op.drop_column('show_cw_always')
        batch_op.drop_column('preferred_language')
        batch_op.drop_column('timezone')
