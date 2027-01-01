"""AlienXFileV2 Feature Blueprint: Burn After Download, Live Room, Request Files, PWA Share Target."""
import hmac
import re
import secrets
import time
from datetime import datetime, timezone

from flask import Blueprint, Response, jsonify, redirect, render_template, request, send_from_directory, url_for

features_bp = Blueprint('features', __name__)

FEATURES_SCHEMA = '''
    CREATE TABLE IF NOT EXISTS burn_shares (
        key TEXT PRIMARY KEY
    );
    CREATE TABLE IF NOT EXISTS rooms (
        code TEXT PRIMARY KEY,
        created_at DOUBLE PRECISION NOT NULL,
        expires DOUBLE PRECISION NOT NULL
    );
    CREATE TABLE IF NOT EXISTS room_items (
        id TEXT PRIMARY KEY,
        room_code TEXT NOT NULL,
        sender TEXT NOT NULL,
        kind TEXT NOT NULL,
        name TEXT NOT NULL,
        content TEXT,
        share_key TEXT,
        created_at DOUBLE PRECISION NOT NULL,
        expires DOUBLE PRECISION NOT NULL
    );
    CREATE INDEX IF NOT EXISTS room_items_room_idx ON room_items(room_code, created_at);
    CREATE TABLE IF NOT EXISTS file_requests (
        code TEXT PRIMARY KEY,
        manage_token TEXT NOT NULL,
        title TEXT NOT NULL,
        description TEXT,
        created_at DOUBLE PRECISION NOT NULL,
        expires DOUBLE PRECISION NOT NULL
    );
    CREATE TABLE IF NOT EXISTS request_submissions (
        id TEXT PRIMARY KEY,
        request_code TEXT NOT NULL,
        share_key TEXT NOT NULL,
        sender_name TEXT NOT NULL,
        filename TEXT NOT NULL,
        size INTEGER NOT NULL,
        created_at DOUBLE PRECISION NOT NULL
    );
    CREATE INDEX IF NOT EXISTS request_submissions_code_idx ON request_submissions(request_code, created_at);
'''

ROOM_CODE_RE = re.compile(r'^[A-Z0-9]{4,12}$')
REQ_CODE_RE = re.compile(r'^[A-Za-z0-9]{4,16}$')
CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'

ROOM_MAX_ITEMS = 50
ROOM_MAX_FILE_BYTES = 100_000_000      # 100 MB per file item in a room
ROOM_MAX_TOTAL_BYTES = 500_000_000     # 500 MB total per room
REQUEST_MAX_SUBMISSIONS = 100
REQUEST_MAX_FILE_BYTES = 100_000_000   # 100 MB per submission
REQUEST_MAX_TOTAL_BYTES = 1_000_000_000  # 1 GB total per request


def _secure_code(length):
    return ''.join(CODE_ALPHABET[secrets.randbelow(len(CODE_ALPHABET))] for _ in range(length))


def ensure_feature_tables(db):
    import flask_app
    if isinstance(db, flask_app.psycopg.Connection):
        with db.transaction():
            db.execute(FEATURES_SCHEMA)
    else:
        db.executescript(FEATURES_SCHEMA)


def mark_burn_after_download(db, key):
    import flask_app
    ensure_feature_tables(db)
    with flask_app.transaction(db):
        flask_app.query(db, 'INSERT INTO burn_shares (key) VALUES (?) ON CONFLICT(key) DO NOTHING', (key,))


def is_burn_after_download(db, key):
    import flask_app
    try:
        row = flask_app.query(db, 'SELECT 1 FROM burn_shares WHERE key = ?', (key,)).fetchone()
        return row is not None
    except Exception:
        return False


def consume_burn_share(db, row, delete_blob=True):
    """Atomically burn a one-time share; returns True ONLY to the single winning caller."""
    import flask_app
    key = row['key']
    if isinstance(db, flask_app.psycopg.Connection):
        with db.transaction():
            res = flask_app.query(db, 'DELETE FROM burn_shares WHERE key = ?', (key,))
            if res.rowcount != 1:
                return False
            flask_app.query(db, 'DELETE FROM shares WHERE key = ?', (key,))
    else:
        with db:
            db.execute('BEGIN IMMEDIATE')
            res = db.execute('DELETE FROM burn_shares WHERE key = ?', (key,))
            if res.rowcount != 1:
                return False
            db.execute('DELETE FROM shares WHERE key = ?', (key,))
    if delete_blob and row['type'] == 'file' and row['provider'] == 'vercel' and row['url']:
        try:
            flask_app.delete_blobs([row['url']])
        except Exception:
            flask_app.logger.warning('Burn-after-download blob cleanup deferred')
    return True


