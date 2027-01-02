import base64
import html as html_mod
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import psycopg
import requests
from flask import Flask, Response, g, jsonify, redirect, render_template, request, send_from_directory, url_for
from psycopg.rows import dict_row
from urllib.parse import urljoin, urlparse
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

from oauth.constants import OAUTH_SCHEMA


def _get_qrcode():
    module = globals().get('qrcode')
    if module is None:
        import qrcode as module
        globals()['qrcode'] = module
    return module


def _get_svg_path_image():
    factory = globals().get('SvgPathImage')
    if factory is None:
        from qrcode.image.svg import SvgPathImage as factory
        globals()['SvgPathImage'] = factory
    return factory


def _get_multipart_encoder():
    encoder = globals().get('MultipartEncoder')
    if encoder is None:
        from requests_toolbelt.multipart.encoder import MultipartEncoder as encoder
        globals()['MultipartEncoder'] = encoder
    return encoder


def __getattr__(name):
    if name == 'qrcode':
        return _get_qrcode()
    if name == 'SvgPathImage':
        return _get_svg_path_image()
    if name == 'MultipartEncoder':
        return _get_multipart_encoder()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')

app = Flask(__name__)
SITE_URL = 'https://alienxfilev2.onrender.com/'
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 1_000_000_000  # 1 GB, decimal, plus separate multipart overhead below.
MAX_ZIP_TOTAL_BYTES = 500_000_000  # 500 MB total for ZIP downloads
# EFM1 encrypted folder manifest: GCM ciphertext of the name/size/IV list for up
# to 50 files. Length caps are checked before any base64 decode so a hostile
# form field cannot force a large allocation.
MAX_MANIFEST_BYTES = 131_072
MAX_MANIFEST_B64_CHARS = (MAX_MANIFEST_BYTES + 2) // 3 * 4 + 4
CIPHER_BUNDLE_MAGIC = b'AXFC1'
# One encrypted-archive build at a time: /download-folder-cipher retains up to
# MAX_ZIP_TOTAL_BYTES of ciphertext per request and the free Render instance has
# 512 MB of RAM with a 1-worker/4-thread gunicorn, so a second concurrent build
# can push the process over its limit. The download page already surfaces 429
# as a retryable error.
_CIPHER_BUNDLE_SLOTS = threading.BoundedSemaphore(1)


class _BundleStream:
    """Bundle body iterator that releases its build slot exactly once.

    WSGI servers call close() on the app iterable (Werkzeug wraps it in a
    ClosingIterator) even when a client disconnects before the first byte, but
    a never-started generator does not run its own finally block — so the
    release lives here as well as in the generator, deduplicated by the
    per-request release callback.
    """

    def __init__(self, chunks, release):
        self._chunks = chunks
        self._release = release

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._chunks)

    def close(self):
        try:
            self._chunks.close()
        finally:
            self._release()

upload_max_bytes = int(os.environ.get('ALIENX_UPLOAD_MAX_BYTES', 1_000_000_000))
if not 0 < upload_max_bytes <= 1_000_000_000:
    raise ValueError('ALIENX_UPLOAD_MAX_BYTES must be between 1 and 1000000000 for AlienXFile Storage.')
mcp_max_upload_bytes = int(os.environ.get('MCP_MAX_UPLOAD_BYTES', 5_242_880))
if not 0 < mcp_max_upload_bytes <= 1_000_000_000:
    raise ValueError('MCP_MAX_UPLOAD_BYTES must be between 1 and 1000000000 bytes.')
mcp_daily_bytes_per_ip = int(os.environ.get('MCP_DAILY_BYTES_PER_IP', 52_428_800))
mcp_global_daily_bytes = int(os.environ.get('MCP_GLOBAL_DAILY_BYTES', 314_572_800))
if mcp_daily_bytes_per_ip < 0 or mcp_global_daily_bytes < 0:
    raise ValueError('MCP_DAILY_BYTES_PER_IP and MCP_GLOBAL_DAILY_BYTES must be >= 0.')
mcp_daily_bytes_window = int(os.environ.get('MCP_DAILY_BYTES_WINDOW', 86_400))
if mcp_daily_bytes_window < 60:
    raise ValueError('MCP_DAILY_BYTES_WINDOW must be at least 60 seconds.')
support_email = os.environ.get('ALIENX_SUPPORT_EMAIL', 'userroot3000@gmail.com').strip()
if support_email and not re.fullmatch(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}', support_email):
    logger.warning('ALIENX_SUPPORT_EMAIL is not a valid address; support pages will hide it.')
    support_email = ''

