from flask_babel import lazy_gettext as _l

REPORT_REASONS = ('spam', 'harassment', 'false_information', 'other')
REASON_LABELS = {
    'spam': _l('Spam'),
    'harassment': _l('Harassment'),
    'false_information': _l('False information'),
    'other': _l('Other'),
}
DECISION_ACTIONS = ('dismiss', 'remove', 'warn')
APPEAL_OUTCOMES = ('restore', 'uphold')

REPORT_NOTE_MAX = 300
APPEAL_NOTE_MAX = 500
AUTO_HIDE_REPORTS = 3
TARGET_HOURS = 48
ESCALATE_HOURS = 96
APPEAL_WINDOW_DAYS = 7
WARN_LIMIT = 3
WARN_WINDOW_DAYS = 30
BLOCK_DAYS = 7

# The data a notice carries: post_removed has {reason, note}, posting_blocked
# has {until} as a naive-UTC isoformat string, the event kinds have
# {event_id, title, starts_at} with starts_at as a naive-UTC isoformat string,
# message_removed has {reason, note}, every other kind has {}.
NOTICE_KINDS = (
    'post_removed',
    'post_restored',
    'appeal_upheld',
    'user_warned',
    'posting_blocked',
    'posting_unblocked',
    'report_actioned',
    'report_dismissed',
    'report_overdue',
    'event_reminder',
    'event_cancelled',
    'event_updated',
    'event_waitlist_promoted',
    'message_removed',
    'message_warned',
    'message_report_actioned',
    'message_report_dismissed',
)

AUDIT_ACTIONS = (
    'report_filed',
    'post_auto_hidden',
    'decision_dismiss',
    'decision_remove',
    'decision_warn',
    'warning_issued',
    'posting_blocked',
    'posting_unblocked',
    'appeal_filed',
    'appeal_restored',
    'appeal_upheld',
    'report_escalated',
    'moderator_granted',
    'moderator_revoked',
    'message_report_filed',
    'message_decision_dismiss',
    'message_decision_remove',
    'message_decision_warn',
)