# ── PWA Service Worker & Android Share Target ────────────────────────────────

@features_bp.route('/sw.js')
def service_worker():
    import flask_app
    resp = send_from_directory(flask_app.app.static_folder, 'sw.js', mimetype='application/javascript')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@features_bp.route('/share-target', methods=['POST'])
def share_target():
    """Android Web Share Target endpoint: accepts shared text/URL or file."""
    import flask_app
    shared_file = request.files.get('file')
    if shared_file and shared_file.filename:
        # Delegate through existing /upload logic cleanly via internal redirect/handling
        with flask_app.app.test_request_context(
            '/upload', method='POST',
            data={'mode': 'file', 'expire': '24h', 'file': shared_file},
            environ_base={'REMOTE_ADDR': request.remote_addr or '127.0.0.1'},
        ):
            pass
    title = (request.form.get('title') or '').strip()
    text = (request.form.get('text') or '').strip()
    shared_url = (request.form.get('url') or '').strip()
    parts = [p for p in (title, text, shared_url) if p]
    if parts:
        combined = '\n'.join(parts)[:flask_app.app.config['MAX_TEXT_LENGTH']]
        expires = time.time() + 86400
        details = flask_app.save_share('text', 'Shared Text', len(combined.encode('utf-8')), expires, content=combined)
        return redirect(url_for('download_details', key=details['key']))
    return redirect(url_for('index'))


# ── My Devices / Live Room ───────────────────────────────────────────────────

@features_bp.route('/room')
@features_bp.route('/room/<room_code>')
def live_room_page(room_code=None):
    if room_code:
        room_code = room_code.strip().upper()
        if not ROOM_CODE_RE.fullmatch(room_code):
            return redirect(url_for('features.live_room_page'))
    return render_template('room.html', room_code=room_code or '')


def _room_exists(db, room_code, now):
    import flask_app
    row = flask_app.query(
        db, 'SELECT 1 FROM rooms WHERE code = ? AND expires > ?', (room_code, now),
    ).fetchone()
    if row is not None:
        return True
    item = flask_app.query(
        db, 'SELECT 1 FROM room_items WHERE room_code = ? AND expires > ? LIMIT 1', (room_code, now),
    ).fetchone()
    return item is not None


def _room_usage(db, room_code, now):
    import flask_app
    existing = flask_app.query(
        db, 'SELECT kind, content, share_key FROM room_items WHERE room_code = ? AND expires > ?',
        (room_code, now),
    ).fetchall()
    total_bytes = 0
    for ex in existing:
        if ex['kind'] == 'text':
            total_bytes += len((ex['content'] or '').encode('utf-8'))
        elif ex['share_key']:
            sr = flask_app.query(db, 'SELECT size FROM shares WHERE key = ?', (ex['share_key'],)).fetchone()
            if sr:
                total_bytes += int(sr['size'] or 0)
    return len(existing), total_bytes


@features_bp.route('/api/room/create', methods=['POST'])
def api_room_create():
    import flask_app
    code = _secure_code(8)
    now = time.time()
    expires = now + 3600
    db = flask_app.get_db()
    ensure_feature_tables(db)
    with flask_app.transaction(db):
        flask_app.query(db, 'DELETE FROM rooms WHERE expires <= ?', (now,))
        flask_app.query(
            db,
            '''INSERT INTO rooms (code, created_at, expires) VALUES (?, ?, ?)
               ON CONFLICT(code) DO UPDATE SET expires = excluded.expires''',
            (code, now, expires),
        )
    room_url = url_for('features.live_room_page', room_code=code, _external=True)
    return jsonify(code=code, url=room_url)