def _positive_int_env(name, default):
    """Positive integer from the environment, falling back to `default`."""
    raw = (os.environ.get(name) or '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning('%s is not an integer; using %s.', name, default)
        return default
    if value <= 0:
        logger.warning('%s must be positive; using %s.', name, default)
        return default
    return value


def _enabled_env(name, default):
    """Truthy environment flag. Anything other than 1/true/yes/on is false."""
    raw = (os.environ.get(name) or default).strip().lower()
    return raw in ('1', 'true', 'yes', 'on')


# OAuth 2.1 authorization server. Disabled unless ALIENX_OAUTH_ENABLED is set:
# the endpoints stay unreachable until an operator turns them on deliberately.
_oauth_enabled_flag = _enabled_env('ALIENX_OAUTH_ENABLED', '0')
oauth_issuer = (os.environ.get('OAUTH_ISSUER')
                or os.environ.get('ALIENX_PUBLIC_BASE_URL')
                or SITE_URL).rstrip('/')
oauth_audience = (os.environ.get('OAUTH_AUDIENCE') or oauth_issuer + '/mcp').rstrip('/')
_issuer_url = urlparse(oauth_issuer)
_audience_url = urlparse(oauth_audience)
# Only enforced when OAuth is on. The issuer falls back to ALIENX_PUBLIC_BASE_URL,
# so validating it unconditionally would stop an existing plain-HTTP deployment
# from starting even though it never serves an OAuth endpoint.
if _oauth_enabled_flag:
    if (_issuer_url.scheme not in ('http', 'https') or not _issuer_url.netloc
            or _issuer_url.path not in ('', '/') or _issuer_url.query or _issuer_url.fragment
            or '@' in _issuer_url.netloc):
        raise ValueError('OAUTH_ISSUER must be an absolute origin such as https://example.com.')
    if (_issuer_url.scheme != 'https'
            and _issuer_url.hostname not in ('localhost', '127.0.0.1', '::1')):
        raise ValueError('OAUTH_ISSUER must use HTTPS outside local development.')
    if _audience_url.scheme not in ('http', 'https') or not _audience_url.netloc:
        raise ValueError('OAUTH_AUDIENCE must be an absolute HTTPS URL.')

# Signs the OAuth CSRF tokens and login cookies. A per-process random fallback
# keeps development working, but it invalidates every session on restart and
# differs across Gunicorn workers, so a real deployment must set it explicitly.
oauth_secret_key = os.environ.get('SECRET_KEY', '').strip()
if _oauth_enabled_flag and not oauth_secret_key:
    raise ValueError('SECRET_KEY must be set when ALIENX_OAUTH_ENABLED is on; '
                     'it signs OAuth CSRF tokens and login cookies.')
if not oauth_secret_key:
    oauth_secret_key = secrets.token_urlsafe(32)

owner_password_hash = os.environ.get('OWNER_PASSWORD_HASH', '').strip()
oauth_owner_configured = bool(owner_password_hash.startswith('$argon2'))
if owner_password_hash and not oauth_owner_configured:
    logger.warning('OWNER_PASSWORD_HASH is not an Argon2 hash; the owner account stays disabled.')
if not owner_password_hash:
    logger.info('OWNER_PASSWORD_HASH is not set; OAuth owner login is disabled.')

app.config.update(
    # Opt-in only: without a credential MCP refuses requests rather than
    # silently serving anonymous traffic.
    MCP_ALLOW_ANONYMOUS=_enabled_env('MCP_ALLOW_ANONYMOUS', '0'),
    MCP_ALLOW_ANONYMOUS_WRITES=_enabled_env('MCP_ALLOW_ANONYMOUS_WRITES', '0'),
    MCP_OAUTH_ENABLED=_enabled_env('MCP_OAUTH_ENABLED', '1'),
    SECRET_KEY=oauth_secret_key,
    OAUTH_ENABLED=_oauth_enabled_flag,
    OAUTH_ISSUER=oauth_issuer,
    OAUTH_AUDIENCE=oauth_audience,
    OAUTH_OWNER_CONFIGURED=oauth_owner_configured,
    OWNER_USERNAME=(os.environ.get('OWNER_USERNAME') or 'owner').strip(),
    OWNER_PASSWORD_HASH=owner_password_hash,
    OAUTH_ACCESS_TOKEN_TTL=_positive_int_env('OAUTH_ACCESS_TOKEN_TTL', 900),
    OAUTH_REFRESH_TOKEN_TTL=_positive_int_env('OAUTH_REFRESH_TOKEN_TTL', 2_592_000),
    OAUTH_CODE_TTL=_positive_int_env('OAUTH_CODE_TTL', 300),
    OAUTH_SESSION_TTL=_positive_int_env('OAUTH_SESSION_TTL', 43_200),
    OAUTH_LOGIN_WINDOW=_positive_int_env('OAUTH_LOGIN_WINDOW', 900),
    OAUTH_DCR_ENABLED=_enabled_env('OAUTH_DCR_ENABLED', '1'),
    OAUTH_CIMD_ENABLED=_enabled_env('OAUTH_CIMD_ENABLED', '1'),
    OAUTH_COOKIE_SECURE=_enabled_env(
        'OAUTH_COOKIE_SECURE', '1' if _issuer_url.scheme == 'https' else '0'),
    OAUTH_AUTHORIZE_RATE_LIMIT=_positive_int_env('OAUTH_AUTHORIZE_RATE_LIMIT', 60),
    OAUTH_TOKEN_RATE_LIMIT=_positive_int_env('OAUTH_TOKEN_RATE_LIMIT', 60),
    OAUTH_REGISTER_RATE_LIMIT=_positive_int_env('OAUTH_REGISTER_RATE_LIMIT', 10),
    OAUTH_REVOKE_RATE_LIMIT=_positive_int_env('OAUTH_REVOKE_RATE_LIMIT', 30),
    OAUTH_ACCOUNT_RATE_LIMIT=_positive_int_env('OAUTH_ACCOUNT_RATE_LIMIT', 60),
    LOGIN_RATE_LIMIT=_positive_int_env('LOGIN_RATE_LIMIT', 20),
    DATABASE=os.environ.get('ALIENX_DATABASE', str(Path(__file__).with_name('shares.sqlite3'))),
    DATABASE_URL=os.environ.get('DATABASE_URL'),
    BLOB_READ_WRITE_TOKEN=os.environ.get('BLOB_READ_WRITE_TOKEN', '').strip(),
    INDEXNOW_KEY=os.environ.get('INDEXNOW_KEY', ''),
    UPLOAD_MAX_BYTES=upload_max_bytes,
    LITTERBOX_MAX_BYTES=MAX_FILE_BYTES,
    MAX_CONTENT_LENGTH=MAX_FILE_BYTES + 1_000_000,
    MAX_FORM_MEMORY_SIZE=500_000,
    # Multipart part ceiling: one multi-file batch holds up to 50 file parts plus
    # metadata fields (expire, customKey, mode, provider). 20 capped batches at
    # ~18 files and returned a misleading 413 "code is too long".
    MAX_FORM_PARTS=60,
    MAX_TEXT_LENGTH=100_000,
    UPLOAD_RATE_LIMIT=int(os.environ.get('UPLOAD_RATE_LIMIT', 120)),
    # Per-IP total uploaded bytes cap per rate window (default 2 GB / 10 min) so
    # the higher multi-file request count limit cannot be abused to flood storage.
    UPLOAD_BYTES_PER_IP_WINDOW=int(os.environ.get('UPLOAD_BYTES_PER_IP_WINDOW', 2_000_000_000)),
    LOOKUP_RATE_LIMIT=30,
    # Dedicated bucket for Request Files submissions so a class of 60+ behind
    # one college/office NAT IP can submit multiple files without hitting 429.
    REQUEST_SUBMIT_RATE_LIMIT=int(os.environ.get('REQUEST_SUBMIT_RATE_LIMIT', 250)),
    # Valid Live Room polling gets a dedicated bucket sized for several users
    # behind a shared college/office NAT IP (3000 polls / 10 min = 5 req/s).
    ROOM_POLL_RATE_LIMIT=int(os.environ.get('ROOM_POLL_RATE_LIMIT', 3000)),
    # One share page makes 1 lookup + typically 1 preview call (code files) or
    # ~3-5 for media (browser range/preload probes). Keep preview at 2x lookup so
    # ordinary browsing never bottlenecks on it, while capping probing at 60
    # requests per window per IP instead of unlimited.
    PREVIEW_RATE_LIMIT=60,
    # url-meta triggers outbound fetches (quasi-proxy), so match the strict
    # lookup budget; pasting a URL is a rare interaction (1 call per paste).
    URL_META_RATE_LIMIT=30,
    RATE_WINDOW_SECONDS=600,
    # MCP endpoint (POST /mcp): off unless explicitly enabled; API key optional.
    MCP_ENABLED=os.environ.get('ALIENX_MCP_ENABLED', '0') == '1',
    MCP_API_KEY=os.environ.get('MCP_API_KEY', ''),
    MCP_MAX_UPLOAD_BYTES=mcp_max_upload_bytes,
    MCP_RATE_LIMIT=int(os.environ.get('MCP_RATE_LIMIT', 60)),
    MCP_LOOKUP_RATE_LIMIT=int(os.environ.get('MCP_LOOKUP_RATE_LIMIT', 20)),
    MCP_RATE_WINDOW=int(os.environ.get('MCP_RATE_WINDOW', 600)),
    MCP_DAILY_BYTES_PER_IP=mcp_daily_bytes_per_ip,
    MCP_GLOBAL_DAILY_BYTES=mcp_global_daily_bytes,
    MCP_DAILY_BYTES_WINDOW=mcp_daily_bytes_window,
    SUPPORT_EMAIL=support_email,
    MCP_PUBLIC_BASE_URL=os.environ.get('ALIENX_PUBLIC_BASE_URL', ''),
    MCP_ALLOWED_ORIGINS=os.environ.get('MCP_ALLOWED_ORIGINS', 'https://chatgpt.com,https://chat.openai.com'),
    LITTERBOX_PROXY_URL=os.environ.get('LITTERBOX_PROXY_URL', ''),
    LITTERBOX_PROXY_SECRET=os.environ.get('LITTERBOX_PROXY_SECRET', ''),
    TRUST_PYTHONANYWHERE_PROXY=os.environ.get('ALIENX_PYTHONANYWHERE') == '1',
    TRUST_RENDER_PROXY=os.environ.get('RENDER') == 'true' and os.environ.get('RENDER_SERVICE_TYPE') == 'web',
)
if os.environ.get('RENDER') == 'true' and not app.config['DATABASE_URL']:
    raise RuntimeError('Set DATABASE_URL to a persistent PostgreSQL database before starting on Render.')
expire_seconds = {'1h': 3600, '12h': 43200, '24h': 86400, '72h': 259200, '168h': 604800}
banned_exts = {'.exe', '.scr', '.cpl', '.jar', '.bat', '.cmd', '.com', '.pif', '.vbs', '.wsf'}
BLOB_API = 'https://vercel.com/api/blob'
# BunkerWeb rejects the default python-requests agent on Litterbox requests.
LITTERBOX_REQUEST_UA = 'curl/8.5.0'
def apply_proxy_trust(target_app):
    """Trust the reverse proxy's scheme, but only behind a known proxy.

    Render and PythonAnywhere terminate TLS in front of the application and
    report the original scheme in X-Forwarded-Proto. ProxyFix is therefore
    enabled only when the deployment is known to sit behind that proxy, so a
    client-supplied header can never mark a direct request as HTTPS.

    X-Forwarded-For and Host are deliberately not trusted (x_for=0, x_host=0):
    the client address keeps coming from CF-Connecting-IP / X-Real-IP through
    client_address(), and trusting Host would let a caller rewrite the issuer
    and redirect origins the OAuth metadata advertises.
    """
    trusted = bool(target_app.config.get('TRUST_RENDER_PROXY')
                   or target_app.config.get('TRUST_PYTHONANYWHERE_PROXY'))
    if trusted:
        target_app.wsgi_app = ProxyFix(target_app.wsgi_app, x_for=0, x_proto=1,
                                       x_host=0, x_port=0, x_prefix=0)
    return trusted


apply_proxy_trust(app)


SCHEMA = '''
    CREATE TABLE IF NOT EXISTS shares (
        key TEXT PRIMARY KEY, type TEXT NOT NULL, name TEXT NOT NULL,
        content TEXT, url TEXT, size INTEGER NOT NULL, expires DOUBLE PRECISION NOT NULL,
        provider TEXT DEFAULT 'vercel',
        salt TEXT, iv TEXT, is_encrypted INTEGER DEFAULT 0
    );
    CREATE INDEX IF NOT EXISTS shares_expiry ON shares(expires);
    CREATE TABLE IF NOT EXISTS rate_limits (
        ip TEXT NOT NULL, action TEXT NOT NULL, started DOUBLE PRECISION NOT NULL,
        hits INTEGER NOT NULL, PRIMARY KEY (ip, action)
    );
''' + OAUTH_SCHEMA
BACKFILL_PROVIDER = '''
    UPDATE shares SET provider = CASE
        WHEN url LIKE 'https://litter.catbox.moe/%' THEN 'litterbox' ELSE 'vercel' END
    WHERE type = 'file' AND provider IS NULL
'''


def get_db():
    if 'db' not in g:
        if app.config['DATABASE_URL']:
            # The provider's pooled URL handles pooling; one connection per request keeps this small.
            g.db = psycopg.connect(app.config['DATABASE_URL'], autocommit=True,
                                   row_factory=dict_row, connect_timeout=10, prepare_threshold=None)
        else:
            g.db = sqlite3.connect(app.config['DATABASE'], timeout=10)
            g.db.row_factory = sqlite3.Row
            g.db.executescript(SCHEMA)
            with g.db:
                g.db.execute('BEGIN IMMEDIATE')
                cols = [column['name'] for column in g.db.execute('PRAGMA table_info(shares)')]
                if 'provider' not in cols:
                    g.db.execute('ALTER TABLE shares ADD COLUMN provider TEXT')
                    g.db.execute(BACKFILL_PROVIDER)
                for col_name, col_type in [('salt', 'TEXT'), ('iv', 'TEXT'), ('is_encrypted', 'INTEGER DEFAULT 0')]:
                    if col_name not in cols:
                        g.db.execute(f'ALTER TABLE shares ADD COLUMN {col_name} {col_type}')
    return g.db


def query(db, sql, parameters=()):
    # Only static application SQL goes here; SQLite and psycopg use different parameter markers.
    return db.execute(sql.replace('?', '%s') if isinstance(db, psycopg.Connection) else sql, parameters)


def transaction(db):
    return db.transaction() if isinstance(db, psycopg.Connection) else db


def _pg_schema_ready(db):
    row = db.execute('''
        SELECT
            to_regclass('shares') IS NOT NULL AS has_shares,
            to_regclass('rate_limits') IS NOT NULL AS has_rate_limits,
            to_regclass('oauth_clients') IS NOT NULL AS has_oauth,
            (SELECT COUNT(*) FROM information_schema.columns
             WHERE table_schema = current_schema() AND table_name = 'shares'
               AND column_name IN ('provider', 'salt', 'iv', 'is_encrypted')) AS col_count,
            (SELECT column_default FROM information_schema.columns
             WHERE table_schema = current_schema() AND table_name = 'shares'
               AND column_name = 'provider' LIMIT 1) AS provider_default
    ''').fetchone()
    # A database created before the OAuth tables existed must not report ready,
    # or the idempotent OAUTH_SCHEMA below would never run against it.
    if not (row and row['has_shares'] and row['has_rate_limits']
            and row['has_oauth']
            and row['col_count'] == 4
            and row['provider_default']
            and 'vercel' in str(row['provider_default'])):
        return False
    return db.execute(
        "SELECT 1 FROM shares WHERE type = 'file' AND provider IS NULL LIMIT 1"
    ).fetchone() is None


def initialize_database():
    db = get_db()
    if isinstance(db, psycopg.Connection):
        if _pg_schema_ready(db):
            return
        # Run once before Gunicorn workers start, not concurrent DDL on every request.
        with db.transaction():
            db.execute(SCHEMA)
            db.execute('ALTER TABLE shares ADD COLUMN IF NOT EXISTS provider TEXT')
            db.execute(BACKFILL_PROVIDER)
            db.execute("ALTER TABLE shares ALTER COLUMN provider SET DEFAULT 'vercel'")
            db.execute('ALTER TABLE shares ADD COLUMN IF NOT EXISTS salt TEXT')
            db.execute('ALTER TABLE shares ADD COLUMN IF NOT EXISTS iv TEXT')
            db.execute('ALTER TABLE shares ADD COLUMN IF NOT EXISTS is_encrypted INTEGER DEFAULT 0')


@app.cli.command('init-db')
def init_db():
    initialize_database()


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop('db', None)
    if db is not None:
        db.close()


@app.context_processor
def template_settings():
    limit = app.config['UPLOAD_MAX_BYTES']
    return dict(upload_max_bytes=limit,
                litterbox_max_bytes=app.config['LITTERBOX_MAX_BYTES'],
                site_url=SITE_URL,
                upload_limit_label='1 GB' if limit >= 1_000_000_000 else f'{limit / 1_000_000:g} MB',
                max_text_length=app.config['MAX_TEXT_LENGTH'], banned_exts=sorted(banned_exts),
                storage_provider='Vercel Blob and Litterbox',
                preview_category=_preview_category,
                support_email=app.config['SUPPORT_EMAIL'])


def blob_headers():
    token = app.config['BLOB_READ_WRITE_TOKEN']
    parts = token.split('_')
    if len(parts) < 5 or parts[:3] != ['vercel', 'blob', 'rw'] or not parts[3].isalnum():
        raise ValueError('Private storage is not configured correctly.')
    return {'Authorization': 'Bearer ' + token, 'x-api-version': '12',
            'x-vercel-blob-store-id': parts[3]}


def checked_blob_url(url):
    host = blob_headers()['x-vercel-blob-store-id'].lower() + '.private.blob.vercel-storage.com'
    if not isinstance(url, str) or not re.fullmatch(
        r'https://' + re.escape(host) + r'/shares/[a-f0-9]{32}/[A-Za-z0-9_.-]+', url
    ):
        raise ValueError('Invalid private storage URL.')
    return url


def _is_private_host(hostname):
    """Return True if hostname resolves to a loopback/private/reserved IP."""
    try:
        infos = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        for _, _, _, _, sockaddr in infos:
            ip = ipaddress.ip_address(sockaddr[0])
            if ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local:
                return True
    except (socket.gaierror, ValueError):
        return True
    return False


LITTERBOX_URL_RE = r'https://litter\.catbox\.moe/[A-Za-z0-9][A-Za-z0-9._-]*'
URL_META_MAX_REDIRECTS = 3


def validated_storage_url(url, provider):
    """Re-check a storage URL from the database/manifest before fetching or redirecting."""
    if provider == 'litterbox':
        if not isinstance(url, str) or not re.fullmatch(LITTERBOX_URL_RE, url):
            raise ValueError('Invalid storage link.')
        return url
    if provider == 'vercel':
        return checked_blob_url(url)
    raise ValueError('Unknown storage provider.')


def safe_share_name(name, fallback='download'):
    """ASCII, traversal-free basename for stored names and ZIP entry names."""
    cleaned = secure_filename(str(name or '')[:1024])
    if not cleaned:
        return fallback
    return cleaned[:255]


def zip_entry_name(name, used):
    """Deterministic archive-safe entry name; suffixes collisions instead of overwriting."""
    base = safe_share_name(name, fallback='file')
    if base not in used:
        used.add(base)
        return base
    stem, dot, ext = base.rpartition('.')
    if not dot:
        stem, ext = base, ''
    else:
        ext = '.' + ext
    counter = 2
    while True:
        suffix = f'-{counter}{ext}'
        candidate = stem[:max(1, 255 - len(suffix))] + suffix
        if candidate not in used:
            used.add(candidate)
            return candidate
        counter += 1


def delete_blobs(urls):
    with requests.post(BLOB_API + '/delete', headers=blob_headers(),
                       json={'urls': [checked_blob_url(url) for url in urls]},
                       timeout=(10, 30), allow_redirects=False) as response:
        if not 200 <= response.status_code < 300:
            raise requests.HTTPError('Private storage cleanup failed.', response=response)


def cleanup_expired(db):
    # ponytail: request-driven cleanup leaves idle/orphan objects; schedule cleanup and reconcile the store at scale.
    rows = query(db, 'SELECT key, type, url, expires, provider FROM shares WHERE expires <= ? ORDER BY expires LIMIT 50',
                 (time.time(),)).fetchall()
    urls = [row['url'] for row in rows if row['type'] == 'file' and row['provider'] == 'vercel']
    try:
        if urls:
            delete_blobs(urls)
    except (requests.RequestException, ValueError):
        logger.warning('Private storage cleanup deferred; expired shares remain inaccessible.')
        return
    with transaction(db):
        for row in rows:
            query(db, 'DELETE FROM shares WHERE key = ? AND expires = ?', (row['key'], row['expires']))


@app.cli.command('cleanup-shares')
def cleanup_shares():
    cleanup_expired(get_db())


def error_response(message, status):
    if request.path in ('/upload', '/upload-folder', '/upload-litterbox', '/bulk-download', '/api/url-meta'):
        return jsonify(success=False, uploads=[], errors=[], error=message), status
    if request.path == '/mcp':
        # MCP clients only understand JSON-RPC, never the website's HTML error page.
        _, cached = request.environ.get('ALIENX_MCP_BODY', (None, None))
        code = -32603 if status >= 500 else -32600
        return jsonify({'jsonrpc': '2.0', 'id': mcp_rpc_id(cached),
                        'error': {'code': code, 'message': message}}), status
    return render_template('download.html', error=message), status


def client_address():
    """Client IP used for rate limiting, from the direct address or the trusted proxy header."""
    address = request.remote_addr or 'unknown'
    if app.config['TRUST_RENDER_PROXY']:
        # Render's public Cloudflare ingress overwrites this header. Do not trust arbitrary XFF entries.
        address = request.headers.get('CF-Connecting-IP', '')
    elif app.config['TRUST_PYTHONANYWHERE_PROXY']:
        # PythonAnywhere sets X-Real-IP. Never enable this on a directly exposed server.
        address = request.headers.get('X-Real-IP', address)
    try:
        return str(ipaddress.ip_address(address))
    except ValueError:
        return 'unknown'


def check_rate_limit(action, limit, window):
    """Increment per-IP counter for `action`; return Retry-After seconds if over `limit`, else None."""
    address = client_address()
    now = time.time()
    db = get_db()
    with transaction(db):
        query(db, 'DELETE FROM rate_limits WHERE started <= ? AND action = ?', (now - window, action))
        # The cutoff must cover the longest window any action uses, including the
        # OAuth login window. Sweeping at a shorter cutoff would let an unrelated
        # request clear a login counter early and reset brute-force throttling.
        query(db, '''DELETE FROM rate_limits
                     WHERE started <= ? AND action <> 'mcp_bytes' ''',
              (now - max(app.config['RATE_WINDOW_SECONDS'],
                         app.config['MCP_RATE_WINDOW'],
                         app.config.get('OAUTH_LOGIN_WINDOW') or 0),))
        query(db, '''INSERT INTO rate_limits VALUES (?, ?, ?, 1)
                      ON CONFLICT(ip, action) DO UPDATE SET hits = rate_limits.hits + 1''',
                   (address, action, now))
        row = query(db, 'SELECT hits, started FROM rate_limits WHERE ip = ? AND action = ?',
                         (address, action)).fetchone()
    if row['hits'] > limit:
        return max(1, int(row['started'] + window - now) + 1)
    return None


def check_upload_byte_budget(n_bytes):
    """Enforce per-IP total uploaded bytes per RATE_WINDOW_SECONDS.

    Returns Retry-After seconds if adding `n_bytes` would exceed UPLOAD_BYTES_PER_IP_WINDOW,
    else records the bytes and returns None.
    """
    cap = int(app.config.get('UPLOAD_BYTES_PER_IP_WINDOW', 2_000_000_000))
    if cap <= 0 or n_bytes <= 0:
        return None
    address = client_address()
    now = time.time()
    window = app.config['RATE_WINDOW_SECONDS']
    db = get_db()
    with transaction(db):
        query(db, 'DELETE FROM rate_limits WHERE started <= ? AND action = ?', (now - window, 'upload_bytes'))
        row = query(db, 'SELECT hits, started FROM rate_limits WHERE ip = ? AND action = ?',
                    (address, 'upload_bytes')).fetchone()
        current = int(row['hits']) if row else 0
        if current + n_bytes > cap:
            started = row['started'] if row else now
            return max(1, int(started + window - now) + 1)
        query(db, '''INSERT INTO rate_limits VALUES (?, ?, ?, ?)
                     ON CONFLICT(ip, action) DO UPDATE SET hits = rate_limits.hits + ?''',
              (address, 'upload_bytes', now, n_bytes, n_bytes))
    return None


@app.before_request
def limit_requests():
    payload = None
    if request.endpoint == 'features.api_request_upload':
        action, limit = 'request_submit', app.config['REQUEST_SUBMIT_RATE_LIMIT']
        window = app.config['RATE_WINDOW_SECONDS']
    elif request.endpoint in {'upload', 'upload_folder', 'upload_litterbox',
                              'features.api_room_create', 'features.api_room_upload',
                              'features.api_request_create', 'features.share_target'} or (
        request.endpoint == 'features.api_room_items' and request.method == 'POST'
    ):
        action, limit = 'upload', app.config['UPLOAD_RATE_LIMIT']
        window = app.config['RATE_WINDOW_SECONDS']
    elif request.endpoint in {'download_details', 'download_direct', 'share_qr',
                              'burn_consume', 'bulk_download', 'download_folder_file',
                              'download_folder_zip', 'download_folder_cipher',
                              'features.live_room_page',
                              'features.room_qr', 'features.request_drop_page',
                              'features.request_qr'} or (
        request.endpoint == 'download_page' and request.method == 'POST'
    ):
        action, limit = 'lookup', app.config['LOOKUP_RATE_LIMIT']
        window = app.config['RATE_WINDOW_SECONDS']
        if request.method == 'POST':
            request.max_content_length = 4096
    elif request.endpoint == 'preview_file':
        action, limit = 'preview', app.config['PREVIEW_RATE_LIMIT']
        window = app.config['RATE_WINDOW_SECONDS']
    elif request.endpoint == 'url_meta':
        action, limit = 'urlmeta', app.config['URL_META_RATE_LIMIT']
        window = app.config['RATE_WINDOW_SECONDS']
    elif request.path == '/mcp' and request.method == 'POST' and app.config.get('MCP_ENABLED'):
        if request.mimetype != 'application/json':
            return  # The /mcp view answers 415 without reading the body.
        body_status, payload = mcp_request_payload()
        if body_status == 'too_large':
            return mcp_rpc_error(-32600, 'Request body too large.', status=413)
        params = payload.get('params') if isinstance(payload, dict) else None
        tool = params.get('name') if isinstance(params, dict) else None
        lookup = isinstance(tool, str) and tool in LOOKUP_TOOLS
        action = 'mcp_lookup' if lookup else 'mcp'
        limit = app.config['MCP_LOOKUP_RATE_LIMIT' if lookup else 'MCP_RATE_LIMIT']
        window = app.config['MCP_RATE_WINDOW']
    else:
        return
    # ponytail: per-IP fixed windows allow boundary bursts/shared-IP contention; use a gateway limiter at scale.
    retry = check_rate_limit(action, limit, window)
    if retry is not None:
        if action.startswith('mcp'):
            return mcp_rpc_error(-32005, f'Rate limit exceeded. Try again in {retry} seconds.',
                                 mcp_rpc_id(payload), 429, {'Retry-After': str(retry)})
        body, status = error_response(f'Too many requests. Try again in {retry} seconds.', 429)
        return body, status, {'Retry-After': str(retry)}


@app.after_request
def response_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    # Only on a genuinely secure request. `request.is_secure` reflects
    # X-Forwarded-Proto only behind a trusted proxy (see apply_proxy_trust), so
    # a client cannot induce HSTS on a plain-HTTP deployment.
    if request.is_secure:
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; "
        "connect-src 'self' https://alienxfile-proxy.fly.dev; "
        "img-src 'self' data: https://litter.catbox.moe; "
        "media-src 'self'; "
        "object-src 'self'; "
        "base-uri 'self'; frame-ancestors 'self' https://aryankahar.vercel.app http://localhost:3000 http://localhost:4173 http://127.0.0.1:3000 http://127.0.0.1:4173; form-action 'self'"
    )
    if request.endpoint in {'robots', 'sitemap'} and response.status_code == 200:
        response.headers['Cache-Control'] = 'public, max-age=3600'
    elif request.endpoint != 'static':
        response.headers['Cache-Control'] = 'no-store'
    # Let crawlers read noindex; robots.txt must not block these private routes.
    # The public legal/support pages (and the homepage) stay indexable.
    public_endpoints = {'index', 'robots', 'sitemap', 'static',
                        'privacy_page', 'terms_page', 'support_page'}
    if request.endpoint not in public_endpoints or response.status_code >= 400:
        response.headers['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    return response


def share_details(row, page=False):
    result = dict(key=row['key'], type=row['type'], name=row['name'], content=row['content'],
                storageProvider=row['provider'] if row['type'] == 'file' else None,
                size=row['size'], expires=datetime.fromtimestamp(row['expires'], timezone.utc).isoformat(),
                page_url=url_for('download_details', key=row['key'], _external=True),
                link=url_for('download_direct', key=row['key'], _external=True))
    is_enc = row['is_encrypted'] if 'is_encrypted' in row.keys() else 0
    if is_enc:
        result['is_encrypted'] = True
        result['salt'] = row['salt']
        result['iv'] = row['iv']
        if row['type'] == 'text':
            result['encrypted_content'] = row['content']
        elif row['type'] == 'folder':
            # EFM1: the page may only receive the GCM-authenticated manifest blob
            # plus its count. Filenames, sizes, per-file IVs and storage URLs stay
            # in the database until the recipient unlocks with the password.
            if page:
                parsed = None
                if row['content']:
                    try:
                        parsed = json.loads(row['content'])
                    except (json.JSONDecodeError, TypeError):
                        parsed = None
                manifest = parsed.get('manifest') if isinstance(parsed, dict) else None
                files = parsed.get('files') if isinstance(parsed, dict) else None
                if (not isinstance(manifest, dict) or
                        not isinstance(manifest.get('iv'), str) or
                        not isinstance(manifest.get('data'), str) or
                        not isinstance(files, list)):
                    raise ValueError('Folder data is corrupt.')
                result['manifest'] = {'iv': manifest['iv'], 'data': manifest['data']}
                result['count'] = len(files)
                result.pop('content', None)
        else:
            result['encrypted_url'] = row['url']
    else:
        result['is_encrypted'] = False
    if page:
        # The share page never renders raw storage content for non-text shares;
        # encrypted folder pages additionally carry no file list at all.
        if row['type'] != 'text' or is_enc:
            result.pop('content', None)
    if row['type'] == 'folder' and row['content'] and not (is_enc and page):
        try:
            parsed = json.loads(row['content'])
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if is_enc:
            # EFM1 wrapper: upload responses keep the (server-side) file list for
            # the sender's own result panel; storage URLs are the sender's own.
            files = parsed.get('files') if isinstance(parsed, dict) else None
            result['files'] = files if isinstance(files, list) else []
        else:
            result['files'] = parsed if isinstance(parsed, list) else []
    return result


def is_banned_extension(filename):
    return Path(filename or '').suffix.lower() in banned_exts


SHARE_CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
SHARE_CODE_LENGTH = 8
SHARE_CODE_SPACE = len(SHARE_CODE_ALPHABET) ** SHARE_CODE_LENGTH


def encode_share_code(value):
    base = len(SHARE_CODE_ALPHABET)
    chars = []
    n = int(value) % SHARE_CODE_SPACE
    for _ in range(SHARE_CODE_LENGTH):
        chars.append(SHARE_CODE_ALPHABET[n % base])
        n //= base
    return ''.join(reversed(chars))


def generate_share_code():
    """Generate a cryptographically secure 8-char unambiguous code (~40 bits entropy)."""
    return encode_share_code(secrets.randbelow(SHARE_CODE_SPACE))


def save_share(kind, name, size, expires, content=None, url=None, provider=None,
               custom_key=None, salt=None, iv=None, is_encrypted=False, burn_after_download=False):
    db = get_db()
    cleanup_expired(db)
    with transaction(db):
        for _ in range(100):
            key = custom_key if custom_key else generate_share_code()
            inserted = query(db, '''INSERT INTO shares (key, type, name, content, url, size, expires, provider,
                                                        salt, iv, is_encrypted)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                     ON CONFLICT(key) DO NOTHING''',
                              (key, kind, name, content, url, size, expires, provider,
                               salt, iv, 1 if is_encrypted else 0))
            if inserted.rowcount:
                break
            if custom_key:
                return None
        else:
            raise ValueError('No share code available. Try again later.')
    burn_flag = bool(burn_after_download)
    if not burn_flag:
        try:
            burn_flag = request.form.get('burnAfterDownload') == '1'
        except RuntimeError:
            burn_flag = False
    if burn_flag:
        mark_burn_after_download(db, key)
    row = query(db, 'SELECT * FROM shares WHERE key = ?', (key,)).fetchone()
    details = share_details(row)
    details.pop('content')
    if burn_flag:
        details['burn_after_download'] = True
    return details


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/robots.txt')
def robots():
    return Response(f'User-agent: *\nAllow: /\n\nSitemap: {SITE_URL}sitemap.xml\n', mimetype='text/plain')


@app.route('/sitemap.xml')
def sitemap():
    return Response('<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    f'<url><loc>{SITE_URL}</loc></url></urlset>', mimetype='application/xml')


@app.route('/indexnow-key.txt')
def indexnow_key():
    key = app.config['INDEXNOW_KEY']
    return Response(key, status=200 if key else 404, mimetype='text/plain')


@app.route('/googled943441d68fdfc65.html')
def google_site_verification():
    return send_from_directory(app.root_path, 'googled943441d68fdfc65.html')


@app.route('/.well-known/openai-apps-challenge')
def openai_apps_challenge():
    # Domain-verification token for ChatGPT app-directory submission: exact
    # env value as plain text, nothing else on this path (404 while unset).
    token = os.environ.get('OPENAI_APPS_CHALLENGE_TOKEN', '').strip()
    return Response(token, status=200 if token else 404, mimetype='text/plain')


@app.route('/privacy')
def privacy_page():
    return render_template('privacy.html')


@app.route('/terms')
def terms_page():
    return render_template('terms.html')


@app.route('/support')
def support_page():
    return render_template('support.html')


@app.route('/download', methods=['GET', 'POST'])
def download_page():
    if request.method == 'POST':
        raw_key = request.form.get('key', '').strip()
        key = re.sub(r'\s+', '', raw_key)
        if not re.fullmatch(r'[A-Za-z0-9]{3,20}', key):
            return render_template('download.html', key=raw_key, error='Please enter a valid code.'), 400
        return redirect(url_for('download_details', key=key), code=303)
    return render_template('download.html')


@app.route('/upload', methods=['POST'])
def upload():
    mode = request.form.get('mode', 'file')
    expiry = request.form.get('expire', '1h')
    custom_key = request.form.get('customKey', '').strip() or None
    if custom_key and not re.fullmatch(r'[A-Za-z0-9]{3,20}', custom_key):
        return error_response('Custom code must be 3-20 letters or numbers.', 400)
    is_encrypted = request.form.get('isEncrypted') == '1'
    burn_after_download = request.form.get('burnAfterDownload') == '1'
    salt = request.form.get('salt') or None
    iv_val = request.form.get('iv') or None
    if is_encrypted and (not salt or not iv_val):
        return error_response('Encryption parameters missing.', 400)
    if mode not in {'file', 'text'} or expiry not in expire_seconds:
        return error_response('Choose a valid share mode and expiration.', 400)
    if mode == 'file' and is_encrypted and burn_after_download:
        return error_response(
            'Burn after download cannot be combined with password protection for files or folders.',
            400,
        )
    if mode == 'text':
        text = request.form.get('text', '').replace('\r\n', '\n').strip()
        if '\x00' in text:
            return error_response('Text cannot contain null characters.', 400)
        if not text or len(text) > app.config['MAX_TEXT_LENGTH']:
            return error_response(f'Enter text between 1 and {app.config["MAX_TEXT_LENGTH"]} characters.', 400)
        try:
            shared = save_share('text', 'Shared Text', len(text.encode('utf-8')),
                                time.time() + expire_seconds[expiry], content=text,
                                custom_key=custom_key, salt=salt, iv=iv_val, is_encrypted=is_encrypted)
            if shared is None:
                return error_response('That custom code is already taken.', 409)
        except ValueError as exc:
            return error_response(str(exc), 503)
        return jsonify(success=True, uploads=[shared], errors=[])

    provider = request.form.get('storageProvider', 'vercel')
    if provider not in {'vercel', 'litterbox'}:
        return error_response('Choose AlienXFile Storage or Litterbox Large Files.', 400)
    files = request.files.getlist('file')
    if not files or len(files) > 10:
        return error_response('Select between 1 and 10 files per request.', 400)
    if provider == 'vercel' and not app.config['BLOB_READ_WRITE_TOKEN']:
        return error_response('AlienXFile Storage is temporarily unavailable. Please try again later.', 503)
    vercel_limit = app.config['UPLOAD_MAX_BYTES']
    litterbox_limit = min(app.config['LITTERBOX_MAX_BYTES'], MAX_FILE_BYTES)
    uploads, errors = [], []
    for file in files:
        filename = secure_filename(file.filename or '')
        if not filename or len(filename) > 255:
            errors.append('A file has an empty or overly long filename.')
            continue
        if Path(filename).suffix.lower() in banned_exts:
            errors.append(f'{filename}: This file extension is blocked.')
            continue
        stored_blob = None
        link = None
        actual_provider = provider
        try:
            file.stream.seek(0, 2)
            size = file.stream.tell()
            file.stream.seek(0)
            if size > litterbox_limit:
                errors.append(f'{filename}: File too large for storage (max 1 GB).')
                continue
            retry_bytes = check_upload_byte_budget(size)
            if retry_bytes is not None:
                body, status = error_response(
                    f'Upload bandwidth limit reached. Try again in {retry_bytes} seconds.', 429,
                )
                return body, status, {'Retry-After': str(retry_bytes)}
            expires = time.time() + expire_seconds[expiry]
            if provider == 'vercel' and size <= vercel_limit:
                try:
                    with requests.put(BLOB_API + '/',
                                      params={'pathname': f'shares/{secrets.token_hex(16)}/{filename}'},
                                      data=file.stream if size else b'', headers={
                                          **blob_headers(), 'Content-Length': str(size),
                                          'Content-Type': 'application/octet-stream',
                                          'x-content-type': 'application/octet-stream',
                                          'x-vercel-blob-access': 'private', 'x-add-random-suffix': '0',
                                          'x-allow-overwrite': '0', 'x-cache-control-max-age': '60',
                                      }, timeout=(10, 180), allow_redirects=False) as response:
                        response.raise_for_status()
                        result = response.json()
                        if not 200 <= response.status_code < 300 or not isinstance(result, dict):
                            raise ValueError('Invalid private storage response.')
                        stored_blob = link = checked_blob_url(result.get('url'))
                except (requests.RequestException, ValueError) as exc:
                    logger.warning('Vercel upload failed (%s), falling back to Litterbox', type(exc).__name__)
                    if stored_blob:
                        try:
                            delete_blobs([stored_blob])
                        except (requests.RequestException, ValueError):
                            logger.warning('Vercel blob cleanup failed during fallback')
                        stored_blob = None
                    file.stream.seek(0)
                    actual_provider = 'litterbox'
            if link is None:
                proxy_url = app.config.get('LITTERBOX_PROXY_URL', '')
                proxy_secret = app.config.get('LITTERBOX_PROXY_SECRET', '')
                if proxy_url:
                    body = _get_multipart_encoder()(fields={
                        'time': expiry,
                        'fileToUpload': (filename, file.stream, 'application/octet-stream'),
                    })
                    with requests.post(
                        proxy_url.rstrip('/') + '/proxy/litterbox', data=body,
                        headers={'Content-Type': body.content_type,
                                 'X-Proxy-Secret': proxy_secret},
                        timeout=(10, 180), allow_redirects=False,
                    ) as response:
                        if response.status_code != 200:
                            raise ValueError(f'Proxy error (HTTP {response.status_code}).')
                        result = response.json()
                        link = result.get('url', '')
                else:
                    body = _get_multipart_encoder()(fields={
                        'reqtype': 'fileupload', 'time': expiry,
                        'fileToUpload': (filename, file.stream, 'application/octet-stream'),
                    })
                    with requests.post(
                        'https://litterbox.catbox.moe/resources/internals/api.php', data=body,
                        headers={'Content-Type': body.content_type}, timeout=(10, 180), allow_redirects=False,
                    ) as response:
                        response.raise_for_status()
                        link = response.text.strip()
                if not re.fullmatch(r'https://litter\.catbox\.moe/[A-Za-z0-9][A-Za-z0-9._-]*', link):
                    raise ValueError('Storage provider returned an invalid file link.')
                actual_provider = 'litterbox'
            uploads.append(save_share('file', filename, size, expires, url=link, provider=actual_provider,
                                      custom_key=custom_key, salt=salt, iv=iv_val, is_encrypted=is_encrypted))
            if custom_key and uploads[-1] is None:
                errors.append(f'{filename}: That custom code is already taken.')
                uploads.pop()
        except (requests.RequestException, ValueError, OSError, sqlite3.Error, psycopg.Error) as exc:
            if stored_blob:
                try:
                    delete_blobs([stored_blob])
                except (requests.RequestException, ValueError):
                    logger.warning('An unregistered private upload needs storage cleanup.')
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
            logger.warning('Upload failed (provider=%s; %s; upstream status=%s)', actual_provider, type(exc).__name__, status)
            message = 'Upload could not be completed. The storage provider or server may be unavailable.'
            if actual_provider == 'litterbox':
                if isinstance(exc, requests.Timeout):
                    message = 'Litterbox upload timed out. Please try again later.'
                elif status:
                    message = f'Litterbox rejected the server upload (HTTP {status}). Please try again later.'
                elif isinstance(exc, requests.RequestException):
                    message = 'Could not reach Litterbox. Please try again later.'
                else:
                    message = 'The Litterbox upload could not be completed. Please try again later.'
            errors.append(f'{filename}: {message}')
    return jsonify(success=bool(uploads), uploads=uploads, errors=errors), 200 if uploads else 400


@app.route('/upload-folder', methods=['POST'])
def upload_folder():
    """Upload multiple files as a single folder share with one code."""
    expiry = request.form.get('expire', '1h')
    custom_key = request.form.get('customKey', '').strip() or None
    if custom_key and not re.fullmatch(r'[A-Za-z0-9]{3,20}', custom_key):
        return error_response('Custom code must be 3-20 letters or numbers.', 400)
    if expiry not in expire_seconds:
        return error_response('Choose a valid expiration.', 400)
    # EFM1: the browser derives one share key, encrypts every file, then uploads
    # the ciphertext plus a GCM-authenticated manifest of names/sizes/IVs. The
    # server can verify structure but never the password, so params are strict.
    is_encrypted = request.form.get('isEncrypted') == '1'
    burn_after_download = request.form.get('burnAfterDownload') == '1'
    if is_encrypted and burn_after_download:
        return error_response(
            'Burn after download cannot be combined with password protection for files or folders.',
            400,
        )
    salt = request.form.get('salt') or None
    iv_val = request.form.get('iv') or None
    manifest = request.form.get('manifest') or None
    if is_encrypted or salt or iv_val or manifest:
        if not is_encrypted:
            # Stray encryption fields without the flag would silently drop the
            # password protection the sender asked for.
            return error_response('Encryption parameters provided without the isEncrypted flag.', 400)
        if not salt or not iv_val or not manifest:
            return error_response('Encryption parameters missing.', 400)
        if len(salt) > 24 or len(iv_val) > 16 or len(manifest) > MAX_MANIFEST_B64_CHARS:
            return error_response('Encryption parameters are too long.', 400)
        try:
            salt_bytes = base64.b64decode(salt, validate=True)
            iv_bytes = base64.b64decode(iv_val, validate=True)
            manifest_bytes = base64.b64decode(manifest, validate=True)
        except ValueError:
            return error_response('Encryption parameters must be valid base64.', 400)
        if len(salt_bytes) != 16:
            return error_response('Encryption salt must be 16 bytes.', 400)
        if len(iv_bytes) != 12:
            return error_response('Encryption IV must be 12 bytes.', 400)
        if not 32 <= len(manifest_bytes) <= MAX_MANIFEST_BYTES:
            return error_response('Encryption manifest is invalid.', 400)
    if not app.config['BLOB_READ_WRITE_TOKEN']:
        return error_response('AlienXFile Storage is temporarily unavailable.', 503)
    files = request.files.getlist('file')
    if not files or len(files) > 50:
        return error_response('Select between 1 and 50 files.', 400)
    batch_total_bytes = 0
    for f in files:
        f.stream.seek(0, 2)
        batch_total_bytes += f.stream.tell()
        f.stream.seek(0)
    retry_bytes = check_upload_byte_budget(batch_total_bytes)
    if retry_bytes is not None:
        body, status = error_response(
            f'Upload bandwidth limit reached. Try again in {retry_bytes} seconds.', 429,
        )
        return body, status, {'Retry-After': str(retry_bytes)}
    expires = time.time() + expire_seconds[expiry]
    file_list = []
    blobs_to_clean = []
    errors = []
    vercel_limit = app.config['UPLOAD_MAX_BYTES']
    litterbox_limit = min(app.config['LITTERBOX_MAX_BYTES'], MAX_FILE_BYTES)
    proxy_url = app.config.get('LITTERBOX_PROXY_URL', '')
    proxy_secret = app.config.get('LITTERBOX_PROXY_SECRET', '')
    stored_index = 0
    for file in files:
        filename = secure_filename(file.filename or '')
        if not filename or len(filename) > 255:
            errors.append('A file has an empty or overly long filename.')
            continue
        if Path(filename).suffix.lower() in banned_exts:
            errors.append(f'{filename}: This file extension is blocked.')
            continue
        # Encrypted batches store neutral object names: a password-less caller
        # must not learn filenames from storage URLs or upstream headers.
        storage_name = f'file-{stored_index}.bin' if is_encrypted else filename
        try:
            file.stream.seek(0, 2)
            size = file.stream.tell()
            file.stream.seek(0)
            if size > litterbox_limit:
                errors.append(f'{filename}: File too large for storage.')
                continue
            if size <= vercel_limit:
                with requests.put(BLOB_API + '/',
                                  params={'pathname': f'shares/{secrets.token_hex(16)}/{storage_name}'},
                                  data=file.stream if size else b'', headers={
                                      **blob_headers(), 'Content-Length': str(size),
                                      'Content-Type': 'application/octet-stream',
                                      'x-content-type': 'application/octet-stream',
                                      'x-vercel-blob-access': 'private', 'x-add-random-suffix': '0',
                                      'x-allow-overwrite': '0', 'x-cache-control-max-age': '60',
                                  }, timeout=(10, 180), allow_redirects=False) as response:
                    response.raise_for_status()
                    result = response.json()
                    if not 200 <= response.status_code < 300 or not isinstance(result, dict):
                        raise ValueError('Invalid storage response.')
                    link = checked_blob_url(result.get('url'))
                    blobs_to_clean.append(link)
                    file_list.append({'name': filename, 'url': link, 'size': size, 'provider': 'vercel'})
                    stored_index += 1
            else:
                if proxy_url:
                    body = _get_multipart_encoder()(fields={
                        'time': expiry,
                        'fileToUpload': (storage_name, file.stream, 'application/octet-stream'),
                    })
                    with requests.post(
                        proxy_url.rstrip('/') + '/proxy/litterbox', data=body,
                        headers={'Content-Type': body.content_type, 'X-Proxy-Secret': proxy_secret},
                        timeout=(10, 180), allow_redirects=False,
                    ) as response:
                        if response.status_code != 200:
                            raise ValueError(f'Proxy error (HTTP {response.status_code}).')
                        result = response.json()
                        link = result.get('url', '')
                else:
                    body = _get_multipart_encoder()(fields={
                        'reqtype': 'fileupload', 'time': expiry,
                        'fileToUpload': (storage_name, file.stream, 'application/octet-stream'),
                    })
                    with requests.post(
                        'https://litterbox.catbox.moe/resources/internals/api.php', data=body,
                        headers={'Content-Type': body.content_type}, timeout=(10, 180), allow_redirects=False,
                    ) as response:
                        response.raise_for_status()
                        link = response.text.strip()
                if not re.fullmatch(r'https://litter\.catbox\.moe/[A-Za-z0-9][A-Za-z0-9._-]*', link):
                    raise ValueError('Invalid storage link.')
                file_list.append({'name': filename, 'url': link, 'size': size, 'provider': 'litterbox'})
                stored_index += 1
        except (requests.RequestException, ValueError, OSError) as exc:
            errors.append(f'{filename}: Upload failed ({type(exc).__name__}).')
            continue
    if is_encrypted and errors:
        # All-or-nothing: the recipient's manifest is positional (index i in the
        # manifest decrypts file i), so a partially rejected batch would desync
        # names/IVs from stored files. Abort with no share and drop stored blobs.
        if blobs_to_clean:
            try:
                delete_blobs(blobs_to_clean)
            except (requests.RequestException, ValueError) as exc:
                # Log only the failure class and object count: never URLs,
                # filenames or anything derived from the password.
                logger.warning('Encrypted batch blob cleanup deferred (%s); %d object(s) remain private until deleted.',
                               type(exc).__name__, len(blobs_to_clean))
        detail = '; '.join(errors[:3])
        return error_response(detail, 400)
    if not file_list:
        detail = '; '.join(errors[:3]) if errors else 'No files were uploaded successfully.'
        return error_response(detail, 400)
    total_size = sum(f['size'] for f in file_list)
    folder_name = f'{len(file_list)} file' + ('s' if len(file_list) != 1 else '')
    if is_encrypted:
        # EFM1 envelope: authenticated manifest + plaintext serving table (names,
        # sizes, providers, URLs) that only the password holder can interpret.
        content_json = json.dumps({
            'enc': 1,
            'v': 1,
            'kdf': {'name': 'PBKDF2', 'iterations': 100000, 'hash': 'SHA-256'},
            'cipher': 'AES-GCM',
            'manifest': {'iv': iv_val, 'data': manifest},
            'files': file_list,
        })
        shared_kwargs = {'salt': salt, 'iv': iv_val, 'is_encrypted': True}
    else:
        content_json = json.dumps(file_list)
        shared_kwargs = {}
    try:
        shared = save_share('folder', folder_name, total_size, expires, content=content_json,
                            custom_key=custom_key, provider='vercel', **shared_kwargs)
        if shared is None:
            if blobs_to_clean:
                try:
                    delete_blobs(blobs_to_clean)
                except (requests.RequestException, ValueError):
                    pass
            return error_response('That custom code is already taken.', 409)
    except ValueError as exc:
        if blobs_to_clean:
            try:
                delete_blobs(blobs_to_clean)
            except (requests.RequestException, ValueError):
                pass
        return error_response(str(exc), 503)
    # Surface per-file failures alongside the successful share: a batch that
    # silently dropped files would look complete on the result panel.
    return jsonify(success=True, uploads=[shared], errors=errors)


@app.route('/upload-litterbox', methods=['POST'])
def upload_litterbox():
    """Accept a pre-uploaded Litterbox URL from the browser (direct upload path)."""
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    name = safe_share_name(data.get('name'), fallback='Shared File')
    size = data.get('size', 0)
    expire = data.get('expire', '1h')
    custom_key = (data.get('customKey') or '').strip() or None
    is_encrypted = data.get('isEncrypted') is True or data.get('isEncrypted') == '1'
    burn_after_download = data.get('burnAfterDownload') in (True, '1', 1)
    salt = data.get('salt') or None
    iv_val = data.get('iv') or None
    if is_encrypted and burn_after_download:
        return error_response(
            'Burn after download cannot be combined with password protection for files or folders.',
            400,
        )
    if custom_key and not re.fullmatch(r'[A-Za-z0-9]{3,20}', custom_key):
        return error_response('Custom code must be 3-20 letters or numbers.', 400)
    if expire not in expire_seconds:
        return error_response('Choose a valid share mode and expiration.', 400)
    if not re.fullmatch(LITTERBOX_URL_RE, url):
        return error_response('Invalid Litterbox URL.', 400)
    if not isinstance(size, (int, float)) or size < 0 or size > MAX_FILE_BYTES:
        return error_response('Invalid file size.', 400)
    if Path(name).suffix.lower() in banned_exts:
        return error_response(f'{name}: This file extension is blocked.', 400)
    retry_bytes = check_upload_byte_budget(int(size))
    if retry_bytes is not None:
        body, status = error_response(
            f'Upload bandwidth limit reached. Try again in {retry_bytes} seconds.', 429,
        )
        return body, status, {'Retry-After': str(retry_bytes)}
    try:
        shared = save_share('file', name, int(size), time.time() + expire_seconds[expire],
                            url=url, provider='litterbox', custom_key=custom_key,
                            salt=salt, iv=iv_val, is_encrypted=is_encrypted,
                            burn_after_download=burn_after_download)
        if shared is None:
            return error_response('That custom code is already taken.', 409)
    except ValueError as exc:
        return error_response(str(exc), 503)
    return jsonify(success=True, uploads=[shared], errors=[])


PREVIEW_EXTENSIONS = {
    'image': {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico', '.avif'},
    'video': {'.mp4', '.webm', '.ogv', '.mov', '.mkv'},
    'audio': {'.mp3', '.wav', '.ogg', '.flac', '.aac', '.m4a', '.wma'},
    'pdf':   {'.pdf'},
    'code':  {'.txt', '.md', '.py', '.js', '.ts', '.jsx', '.tsx', '.html', '.css', '.json',
              '.xml', '.yaml', '.yml', '.toml', '.sh', '.bash', '.c', '.cpp', '.h', '.hpp',
              '.java', '.rb', '.go', '.rs', '.sql', '.csv', '.log', '.ini', '.cfg', '.conf',
              '.php', '.r', '.swift', '.kt', '.scala', '.lua', '.pl', '.dart', '.vue', '.svelte',
              '.astro', '.tf', '.dockerfile', '.makefile', '.gitignore', '.env'},
}

# Exact lower-case file names that preview as code without a suffix.
PREVIEW_FILENAMES = {'dockerfile', 'makefile'}


def _preview_category(filename):
    name = Path(filename or '').name.lower()
    if not name:
        return None
    if name in PREVIEW_FILENAMES:
        return 'code'
    ext = Path(name).suffix
    if not ext and name.startswith('.') and len(name) > 1:
        # Path('.env').suffix is empty, but dotfiles are listed as suffixes.
        ext = name
    for category, exts in PREVIEW_EXTENSIONS.items():
        if ext in exts:
            return category
    return None


class ShareAccessError(Exception):
    """Raised by resolve_share_access() when a share cannot be accessed."""

    def __init__(self, message, status, *, headers=None, burn_pending_row=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.headers = headers or {}
        self.burn_pending_row = burn_pending_row


def find_share_by_key(db, key):
    """Look up a share by exact key first (preserving legacy & mixed-case custom codes),
    falling back to uppercase so generated uppercase codes also work when typed in lowercase
    or with grouping spaces (e.g. 'hqmb vlfz')."""
    if isinstance(key, str):
        key = re.sub(r'\s+', '', key)
    row = query(db, 'SELECT * FROM shares WHERE key = ?', (key,)).fetchone()
    if row is None and key != key.upper():
        row = query(db, 'SELECT * FROM shares WHERE key = ?', (key.upper(),)).fetchone()
    return row


def resolve_share_access(db, key, *, mode='content', expected_type=None,
                         consume_burn=False, defer_blob_delete=False):
    """Single centralized gatekeeper for every route and helper returning share data.

    Modes:
    - 'metadata': Read-only metadata/QR/share-page lookup (never leaks content for burn shares).
    - 'preview':  Public preview route (GET /api/preview/<key>); refuses burn shares.
    - 'content':  Returns share content (download, burn, bulk-download, folder routes, MCP).
                  Refuses burn shares on non-consuming / GET access with 409 + X-Burn-Confirm;
                  when consume_burn=True, atomically claims the burn share once.

    Returns (row, is_burned, cleanup_fn).
    """
    if isinstance(key, str):
        key = re.sub(r'\s+', '', key)
    if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9]{3,20}', key):
        raise ShareAccessError('Invalid or expired code. Enter a valid code below.', 404)
    row = find_share_by_key(db, key)
    if row is None:
        raise ShareAccessError('Invalid or expired code. Check the code or ask for a new share.', 404)
    if expected_type is not None and row['type'] != expected_type:
        label = 'Not a file share.' if expected_type == 'file' else f'Invalid {expected_type} share.'
        raise ShareAccessError(label, 404)
    if row['expires'] <= time.time():
        cleanup_expired(db)
        raise ShareAccessError('This share has expired. Ask the sender to upload it again.', 410)

    canonical_key = row['key']
    burned = is_burn_after_download(db, canonical_key)

    def _noop():
        return None

    if not burned:
        return row, False, _noop

    if mode == 'metadata':
        return row, True, _noop

    confirm_headers = {'X-Burn-Confirm': url_for('download_direct', key=canonical_key)}
    if mode == 'preview':
        raise ShareAccessError(
            'One-time burn shares cannot be previewed. Open the share page to reveal or download.',
            409,
            headers=confirm_headers,
            burn_pending_row=row,
        )

    if mode == 'content':
        # Never allow GET requests or non-consuming routes to read burn share content.
        if not consume_burn or (request and request.method == 'GET'):
            raise ShareAccessError(
                'One-time burn share requires explicit POST confirmation.',
                409,
                headers=confirm_headers,
                burn_pending_row=row,
            )
        if not consume_burn_share(db, row, delete_blob=not defer_blob_delete):
            raise ShareAccessError('This one-time share has already been opened and burned.', 410)

        blob_urls = []
        if defer_blob_delete:
            if row['type'] == 'file' and row['provider'] == 'vercel' and row['url']:
                blob_urls = [row['url']]
            elif row['type'] == 'folder':
                try:
                    blob_urls = [
                        f['url'] for f in folder_file_entries(row)
                        if f.get('provider', 'vercel') == 'vercel' and f.get('url')
                    ]
                except ValueError:
                    blob_urls = []

        cleaned = False

        def _cleanup_burned_blobs():
            nonlocal cleaned
            if cleaned or not blob_urls:
                return
            cleaned = True
            try:
                delete_blobs(blob_urls)
            except Exception:
                logger.warning('Burn-after-download blob cleanup deferred')

        return row, True, _cleanup_burned_blobs

    raise ValueError(f'Unknown share access mode: {mode!r}')


def _open_file_upstream(row):
    """Open a streaming upstream response for a file share row, or return (error_msg, status)."""
    url = row['url']
    if row['provider'] == 'litterbox':
        if not re.fullmatch(LITTERBOX_URL_RE, url or ''):
            return None, ('Invalid storage link.', 502)
        try:
            upstream = requests.get(url, headers={'User-Agent': LITTERBOX_REQUEST_UA},
                                    stream=True, timeout=(10, 60), allow_redirects=False)
            if upstream.status_code != 200:
                upstream.close()
                return None, ('Storage unavailable.', 502)
            return upstream, None
        except requests.RequestException:
            return None, ('Storage unavailable.', 502)
    if row['provider'] == 'vercel':
        try:
            upstream = requests.get(checked_blob_url(url),
                                    headers={'Authorization': blob_headers()['Authorization'], 'Accept-Encoding': 'identity'},
                                    stream=True, timeout=(10, 60), allow_redirects=False)
            if upstream.status_code != 200:
                upstream.close()
                return None, ('Storage unavailable.', 502)
            return upstream, None
        except (requests.RequestException, ValueError):
            return None, ('Storage unavailable.', 502)
    return None, ('Unknown storage provider.', 502)


def _read_file_inline_text(row):
    """Internal-only helper for MCP inline text reading (not reachable by any public route).

    Returns decoded full text for small (<= 100 KB) unencrypted code/text files,
    or None if binary, encrypted, unreadable, or truncated.
    """
    if row['type'] != 'file':
        return None
    if 'is_encrypted' in row.keys() and row['is_encrypted']:
        return None
    if (row['size'] or 0) > 100_000:
        return None
    if _preview_category(row['name'] or '') != 'code':
        return None
    upstream, err = _open_file_upstream(row)
    if err is not None:
        return None
    text = b''
    try:
        for chunk in upstream.iter_content(chunk_size=8192):
            text += chunk
            if len(text) > 100_000:
                return None
    finally:
        upstream.close()
    try:
        return text.decode('utf-8', errors='replace')
    except Exception:
        return text.decode('latin-1', errors='replace')


@app.route('/api/preview/<key>')
def preview_file(key):
    db = get_db()
    try:
        row, _, _ = resolve_share_access(db, key, mode='preview', expected_type='file')
    except ShareAccessError as exc:
        body, status = error_response(exc.message, exc.status)
        return body, status, exc.headers
    if 'is_encrypted' in row.keys() and row['is_encrypted']:
        return error_response('Encrypted shares preview after unlocking.', 400)
    category = _preview_category(row['name'] or '')
    if not category:
        return error_response('No preview available for this file type.', 400)
    upstream, err = _open_file_upstream(row)
    if err is not None:
        return error_response(err[0], err[1])
    if category == 'code':
        content = upstream.iter_content(chunk_size=8192)
        text = b''
        for chunk in content:
            text += chunk
            if len(text) > 100_000:
                break
        upstream.close()
        try:
            decoded = text.decode('utf-8', errors='replace')
        except Exception:
            decoded = text.decode('latin-1', errors='replace')
        return jsonify(content=decoded, name=row['name'], truncated=len(text) > 100_000)
    content_type = upstream.headers.get('Content-Type', 'application/octet-stream')
    response = Response(upstream.iter_content(chunk_size=64 * 1024), content_type=content_type)
    response.headers['Content-Length'] = str(row['size'])
    response.call_on_close(upstream.close)
    return response


def _burn_pending_share_dict(row):
    canonical_key = row['key']
    return {
        'key': canonical_key, 'name': row['name'], 'type': row['type'],
        'size': row['size'], 'expires': datetime.fromtimestamp(row['expires'], timezone.utc).isoformat(),
        'storageProvider': row['provider'] if row['type'] == 'file' else None,
        'page_url': url_for('download_details', key=canonical_key, _external=True),
        'link': url_for('download_direct', key=canonical_key, _external=True),
        'is_encrypted': bool(row['is_encrypted'] if 'is_encrypted' in row.keys() else 0),
        'burn_after_download': True, 'burn_pending': True,
    }


@app.route('/qr/<key>', endpoint='share_qr')
@app.route('/share/<key>', endpoint='download_details')
@app.route('/download/<key>', methods=['GET', 'POST'], endpoint='download_direct')
@app.route('/burn/<key>', methods=['POST'], endpoint='burn_consume')
def download_share(key):
    db = get_db()
    if request.endpoint in ('share_qr', 'download_details'):
        try:
            row, burned, _ = resolve_share_access(db, key, mode='metadata')
        except ShareAccessError as exc:
            return error_response(exc.message, exc.status)
        canonical_key = row['key']
        if request.endpoint == 'share_qr':
            image = _get_qrcode().make(url_for('download_details', key=canonical_key, _external=True),
                                       image_factory=_get_svg_path_image())
            output = BytesIO()
            image.save(output)
            return Response(output.getvalue(), mimetype='image/svg+xml')
        if burned:
            return render_template('download.html', share=_burn_pending_share_dict(row))
        try:
            share = share_details(row, page=True)
        except ValueError:
            return error_response('Folder data is corrupt.', 500)
        return render_template('download.html', share=share)

    # Content-serving endpoints: /download/<key> (GET/POST) and /burn/<key> (POST).
    try:
        row, burned, cleanup_burned = resolve_share_access(
            db, key, mode='content',
            consume_burn=(request.method == 'POST'),
            defer_blob_delete=True,
        )
    except ShareAccessError as exc:
        if exc.burn_pending_row is not None and exc.status == 409:
            resp = app.make_response(render_template(
                'download.html',
                share=_burn_pending_share_dict(exc.burn_pending_row),
            ))
            resp.status_code = 409
            for h_name, h_val in exc.headers.items():
                resp.headers[h_name] = h_val
            return resp
        return error_response(exc.message, exc.status)

    is_direct_file = (
        request.endpoint == 'download_direct'
        or (request.endpoint == 'burn_consume' and row['type'] == 'file')
    ) and row['type'] == 'file'

    if is_direct_file:
        if row['provider'] == 'litterbox':
            if not re.fullmatch(LITTERBOX_URL_RE, row['url'] or ''):
                return error_response('This file has an invalid storage link. Ask the sender to share it again.', 502)
            return redirect(row['url'])
        if row['provider'] != 'vercel':
            return error_response('This file has an unknown storage provider. Ask the sender to share it again.', 502)
        try:
            upstream = requests.get(checked_blob_url(row['url']),
                                    headers={'Authorization': blob_headers()['Authorization'], 'Accept-Encoding': 'identity'},
                                    stream=True, timeout=(10, 60), allow_redirects=False)
        except (requests.RequestException, ValueError):
            cleanup_burned()
            return error_response('File storage is temporarily unavailable. Please try again.', 502)
        if upstream.status_code != 200:
            upstream.close()
            cleanup_burned()
            return error_response('This file is unavailable from storage. Ask the sender to share it again.', 502)
        response = Response(upstream.iter_content(chunk_size=64 * 1024), content_type='application/octet-stream')
        response.headers.set('Content-Disposition', 'attachment', filename=secure_filename(row['name']) or 'download')
        response.headers['Content-Length'] = str(row['size'])

        def _close_and_cleanup():
            try:
                upstream.close()
            finally:
                cleanup_burned()

        response.call_on_close(_close_and_cleanup)
        return response

    # One-time burn folder shares stream as a ZIP on explicit POST, then clean up blobs.
    if burned and row['type'] == 'folder' and not (row['is_encrypted'] if 'is_encrypted' in row.keys() else 0):
        try:
            files = folder_file_entries(row)
        except ValueError:
            cleanup_burned()
            return error_response('Folder data is corrupt.', 500)
        zip_buf = BytesIO()
        found = 0
        total_bytes = 0
        used_names = set()
        with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            for file_info in files:
                try:
                    url = validated_storage_url(file_info.get('url'), file_info.get('provider', 'vercel'))
                    if file_info.get('provider') == 'litterbox':
                        resp = requests.get(url, timeout=(10, 60))
                    else:
                        resp = requests.get(url,
                                            headers={'Authorization': blob_headers()['Authorization'], 'Accept-Encoding': 'identity'},
                                            timeout=(10, 60))
                    if resp.status_code == 200:
                        content = resp.content
                        total_bytes += len(content)
                        if total_bytes > MAX_ZIP_TOTAL_BYTES:
                            continue
                        zf.writestr(zip_entry_name(file_info.get('name'), used_names), content)
                        found += 1
                except (requests.RequestException, ValueError):
                    continue
        cleanup_burned()
        if not found:
            return error_response('No files could be downloaded.', 500)
        zip_buf.seek(0)
        response = Response(zip_buf.getvalue(), mimetype='application/zip')
        response.headers.set('Content-Disposition', 'attachment',
                             filename=safe_share_name(row['name'], fallback='folder') + '.zip')
        return response

    try:
        share = share_details(row, page=True)
    except ValueError:
        cleanup_burned()
        return error_response('Folder data is corrupt.', 500)
    if burned:
        cleanup_burned()
        share['burn_after_download'] = True
        share['burned_now'] = True
    return render_template('download.html', share=share)


@app.route('/bulk-download', methods=['POST'])
def bulk_download():
    data = request.get_json(silent=True) or {}
    keys = data.get('keys', [])
    if not keys or not isinstance(keys, list) or len(keys) > 10:
        return jsonify(error='Provide 1-10 share keys.'), 400
    db = get_db()
    zip_buf = BytesIO()
    found = 0
    burn_rejected = 0
    total_bytes = 0
    used_names = set()
    with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for key in keys:
            try:
                row, _, _ = resolve_share_access(
                    db, key, mode='content', expected_type='file', consume_burn=False,
                )
            except ShareAccessError as exc:
                if exc.status == 409:
                    burn_rejected += 1
                continue
            try:
                url = validated_storage_url(row['url'], row['provider'])
                if row['provider'] == 'litterbox':
                    resp = requests.get(url, timeout=(10, 60))
                    if resp.status_code == 200:
                        content = resp.content
                        total_bytes += len(content)
                        if total_bytes > MAX_ZIP_TOTAL_BYTES:
                            continue
                        zf.writestr(zip_entry_name(row['name'], used_names), content)
                        found += 1
                elif row['provider'] == 'vercel':
                    resp = requests.get(url,
                                        headers={'Authorization': blob_headers()['Authorization'], 'Accept-Encoding': 'identity'},
                                        timeout=(10, 60))
                    if resp.status_code == 200:
                        content = resp.content
                        total_bytes += len(content)
                        if total_bytes > MAX_ZIP_TOTAL_BYTES:
                            continue
                        zf.writestr(zip_entry_name(row['name'], used_names), content)
                        found += 1
            except (requests.RequestException, ValueError):
                continue
    if not found:
        if burn_rejected:
            return jsonify(error='One-time burn shares cannot be downloaded in bulk. Download each burn share individually.'), 409
        return jsonify(error='No valid files found for the provided codes.'), 404
    zip_buf.seek(0)
    return Response(zip_buf.getvalue(), mimetype='application/zip',
                    headers={'Content-Disposition': f'attachment; filename="alienxfile-{found}-files.zip"'})


def folder_file_entries(row):
    """Stored file table for a folder share: plain list, or the EFM1 wrapper's
    `files` table for an encrypted share. Raises ValueError when corrupt."""
    try:
        parsed = json.loads(row['content'])
    except (json.JSONDecodeError, TypeError):
        raise ValueError('Folder data is corrupt.')
    is_enc = row['is_encrypted'] if 'is_encrypted' in row.keys() else 0
    entries = (parsed.get('files') if isinstance(parsed, dict) else None) if is_enc else parsed
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError('Folder data is corrupt.')
    return entries


@app.route('/download-folder/<key>/<int:index>')
def download_folder_file(key, index):
    """Stream a single file from a folder share by index."""
    db = get_db()
    try:
        row, _, _ = resolve_share_access(
            db, key, mode='content', expected_type='folder', consume_burn=False,
        )
    except ShareAccessError as exc:
        body, status = error_response(exc.message, exc.status)
        return body, status, exc.headers
    try:
        files = folder_file_entries(row)
    except ValueError:
        return error_response('Folder data is corrupt.', 500)
    if index < 0 or index >= len(files):
        return error_response('Invalid file index.', 404)
    file_info = files[index]
    is_enc = row['is_encrypted'] if 'is_encrypted' in row.keys() else 0
    # Encrypted shares hand out ciphertext; never advertise the stored filename
    # in headers a caller sees before unlocking.
    download_name = f'file-{index}' if is_enc else (secure_filename(file_info.get('name', '')) or 'download')
    provider = file_info.get('provider', 'vercel')
    try:
        url = validated_storage_url(file_info.get('url'), provider)
    except ValueError:
        return error_response('Invalid storage link.', 502)
    try:
        if provider == 'litterbox':
            # Encrypted bytes are proxied (not redirected) so the browser can
            # decrypt them same-origin without any cross-origin fetch.
            if is_enc:
                resp = requests.get(url, timeout=(10, 60), allow_redirects=False, stream=True)
            else:
                resp = requests.get(url, timeout=(10, 60), allow_redirects=False)
        else:
            resp = requests.get(url,
                                headers={'Authorization': blob_headers()['Authorization'], 'Accept-Encoding': 'identity'},
                                stream=True, timeout=(10, 60), allow_redirects=False)
    except (requests.RequestException, ValueError):
        return error_response('File storage is temporarily unavailable.', 502)
    if resp.status_code != 200:
        resp.close()
        return error_response('File is unavailable.', 502)
    if provider == 'litterbox' and not is_enc:
        return redirect(url)
    response = Response(resp.iter_content(chunk_size=64 * 1024), content_type='application/octet-stream')
    response.headers.set('Content-Disposition', 'attachment', filename=download_name)
    response.headers['Content-Length'] = str(file_info.get('size', 0))
    response.call_on_close(resp.close)
    return response


@app.route('/download-folder-zip/<key>')
def download_folder_zip(key):
    """Download all files in a folder share as a ZIP."""
    db = get_db()
    try:
        row, _, _ = resolve_share_access(
            db, key, mode='content', expected_type='folder', consume_burn=False,
        )
    except ShareAccessError as exc:
        body, status = error_response(exc.message, exc.status)
        return body, status, exc.headers
    if row['is_encrypted'] if 'is_encrypted' in row.keys() else 0:
        # The server cannot decrypt: the recipient unlocks on the share page and
        # the browser builds the archive from decrypted bytes.
        return error_response('This share is password-protected. Open the share page, enter '
                              'the password and download the files or the ZIP there.', 400)
    try:
        files = folder_file_entries(row)
    except ValueError:
        return error_response('Folder data is corrupt.', 500)
    zip_buf = BytesIO()
    found = 0
    total_bytes = 0
    used_names = set()
    with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for file_info in files:
            try:
                url = validated_storage_url(file_info.get('url'), file_info.get('provider', 'vercel'))
                if file_info.get('provider') == 'litterbox':
                    resp = requests.get(url, timeout=(10, 60))
                else:
                    resp = requests.get(url,
                                        headers={'Authorization': blob_headers()['Authorization'], 'Accept-Encoding': 'identity'},
                                        timeout=(10, 60))
                if resp.status_code == 200:
                    content = resp.content
                    total_bytes += len(content)
                    if total_bytes > MAX_ZIP_TOTAL_BYTES:
                        continue
                    zf.writestr(zip_entry_name(file_info.get('name'), used_names), content)
                    found += 1
            except (requests.RequestException, ValueError):
                continue
    if not found:
        return error_response('No files could be downloaded.', 500)
    zip_buf.seek(0)
    response = Response(zip_buf.getvalue(), mimetype='application/zip')
    response.headers.set('Content-Disposition', 'attachment',
                         filename=safe_share_name(row['name'], fallback='folder') + '.zip')
    return response


@app.route('/download-folder-cipher/<key>')
def download_folder_cipher(key):
    """All ciphertext for an encrypted folder share in one framed response.

    One request keeps the ZIP flow inside the shared lookup rate bucket instead
    of one request per file. Frames are raw ciphertext; only the password holder
    can decrypt them, and the manifest binding names/IVs stays authenticated.
    """
    db = get_db()
    try:
        row, _, _ = resolve_share_access(
            db, key, mode='content', expected_type='folder', consume_burn=False,
        )
    except ShareAccessError as exc:
        body, status = error_response(exc.message, exc.status)
        return body, status, exc.headers
    if not (row['is_encrypted'] if 'is_encrypted' in row.keys() else 0):
        return error_response('This share is not password-protected. Use Download All as ZIP.', 400)
    try:
        files = folder_file_entries(row)
    except ValueError:
        return error_response('Folder data is corrupt.', 500)
    if not 1 <= len(files) <= 50:
        return error_response('Folder data is corrupt.', 500)
    if not _CIPHER_BUNDLE_SLOTS.acquire(blocking=False):
        return error_response('Too many concurrent archive downloads. Try again shortly.', 429)
    released = False

    def release_slot():
        nonlocal released
        if not released:
            released = True
            _CIPHER_BUNDLE_SLOTS.release()

    handed_off = False
    try:
        frames = []
        frame_sizes = []
        total_bytes = 0
        for file_info in files:
            provider = file_info.get('provider', 'vercel')
            try:
                url = validated_storage_url(file_info.get('url'), provider)
                if provider == 'litterbox':
                    resp = requests.get(url, timeout=(10, 60), allow_redirects=False, stream=True)
                else:
                    resp = requests.get(url,
                                        headers={'Authorization': blob_headers()['Authorization'],
                                                 'Accept-Encoding': 'identity'},
                                        stream=True, timeout=(10, 60), allow_redirects=False)
            except (requests.RequestException, ValueError):
                return error_response('File storage is temporarily unavailable.', 502)
            if resp.status_code != 200:
                resp.close()
                return error_response('File is unavailable.', 502)
            # Stream with a running total: never buffer more than the archive
            # limit before deciding the share is too large. Chunks are kept
            # as-is (no join) so the response can yield them without a second
            # full copy.
            parts = []
            frame_size = 0
            too_large = False
            try:
                for chunk in resp.iter_content(chunk_size=65536):
                    total_bytes += len(chunk)
                    if total_bytes > MAX_ZIP_TOTAL_BYTES:
                        too_large = True
                        break
                    parts.append(chunk)
                    frame_size += len(chunk)
            finally:
                resp.close()
            if too_large:
                return error_response('This share is too large to download in one archive. '
                                      'Download the files individually.', 400)
            frames.append(parts)
            frame_sizes.append(frame_size)
        # Same bytes on the wire as the old single-buffer build (magic + count +
        # length-prefixed frames), but yielded straight from the fetched chunks:
        # no bytearray growth copies and no final bytes() copy of the bundle.
        body_size = 9 + sum(4 + size for size in frame_sizes)

        def stream_bundle():
            try:
                yield CIPHER_BUNDLE_MAGIC
                yield len(frames).to_bytes(4, 'little')
                for parts, size in zip(frames, frame_sizes):
                    yield size.to_bytes(4, 'little')
                    for chunk in parts:
                        yield chunk
            finally:
                release_slot()

        response = Response(_BundleStream(stream_bundle(), release_slot),
                            content_type='application/octet-stream',
                            headers={'Content-Length': str(body_size), 'Cache-Control': 'no-store'})
        handed_off = True
        return response
    finally:
        if not handed_off:
            release_slot()


@app.route('/api/url-meta', methods=['POST'])
def url_meta():
    data = request.get_json(silent=True) or {}
    url = (data.get('url') or '').strip()
    if not url or not url.startswith(('http://', 'https://')):
        return jsonify(error='Provide a valid URL.'), 400
    try:
        current = url
        resp = None
        for _ in range(URL_META_MAX_REDIRECTS + 1):
            parsed = urlparse(current)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname:
                return jsonify(error='Provide a valid URL.'), 400
            if _is_private_host(parsed.hostname):
                return jsonify(error='Fetching private/internal URLs is not allowed.'), 403
            resp = requests.get(current, timeout=(5, 10), headers={
                'User-Agent': 'Mozilla/5.0 (compatible; AlienXFile/2.0)',
                'Accept': 'text/html',
            }, allow_redirects=False)
            if resp.status_code not in (301, 302, 303, 307, 308):
                break
            location = (resp.headers.get('Location') or '').strip()
            if not location:
                break
            resp.close()
            resp = None
            current = urljoin(current, location)
        else:
            return jsonify(error='Too many redirects.'), 400
        if resp.status_code != 200:
            status = resp.status_code
            resp.close()
            return jsonify(error=f'Could not fetch URL (HTTP {status}).'), 402
        body = resp.text[:100_000]
        resp.close()
        title = ''
        desc = ''
        for pattern, attr in [
            (r'<title[^>]*>(.*?)</title>', 'title'),
            (r'<meta[^>]*property=["\']og:title["\'][^>]*content=["\']([^"\']+)', 'og_title'),
            (r'<meta[^>]*content=["\']([^"\']+)["\'][^>]*property=["\']og:title', 'og_title2'),
            (r'<meta[^>]*name=["\']description["\'][^>]*content=["\']([^"\']+)', 'desc'),
            (r'<meta[^>]*property=["\']og:description["\'][^>]*content=["\']([^"\']+)', 'og_desc'),
            (r'<meta[^>]*content=["\']([^"\']+)["\'][^>]*property=["\']og:description', 'og_desc2'),
        ]:
            m = re.search(pattern, body, re.IGNORECASE | re.DOTALL)
            if m:
                val = html_mod.unescape(m.group(1).strip())
                if attr == 'title' and not title:
                    title = val[:200]
                elif attr.startswith('og_title') and not title:
                    title = val[:200]
                elif attr == 'desc' and not desc:
                    desc = val[:500]
                elif attr.startswith('og_desc') and not desc:
                    desc = val[:500]
        if not title:
            title = parsed.netloc or url[:100]
        return jsonify(title=title, description=desc, url=url)
    except (requests.RequestException, ValueError):
        return jsonify(error='Could not fetch URL metadata.'), 502


@app.errorhandler(HTTPException)
def http_error(exc):
    messages = {400: 'The request could not be read. Please try again.',
                404: 'Page not found. Enter a share code below.',
                405: 'This request method is not supported.',
                413: (f'Upload too large. AlienXFile Storage allows up to {template_settings()["upload_limit_label"]} per file; Litterbox up to 1 GB. Hosting limits may be lower.'
                      if request.path == '/upload' else 'The submitted code is too long. Enter a valid code.'),
                500: 'Something went wrong. Please try again later.'}
    body, status = error_response(messages.get(exc.code, exc.description), exc.code)
    response = app.make_response((body, status))
    for name, value in exc.get_headers():
        if name.lower() != 'content-type':
            response.headers[name] = value
    return response


@app.errorhandler(sqlite3.Error)
@app.errorhandler(psycopg.Error)
def database_error(exc):
    logger.error('Share database unavailable (%s)', type(exc).__name__)
    return error_response('Share storage is temporarily unavailable. Please try again later.', 503)


# MCP & Feature blueprints imported last so circular imports resolve cleanly.
from mcp import LOOKUP_TOOLS, mcp_bp, mcp_rpc_error, mcp_rpc_id, mcp_request_payload  # noqa: E402
from features import (  # noqa: E402
    consume_burn_share,
    ensure_feature_tables,
    features_bp,
    is_burn_after_download,
    mark_burn_after_download,
)

from oauth.blueprint import oauth_bp  # noqa: E402

app.register_blueprint(mcp_bp)
app.register_blueprint(oauth_bp)
app.register_blueprint(features_bp)
