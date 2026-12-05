from flask import request
from flask_login import login_required
from app import gifs
from app.main import bp


@bp.route('/gifs/search')
@login_required
def search_gifs():
    try:
        found = gifs.search(request.args.get('q', ''))
    except gifs.GifUnavailable:
        return {'error': 'unavailable'}, 503
    return {'gifs': found}
