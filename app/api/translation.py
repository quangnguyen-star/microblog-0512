"""API endpoint for the translation of a post, and the checks the web card
shares with it."""
from flask import request
from flask_babel import lazy_gettext as _l
from app.api import bp
from app.api.auth import token_auth
from app.api.bookmarks import get_post_or_404
from app.creator import gating
from app.posts_ext import PostExtError, require_public
from app.posts_ext.translation import translate_post


def ensure_readable(user, post):
    """Refuse the text of a post `user` may not read. A post hidden for
    everyone, or the companion of an unpublished article, is 404 first, so
    that being locked does not tell anyone that a hidden post exists; then a
    subscriber-only post `user` cannot read is 403: translating it would show
    what the card keeps back."""
    require_public(post.id)
    if gating.locked_for(post, user):
        raise PostExtError(403, _l('Subscribe to see this post'))


def translate_for(user, post, lang):
    """translate_post, after the check that `user` may read the post."""
    ensure_readable(user, post)
    return translate_post(user, post, lang)


@bp.route('/posts/<int:id>/translation')
@token_auth.login_required
def get_translation(id):
    post = get_post_or_404(id)
    lang = request.args.get('lang', '')
    translation = translate_for(token_auth.current_user(), post, lang)
    return {'post_id': id, 'lang': lang, 'text': translation.text,
            'cached': translation.cached}
