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
# message_removed has {reason, note}, every other kind has {}. The feed and
# creator kinds carry whatever their card puts in, and the inbox shows a
# generic line for each. The room_*, sub_*, payment_*, brand_*, offer_*,
# list_* and export_* kinds may carry {text, url}: the inbox shows that text
# and links to that site-relative url, else a generic line.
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
    'article_returned_to_draft',
    'agent_paused',
    'content_warning_added',
    'content_warning_removed',
    'practice_report_ready',
    'practice_report_failed',
    'room_started',
    'room_cancelled',
    'room_invite',
    'room_removed',
    'room_recap_ready',
    'sub_new',
    'sub_cancelled',
    'sub_past_due',
    'sub_ended',
    'payment_tip_received',
    'payment_refunded',
    'payment_payout_paid',
    'brand_approved',
    'brand_rejected',
    'brand_campaign_ended',
    'offer_received',
    'offer_accepted',
    'offer_declined',
    'offer_expired',
    'offer_submitted',
    'offer_approved',
    'offer_changes_requested',
    'offer_returned',
    'offer_posted',
    'offer_settled',
    'list_added',
    'list_removed',
    'list_collection_removed',
    'export_ready',
    'export_failed',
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
    'rubric_published',
    'rescore_started',
    'rescore_paused',
    'rescore_resumed',
    'tag_blocked',
    'tag_unblocked',
    'cta_domain_added',
    'cta_domain_removed',
    'article_published',
    'article_unpublished',
    'article_returned_draft',
    'agent_created',
    'agent_deleted',
    'agent_draft_created',
    'agent_draft_approved',
    'agent_draft_edited',
    'agent_draft_rejected',
    'agent_draft_expired',
    'agent_draft_skipped',
    'agent_post_published',
    'agent_post_deleted',
    'agent_paused',
    'agent_resumed',
    'agent_cleared',
    'content_warning_added',
    'content_warning_removed',
    'post_edited',
    'practice_quota_set',
    'room_started',
    'room_ended',
    'room_cancelled',
    'room_role_changed',
    'room_muted',
    'room_unmuted',
    'room_member_removed',
    'room_chat_deleted',
    'sub_created',
    'sub_cancelled',
    'sub_tier_changed',
    'sub_past_due',
    'payment_refunded',
    'payment_payout_paid',
    'brand_applied',
    'brand_approved',
    'brand_rejected',
    'brand_topup',
    'brand_campaign_launched',
    'brand_campaign_ended',
    'offer_sent',
    'offer_accepted',
    'offer_declined',
    'offer_expired',
    'offer_submitted',
    'offer_approved',
    'offer_changes_requested',
    'offer_review_passed',
    'offer_review_rejected',
    'offer_settled',
    'list_report_filed',
    'list_decision_remove',
    'list_decision_dismiss',
    'export_requested',
    'export_ready',
    'export_failed',
)

# The AI scoring assistant only suggests: nothing here hides, removes or warns.
CRITERIA = ('spam', 'harassment', 'false_information', 'adult_content')
CRITERION_LABELS = {
    'spam': _l('Spam'),
    'harassment': _l('Harassment'),
    'false_information': _l('False information'),
    'adult_content': _l('Adult content'),
}
SCORE_MAX = 3
RATIONALE_MAX = 200
DESCRIPTION_MAX = 500
RESCORE_LIMIT_MAX = 500
RETRY_DELAYS_MINUTES = (1, 5, 15)
LEASE_MINUTES = 5
PROMPT_VERSION = 'p1'

DEFAULT_CRITERIA = {
    'spam': (
        'Unwanted promotion or repetition: adverts, scams, link farming, '
        'copy-pasted text or engagement bait. 0 means none of this, 1 a '
        'mild or doubtful sign such as one stray link, 2 clear promotion or '
        'repetition, 3 an obvious scam, flood or mass advert.'),
    'harassment': (
        'Abuse aimed at a person or group: insults, threats, slurs, '
        'bullying or calls to pile on. 0 means none, 1 rude or heated but '
        'not aimed at anyone in particular, 2 a clear personal insult or '
        'demeaning remark, 3 a threat, a slur or sustained targeted abuse.'),
    'false_information': (
        'A claim presented as fact that is false or misleading and could '
        'cause harm: fake news, health myths, forged quotes. 0 means none, '
        '1 an unchecked or exaggerated claim, 2 a likely false claim stated '
        'as fact, 3 a dangerous falsehood stated as fact.'),
    'adult_content': (
        'Sexual or graphic material: explicit text, sexual solicitation or '
        'gore. 0 means none, 1 a mild or suggestive reference, 2 explicit '
        'sexual or graphic content described in passing, 3 explicit sexual '
        'or graphic content, or content involving minors.'),
}
