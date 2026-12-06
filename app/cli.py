import os
from flask import Blueprint
import click
from sqlalchemy.exc import SQLAlchemyError
from app import jobs as job_registry
from app.events.jobs import run_events_job
from app.legacy_import import ImportFileError, run_import
from app.messaging.retention import purge_messages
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


@jobs.command('list')
def jobs_list():
    """List the registered background jobs."""
    for entry in job_registry.list_jobs():
        click.echo(entry)


@jobs.command('run')
@click.argument('name')
def jobs_run(name):
    """Run one background job once, now."""
    if name not in job_registry.list_jobs():
        click.echo(f'Error: there is no job named {name}', err=True)
        raise click.exceptions.Exit(2)
    result = job_registry.run_job(name)
    if result is None:
        click.echo(f'{name}: no result (it returned nothing, or another '
                   'runner holds it)')
    echo_result(result)


@bp.cli.command('backfill-tags')
def backfill_tags_command():
    """Tag every post that has no tags yet."""
    from app.feed import tags as feed_tags
    echo_result(feed_tags.backfill_tags())
