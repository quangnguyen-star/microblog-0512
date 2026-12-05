from flask import request
from flask_login import login_required
from app.ai import improve
from app.main import bp


@bp.route('/ai/improve', methods=['POST'])
@login_required
def ai_improve():
    data = request.get_json(silent=True)
    text = data.get('text') if isinstance(data, dict) else None
    if not isinstance(text, str) or not text.strip():
        return {'error': 'empty'}, 400
    improved = improve(text)
    if improved is None:
        return {'error': 'unavailable'}, 503
    return {'text': improved}
