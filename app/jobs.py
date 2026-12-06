"""The background job registry and its scheduler: the platform card fills in
the bodies. start_job_scheduler is the one that must not raise meanwhile,
because create_app calls it."""


def register_job(name, fn, seconds):
    """Register `fn(now=None)` to run every `seconds` under `name`."""
    raise NotImplementedError


def run_job(name, now=None):
    """Run the job once and return what it returned, or None when another
    runner holds its lease. The caller checks the name against list_jobs()
    first; a KeyError raised inside a job is the job's own."""
    raise NotImplementedError


def list_jobs():
    """The names of the registered jobs."""
    raise NotImplementedError


def start_job_scheduler(app):
    """Start the one scheduler thread of this process. It does nothing until
    the platform card gives it a body."""
    return None
