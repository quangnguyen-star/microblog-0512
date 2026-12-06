"""Content warnings an admin sets on or removes from any post.

Both functions commit once and raise PostExtError. The author gets a notice,
unless the admin is the author, and an audit row is written for each change.
Nothing here uses request or current_user, and messages use lazy_gettext.
"""
from flask_babel import lazy_gettext as _l
from app import db
from app.models import AuditLog, Notice
from app.posts_ext import PostExtError, refuse_nul

CONTENT_WARNING_MAX = 60


def clean_warning(text):
    """The trimmed warning, None for a blank one (which removes the warning),
    or a 400 for a non-text, NUL-bearing or long one."""
    if not isinstance(text, str):
        raise PostExtError(
            400, _l('Write a content warning, or remove it.'))
    refuse_nul(text)
    warning = text.strip()
    if len(warning) > CONTENT_WARNING_MAX:
        raise PostExtError(400, _l(
            'A content warning can be at most %(max)s characters.',
            max=CONTENT_WARNING_MAX))
    return warning or None


def set_content_warning(admin, post, text):
    """Put `text` on the post as its content warning, or remove the warning
    when `text` is None or blank, and return the post.

    Only an admin may, else 403. A change that leaves the post as it is (the
    same text, or removing a warning that is not there) writes nothing.
    """
    if not getattr(admin, 'is_admin', False):
        raise PostExtError(403, _l('Only admins can change content warnings.'))
    warning = None if text is None else clean_warning(text)
    if warning == post.content_warning:
        return post
    notify = post.user_id != admin.id
    if warning is None:
        if notify:
            Notice.send(post.author, 'content_warning_removed', post=post)
        AuditLog.record(admin, 'content_warning_removed', post=post,
                        text=post.content_warning)
    else:
        if notify:
            Notice.send(post.author, 'content_warning_added', post=post,
                        text=warning)
        AuditLog.record(admin, 'content_warning_added', post=post,
                        text=warning)
    # Set last: a flush between this and the commit would take the post out of
    # session.dirty before the commit hooks look at it.
    post.content_warning = warning
    db.session.commit()
    return post
