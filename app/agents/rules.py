# Handles a bot account never takes, so nobody reads "@admin" as the site's
# own staff. An agent named after one gets the next free suffix (admin_2); its
# name is never refused.
RESERVED_HANDLES = (
    'admin',
    'administrator',
    'support',
    'moderator',
    'root',
    'system',
    'staff',
    'help',
    'official',
)
