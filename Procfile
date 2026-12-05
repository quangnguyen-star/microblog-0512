web: flask db upgrade; flask translate compile; gunicorn --workers 1 --threads 16 --timeout 120 microblog:app
worker: rq worker microblog-tasks
