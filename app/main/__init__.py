from flask import Blueprint

bp = Blueprint('main', __name__)

from app.main import routes, ai_routes, gif_routes
