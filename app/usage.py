"""Atomic usage counters: the platform card fills in the bodies."""


def reserve(scope, subject_id, cap, window):
    """Count one use of `scope` by `subject_id` in the current `window`
    (hour, day or month, in UTC) and return True, or return False without
    counting when `cap` is already reached."""
    raise NotImplementedError


def used(scope, subject_id, window):
    """How many uses of `scope` by `subject_id` the current `window` has."""
    raise NotImplementedError