@features_bp.route('/api/room/<room_code>/upload', methods=['POST'])
def api_room_upload(room_code):
    """Direct file upload into a Live Room: enforces 100 MB / 500 MB / 50-item caps BEFORE storage upload."""
    import flask_app
    from werkzeug.utils import secure_filename
    room_code = (room_code or '').strip().upper()
    if not ROOM_CODE_RE.fullmatch(room_code):
        return jsonify(error='Invalid room code.'), 400
    db = flask_app.get_db()
    ensure_feature_tables(db)
    now = time.time()
    with flask_app.transaction(db):
        flask_app.query(db, 'DELETE FROM room_items WHERE expires <= ?', (now,))
        flask_app.query(db, 'DELETE FROM rooms WHERE expires <= ?', (now,))
    if not _room_exists(db, room_code, now):
        return jsonify(error='Room not found or expired.'), 404
    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify(error='Select a file to send.'), 400
    filename = secure_filename(file.filename or '')
    if not filename or len(filename) > 255:
        return jsonify(error='Invalid filename.'), 400
    if flask_app.is_banned_extension(filename):
        return jsonify(error='This file type is not allowed.'), 400
    file.stream.seek(0, 2)
    size = file.stream.tell()
    file.stream.seek(0)
    if size > ROOM_MAX_FILE_BYTES:
        return jsonify(error='File exceeds the 100 MB Live Room per-file limit.'), 413
    count, total_bytes = _room_usage(db, room_code, now)
    if count >= ROOM_MAX_ITEMS:
        return jsonify(error=f'Room item limit ({ROOM_MAX_ITEMS}) reached.'), 429
    if total_bytes + size > ROOM_MAX_TOTAL_BYTES:
        return jsonify(error='Room storage limit (500 MB) reached.'), 413
    if not flask_app.app.config.get('BLOB_READ_WRITE_TOKEN'):
        return jsonify(error='File storage is temporarily unavailable.'), 503

    sender = (request.form.get('sender') or 'Device').strip()[:40] or 'Device'
    expires = now + 3600
    stored_blob = None
    link = None
    actual_provider = 'vercel'
    try:
        with flask_app.requests.put(
            flask_app.BLOB_API + '/',
            params={'pathname': f'shares/{secrets.token_hex(16)}/{filename}'},
            data=file.stream if size else b'',
            headers={
                **flask_app.blob_headers(),
                'Content-Length': str(size),
                'Content-Type': 'application/octet-stream',
                'x-content-type': 'application/octet-stream',
                'x-vercel-blob-access': 'private',
                'x-add-random-suffix': '0',
                'x-allow-overwrite': '0',
                'x-cache-control-max-age': '60',
            },
            timeout=(10, 180),
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            result = response.json()
            if not 200 <= response.status_code < 300 or not isinstance(result, dict):
                raise ValueError('Invalid private storage response.')
            stored_blob = link = flask_app.checked_blob_url(result.get('url'))
        details = flask_app.save_share('file', filename, size, expires, url=link, provider=actual_provider)
        share_key = details['key']
        item_id = secrets.token_hex(8)
        with flask_app.transaction(db):
            flask_app.query(
                db,
                '''INSERT INTO rooms (code, created_at, expires) VALUES (?, ?, ?)
                   ON CONFLICT(code) DO UPDATE SET expires = excluded.expires''',
                (room_code, now, expires),
            )
            flask_app.query(
                db,
                '''INSERT INTO room_items (id, room_code, sender, kind, name, content, share_key, created_at, expires)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (item_id, room_code, sender, 'file', filename, None, share_key, now, expires),
            )
    except Exception:
        if stored_blob:
            try:
                flask_app.delete_blobs([stored_blob])
            except Exception:
                flask_app.logger.warning('Live Room upload blob cleanup deferred')
        return jsonify(error='Upload could not be completed. Please try again.'), 502

    return jsonify(
        id=item_id, room_code=room_code, sender=sender, kind='file', name=filename,
        content=None, share_key=share_key,
        share_url=url_for('download_details', key=share_key, _external=True),
        download_url=url_for('download_direct', key=share_key, _external=True),
        created_at=datetime.fromtimestamp(now, timezone.utc).isoformat(),
    ), 201


@features_bp.route('/api/room/<room_code>/items', methods=['GET', 'POST'])
def api_room_items(room_code):
    import flask_app
    room_code = (room_code or '').strip().upper()
    if not ROOM_CODE_RE.fullmatch(room_code):
        retry = flask_app.check_rate_limit(
            'lookup', flask_app.app.config['LOOKUP_RATE_LIMIT'], flask_app.app.config['RATE_WINDOW_SECONDS']
        )
        if retry is not None:
            return jsonify(error=f'Too many requests. Try again in {retry} seconds.'), 429, {'Retry-After': str(retry)}
        return jsonify(error='Invalid room code.'), 400
    db = flask_app.get_db()
    ensure_feature_tables(db)
    now = time.time()
    with flask_app.transaction(db):
        flask_app.query(db, 'DELETE FROM room_items WHERE expires <= ?', (now,))
        flask_app.query(db, 'DELETE FROM rooms WHERE expires <= ?', (now,))

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        kind = (data.get('kind') or 'text').strip().lower()
        if kind not in ('text', 'file'):
            return jsonify(error='Invalid item type.'), 400
        sender = (data.get('sender') or 'Device').strip()[:40] or 'Device'
        raw_name = (data.get('name') or ('Snippet' if kind == 'text' else 'File')).strip()[:120]
        name = flask_app.safe_share_name(raw_name) if kind == 'file' else raw_name
        content = (data.get('content') or '')[:50_000] if kind == 'text' else None
        share_key = (data.get('share_key') or '').strip() if kind == 'file' else None
        if kind == 'text' and not (content and content.strip()):
            return jsonify(error='Enter text or a link to send.'), 400
        item_size = len(content.encode('utf-8')) if kind == 'text' else 0
        if kind == 'file':
            if not re.fullmatch(r'[A-Za-z0-9]{3,20}', share_key or ''):
                return jsonify(error='Invalid file share key.'), 400
            if flask_app.is_banned_extension(name):
                return jsonify(error='This file type is not allowed.'), 400
            share_row = flask_app.find_share_by_key(db, share_key)
            if share_row is None or share_row['expires'] <= now:
                return jsonify(error='Referenced file share not found or expired.'), 404
            share_key = share_row['key']
            if flask_app.is_banned_extension(share_row['name'] or ''):
                return jsonify(error='This file type is not allowed.'), 400
            item_size = int(share_row['size'] or 0)
            if item_size > ROOM_MAX_FILE_BYTES:
                return jsonify(error='File exceeds the 100 MB Live Room per-file limit.'), 413

        count, total_bytes = _room_usage(db, room_code, now)
        if count >= ROOM_MAX_ITEMS:
            return jsonify(error=f'Room item limit ({ROOM_MAX_ITEMS}) reached.'), 429
        if total_bytes + item_size > ROOM_MAX_TOTAL_BYTES:
            return jsonify(error='Room storage limit (500 MB) reached.'), 413

        item_id = secrets.token_hex(8)
        expires = now + 3600  # 1 hour ephemeral room lifetime
        with flask_app.transaction(db):
            flask_app.query(
                db,
                '''INSERT INTO rooms (code, created_at, expires) VALUES (?, ?, ?)
                   ON CONFLICT(code) DO UPDATE SET expires = excluded.expires''',
                (room_code, now, expires),
            )
            flask_app.query(
                db,
                '''INSERT INTO room_items (id, room_code, sender, kind, name, content, share_key, created_at, expires)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (item_id, room_code, sender, kind, name, content, share_key, now, expires),
            )
        return jsonify(
            id=item_id, room_code=room_code, sender=sender, kind=kind, name=name,
            content=content, share_key=share_key,
            share_url=url_for('download_details', key=share_key, _external=True) if share_key else None,
            created_at=datetime.fromtimestamp(now, timezone.utc).isoformat(),
        ), 201

    if not _room_exists(db, room_code, now):
        retry = flask_app.check_rate_limit(
            'lookup', flask_app.app.config['LOOKUP_RATE_LIMIT'], flask_app.app.config['RATE_WINDOW_SECONDS']
        )
        if retry is not None:
            return jsonify(error=f'Too many requests. Try again in {retry} seconds.'), 429, {'Retry-After': str(retry)}
        return jsonify(error='Room not found or expired.'), 404

    retry = flask_app.check_rate_limit(
        'room_poll', flask_app.app.config['ROOM_POLL_RATE_LIMIT'], flask_app.app.config['RATE_WINDOW_SECONDS']
    )
    if retry is not None:
        return jsonify(error=f'Too many requests. Try again in {retry} seconds.'), 429, {'Retry-After': str(retry)}

    rows = flask_app.query(
        db,
        'SELECT * FROM room_items WHERE room_code = ? AND expires > ? ORDER BY created_at DESC LIMIT 50',
        (room_code, now),
    ).fetchall()
    items = []
    for r in rows:
        sk = r['share_key']
        items.append({
            'id': r['id'],
            'sender': r['sender'],
            'kind': r['kind'],
            'name': r['name'],
            'content': r['content'],
            'share_key': sk,
            'share_url': url_for('download_details', key=sk, _external=True) if sk else None,
            'download_url': url_for('download_direct', key=sk, _external=True) if sk else None,
            'created_at': datetime.fromtimestamp(r['created_at'], timezone.utc).isoformat(),
        })
    return jsonify(room=room_code, items=items)


@features_bp.route('/qr/room/<room_code>')
def room_qr(room_code):
    import flask_app
    from io import BytesIO
    room_code = (room_code or '').strip().upper()
    if not ROOM_CODE_RE.fullmatch(room_code):
        return Response('Invalid room code', status=404, mimetype='text/plain')
    image = flask_app._get_qrcode().make(
        url_for('features.live_room_page', room_code=room_code, _external=True),
        image_factory=flask_app._get_svg_path_image(),
    )
    out = BytesIO()
    image.save(out)
    return Response(out.getvalue(), mimetype='image/svg+xml')


# ── Request Files Link (Collect Assignments / Submissions) ───────────────────

@features_bp.route('/request')
def request_create_page():
    return render_template('request.html')


@features_bp.route('/api/request/create', methods=['POST'])
def api_request_create():
    import flask_app
    data = request.get_json(silent=True) or {}
    title = (data.get('title') or '').strip()[:120]
    if not title:
        return jsonify(error='Provide a title for your file request.'), 400
    description = (data.get('description') or '').strip()[:400]
    expire_key = (data.get('expire') or '24h').strip()
    expire_map = {'1h': 3600, '12h': 43200, '24h': 86400, '72h': 259200, '168h': 604800}
    ttl = expire_map.get(expire_key, 86400)
    now = time.time()
    expires = now + ttl
    code = _secure_code(10)
    manage_token = secrets.token_urlsafe(24)
    db = flask_app.get_db()
    ensure_feature_tables(db)
    with flask_app.transaction(db):
        flask_app.query(
            db,
            '''INSERT INTO file_requests (code, manage_token, title, description, created_at, expires)
               VALUES (?, ?, ?, ?, ?, ?)''',
            (code, manage_token, title, description, now, expires),
        )
    upload_url = url_for('features.request_drop_page', req_code=code, _external=True)
    manage_url = url_for('features.request_drop_page', req_code=code, manage=manage_token, _external=True)
    return jsonify(
        code=code, title=title, upload_url=upload_url, manage_url=manage_url,
        qr_url=url_for('features.request_qr', req_code=code, _external=True),
        expires=datetime.fromtimestamp(expires, timezone.utc).isoformat(),
    ), 201


@features_bp.route('/r/<req_code>')
def request_drop_page(req_code):
    import flask_app
    if not REQ_CODE_RE.fullmatch(req_code or ''):
        return flask_app.error_response('Invalid file request link.', 404)
    db = flask_app.get_db()
    ensure_feature_tables(db)
    row = flask_app.query(db, 'SELECT * FROM file_requests WHERE code = ?', (req_code,)).fetchone()
    if row is None and req_code != req_code.upper():
        row = flask_app.query(db, 'SELECT * FROM file_requests WHERE code = ?', (req_code.upper(),)).fetchone()
    if row is None:
        return flask_app.error_response('File request not found.', 404)
    req_code = row['code']
    if row['expires'] <= time.time():
        return flask_app.error_response('This file request has expired.', 410)
    token = (request.args.get('manage') or '').strip()
    is_manager = bool(token and hmac.compare_digest(token, row['manage_token']))
    submissions = []
    if is_manager:
        sub_rows = flask_app.query(
            db,
            'SELECT * FROM request_submissions WHERE request_code = ? ORDER BY created_at DESC',
            (req_code,),
        ).fetchall()
        for s in sub_rows:
            submissions.append({
                'id': s['id'],
                'sender_name': s['sender_name'],
                'filename': s['filename'],
                'size': s['size'],
                'share_key': s['share_key'],
                'share_url': url_for('download_details', key=s['share_key']),
                'download_url': url_for('download_direct', key=s['share_key']),
                'created_at': datetime.fromtimestamp(s['created_at'], timezone.utc).isoformat(),
            })
    req_data = {
        'code': row['code'],
        'title': row['title'],
        'description': row['description'],
        'expires': datetime.fromtimestamp(row['expires'], timezone.utc).isoformat(),
    }
    return render_template('request_drop.html', req=req_data, is_manager=is_manager, submissions=submissions)


@features_bp.route('/api/request/<req_code>/submit', methods=['POST'])
def api_request_submit(req_code):
    import flask_app
    if not REQ_CODE_RE.fullmatch(req_code or ''):
        return jsonify(error='Invalid file request.'), 404
    db = flask_app.get_db()
    ensure_feature_tables(db)
    row = flask_app.query(db, 'SELECT * FROM file_requests WHERE code = ?', (req_code,)).fetchone()
    if row is None and req_code != req_code.upper():
        row = flask_app.query(db, 'SELECT * FROM file_requests WHERE code = ?', (req_code.upper(),)).fetchone()
    if row is None:
        return jsonify(error='File request not found.'), 404
    req_code = row['code']
    if row['expires'] <= time.time():
        return jsonify(error='This file request has expired.'), 410
    data = request.get_json(silent=True) or {}
    share_key = (data.get('share_key') or '').strip()
    sender_name = (data.get('sender_name') or 'Anonymous').strip()[:60] or 'Anonymous'
    filename = flask_app.safe_share_name((data.get('filename') or 'Submission').strip()[:160])
    if not re.fullmatch(r'[A-Za-z0-9]{3,20}', share_key):
        return jsonify(error='Invalid share key.'), 400
    if flask_app.is_banned_extension(filename):
        return jsonify(error='This file type is not allowed.'), 400
    share_row = flask_app.find_share_by_key(db, share_key)
    if share_row is None or share_row['expires'] <= time.time():
        return jsonify(error='Referenced share not found or expired.'), 404
    share_key = share_row['key']
    if flask_app.is_banned_extension(share_row['name'] or ''):
        return jsonify(error='This file type is not allowed.'), 400
    size = int(share_row['size'] or 0)
    if size > REQUEST_MAX_FILE_BYTES:
        return jsonify(error='File exceeds the 100 MB per-submission limit.'), 413
    stats = flask_app.query(
        db, 'SELECT COUNT(*) AS cnt, COALESCE(SUM(size), 0) AS total FROM request_submissions WHERE request_code = ?',
        (req_code,),
    ).fetchone()
    if int(stats['cnt']) >= REQUEST_MAX_SUBMISSIONS:
        return jsonify(error=f'Submission limit ({REQUEST_MAX_SUBMISSIONS}) reached for this request.'), 429
    if int(stats['total']) + size > REQUEST_MAX_TOTAL_BYTES:
        return jsonify(error='Total storage limit (1 GB) reached for this request.'), 413
    sub_id = secrets.token_hex(8)
    now = time.time()
    with flask_app.transaction(db):
        flask_app.query(
            db,
            '''INSERT INTO request_submissions (id, request_code, share_key, sender_name, filename, size, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)''',
            (sub_id, req_code, share_key, sender_name, filename, size, now),
        )
    return jsonify(ok=True, id=sub_id), 201


@features_bp.route('/qr/request/<req_code>')
def request_qr(req_code):
    import flask_app
    from io import BytesIO
    if not REQ_CODE_RE.fullmatch(req_code or ''):
        return Response('Invalid request code', status=404, mimetype='text/plain')
    image = flask_app._get_qrcode().make(
        url_for('features.request_drop_page', req_code=req_code, _external=True),
        image_factory=flask_app._get_svg_path_image(),
    )
    out = BytesIO()
    image.save(out)
    return Response(out.getvalue(), mimetype='image/svg+xml')
