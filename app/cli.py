import os
from flask import Blueprint, current_app
import click
from sqlalchemy.exc import SQLAlchemyError
from app import jobs as job_registry
from app.events.jobs import run_events_job
from app.legacy_import import ImportFileError, run_import
from app.messaging.retention import purge_messages
from app.models import Post
from app.moderation.scoring import run_scoring_tick
from app.moderation.sweep import run_sweep

bp = Blueprint('cli', __name__, cli_group=None)


@bp.cli.group()
def translate():
    """Translation and localization commands."""
    pass


@translate.command()
@click.argument('lang')
def init(lang):
    """Initialize a new language."""
    if os.system('pybabel extract -F babel.cfg -k _l -o messages.pot .'):
        raise RuntimeError('extract command failed')
    if os.system(
            'pybabel init -i messages.pot -d app/translations -l ' + lang):
        raise RuntimeError('init command failed')
    os.remove('messages.pot')


@translate.command()
def update():
    """Update all languages."""
    if os.system('pybabel extract -F babel.cfg -k _l -o messages.pot .'):
        raise RuntimeError('extract command failed')
    if os.system('pybabel update -i messages.pot -d app/translations'):
        raise RuntimeError('update command failed')
    os.remove('messages.pot')


@translate.command()
def compile():
    """Compile all languages."""
    if os.system('pybabel compile -d app/translations'):
        raise RuntimeError('compile command failed')


def describe_failure(exc):
    """Name a database error without the statement or its parameters."""
    cause = getattr(exc, 'orig', None) or exc
    lines = str(cause).splitlines()
    name = type(cause).__name__
    return f'{name}: {lines[0]}' if lines else name


@bp.cli.command('import-legacy')
@click.argument('path')
@click.option('--dry-run', is_flag=True,
              help='Report what would happen and write nothing.')
@click.option('--verbose', is_flag=True,
              help='Also list the rows that were created.')
def import_legacy(path, dry_run, verbose):
    """Import users and posts from a legacy CSV file."""
    try:
        report = run_import(path, dry_run)
    except ImportFileError as exc:
        click.echo(f'Error: {exc}', err=True)
        raise click.exceptions.Exit(2)
    except SQLAlchemyError as exc:
        click.echo('Error: the legacy import failed and nothing was '
                   f'written ({describe_failure(exc)})', err=True)
        raise click.exceptions.Exit(1)
    if report.mode == 'dry-run':
        click.echo('legacy import \u2014 DRY RUN, nothing written')
    else:
        click.echo('legacy import \u2014 APPLIED')
    for label, counts in (('users', report.users), ('posts', report.posts)):
        click.echo(f"{label}: {counts['created']} created, "
                   f"{counts['skipped']} skipped, "
                   f"{counts['rejected']} rejected")
    for row in report.rows:
        if row.outcome == 'created' and not verbose:
            continue
        line = f'line {row.line}  {row.kind}  {row.outcome}'
        click.echo(f'{line}  {row.reason}' if row.reason else line)


@bp.cli.command('moderation-sweep')
def moderation_sweep():
    """Flag and escalate overdue reports and clear expired posting blocks."""
    for name, count in run_sweep().items():
        click.echo(f'{name}: {count}')


@bp.cli.command('events-job')
def events_job():
    """End past events, promote waitlists and send event reminders."""
    for name, count in run_events_job().items():
        click.echo(f'{name}: {count}')


@bp.cli.command('purge-messages')
def purge_messages_command():
    """Purge direct messages past the retention period and the empty
    conversations they leave."""
    for name, count in purge_messages().items():
        click.echo(f'{name}: {count}')


@bp.cli.command('reindex-posts')
def reindex_posts():
    """Rewrite the search document of every post. It MUST run once after a
    deploy that changes what a post's document holds: the search leaves out
    every post whose document does not say whether it is subscriber-only, so
    until it has run, search returns nothing for the posts indexed before
    that deploy. It works through the posts in batches of REINDEX_BATCH, and
    an Elasticsearch error stops only the batch it met: the other batches are
    still written, each failed batch is listed at the end and the exit code is
    1. Run it again to write what is missing."""
    if not current_app.elasticsearch:
        click.echo('Error: Elasticsearch is not configured', err=True)
        raise click.exceptions.Exit(1)
    indexed, failures = Post.reindex()
    echo_result({'posts_reindexed': indexed})
    for first_id, last_id, error in failures:
        click.echo(f'Error: posts {first_id} to {last_id} were not fully '
                   f'indexed ({error})', err=True)
    if failures:
        click.echo(f'Error: {len(failures)} batch(es) failed; run '
                   'flask reindex-posts again', err=True)
        raise click.exceptions.Exit(1)


@bp.cli.command('moderation-score')
def moderation_score():
    """Run the AI scoring assistant once over the reported posts."""
    for name, count in run_scoring_tick().items():
        click.echo(f'{name}: {count}')


def echo_result(result):
    """Print what a job or a backfill returned: a dict as `name: count`
    lines, anything else as it is."""
    if isinstance(result, dict):
        for name, count in result.items():
            click.echo(f'{name}: {count}')
    elif result is not None:
        click.echo(result)


@bp.cli.group()
def jobs():
    """Background job commands."""
    pass


def echo_time(moment):
    """A job_run time as UTC to the second, or `-` when there is none."""
    return moment.strftime('%Y-%m-%dT%H:%M:%SZ') if moment else '-'


@jobs.command('list')
def jobs_list():
    """List the registered background jobs with their interval in seconds (0:
    it does not run on its own) and how the last run went."""
    for job in job_registry.job_report(current_app):
        click.echo(
            f"{job['name']}  interval={job['seconds']}  "
            f"last_started={echo_time(job['last_started_at'])}  "
            f"last_finished={echo_time(job['last_finished_at'])}  "
            f"last_error={job['last_error'] or '-'}")


@jobs.command('run')
@click.argument('name')
def jobs_run(name):
    """Run one background job once, now, whatever its interval."""
    if name not in job_registry.list_jobs():
        click.echo(f'Error: there is no job named {name}', err=True)
        raise click.exceptions.Exit(2)
    try:
        ran, result = job_registry.attempt_job(name)
    except Exception as exc:
        click.echo(f'{name}: failed ({type(exc).__name__})', err=True)
        raise click.exceptions.Exit(1)
    if not ran:
        click.echo(f'{name}: not run, another runner holds it')
    elif not result:
        click.echo(f'{name}: done, it returned no counts')
    else:
        echo_result(result)


@bp.cli.command('backfill-tags')
def backfill_tags_command():
    """Tag every post that has no tags yet."""
    from app.feed import tags as feed_tags
    echo_result(feed_tags.backfill_tags())
