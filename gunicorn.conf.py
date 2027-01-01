import os

bind = f'0.0.0.0:{os.environ.get("PORT", "8000")}'
workers = 1
# 4 threads: MCP upload_file can hold threads during storage uploads; keep website responsive.
threads = 4
timeout = 240
# Preload in the master process so on_starting's DB init and the WSGI app share
# one Python import instead of booting Python twice on every Render cold start.
preload_app = True

# Trust forwarded scheme only on Render's public ingress; do not use this for private-network callers.
render_web = os.environ.get('RENDER') == 'true' and os.environ.get('RENDER_SERVICE_TYPE') == 'web'
forwarded_allow_ips = '*' if render_web else ''
secure_scheme_headers = {'X-FORWARDED-PROTO': 'https'} if render_web else {}
forwarder_headers = ''


def on_starting(server):
    # Initialize schema once in the master process before workers accept requests.
    # Because DB connections live in flask.g, teardown_appcontext closes this
    # connection before Gunicorn forks the worker.
    from flask_app import app, initialize_database
    with app.app_context():
        initialize_database()
