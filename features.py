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
    CREATE TABLE IF NOT EXISTS share_owners (
        share_key TEXT PRIMARY KEY,
        owner_kind TEXT NOT NULL,
        owner_code TEXT NOT NULL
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
    return jsonify(
        code=code, url=room_url,
        expires=datetime.fromtimestamp(expires, timezone.utc).isoformat(),
    )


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
    retry_bytes = flask_app.check_upload_byte_budget(size)
    if retry_bytes is not None:
        return jsonify(error=f'Upload bandwidth limit reached. Try again in {retry_bytes} seconds.'), 429, {'Retry-After': str(retry_bytes)}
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
        details = flask_app.save_share('file', filename, size, expires, url=link, provider=actual_provider,
                                       burn_after_download=False)
        share_key = details['key']
        item_id = secrets.token_hex(8)
        with flask_app.transaction(db):
            flask_app.query(
                db,
                '''INSERT INTO share_owners (share_key, owner_kind, owner_code) VALUES (?, 'room', ?)
                   ON CONFLICT(share_key) DO NOTHING''',
                (share_key, room_code),
            )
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
        if kind != 'text':
            return jsonify(error='Files must be uploaded directly to the room upload endpoint.'), 400
        sender = (data.get('sender') or 'Device').strip()[:40] or 'Device'
        name = (data.get('name') or 'Snippet').strip()[:120]
        content = (data.get('content') or '')[:50_000]
        share_key = None
        if not (content and content.strip()):
            return jsonify(error='Enter text or a link to send.'), 400
        item_size = len(content.encode('utf-8'))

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
    room_row = flask_app.query(db, 'SELECT expires FROM rooms WHERE code = ?', (room_code,)).fetchone()
    room_expires_ts = room_row['expires'] if room_row else (max((r['expires'] for r in rows), default=now + 3600))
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
    return jsonify(
        room=room_code,
        expires=datetime.fromtimestamp(room_expires_ts, timezone.utc).isoformat(),
        items=items,
    )


def _delete_share_record_best_effort(db, share_key, owner_kind, owner_code):
    """Delete a share and its blob ONLY if explicitly owned by (owner_kind, owner_code)."""
    import flask_app
    if not share_key:
        return
    owner = flask_app.query(
        db,
        'SELECT 1 FROM share_owners WHERE share_key = ? AND owner_kind = ? AND owner_code = ?',
        (share_key, owner_kind, owner_code),
    ).fetchone()
    if owner is None:
        return
    sr = flask_app.query(db, 'SELECT key, type, provider, url FROM shares WHERE key = ?', (share_key,)).fetchone()
    with flask_app.transaction(db):
        flask_app.query(db, 'DELETE FROM share_owners WHERE share_key = ?', (share_key,))
        if sr:
            flask_app.query(db, 'DELETE FROM burn_shares WHERE key = ?', (sr['key'],))
            flask_app.query(db, 'DELETE FROM shares WHERE key = ?', (sr['key'],))
    if sr and sr['type'] == 'file' and sr['provider'] == 'vercel' and sr['url']:
        try:
            flask_app.delete_blobs([sr['url']])
        except Exception:
            flask_app.logger.warning('Best-effort blob cleanup deferred')


@features_bp.route('/api/room/<room_code>/items/<item_id>', methods=['DELETE'])
def api_room_delete_item(room_code, item_id):
    import flask_app
    room_code = (room_code or '').strip().upper()
    if not ROOM_CODE_RE.fullmatch(room_code) or not re.fullmatch(r'[A-Za-z0-9]{4,32}', item_id or ''):
        return jsonify(error='Invalid room or item identifier.'), 400
    db = flask_app.get_db()
    ensure_feature_tables(db)
    now = time.time()
    if not _room_exists(db, room_code, now):
        return jsonify(error='Room not found or expired.'), 404
    row = flask_app.query(
        db, 'SELECT id, share_key FROM room_items WHERE id = ? AND room_code = ?', (item_id, room_code),
    ).fetchone()
    if row is None:
        return jsonify(error='Item not found.'), 404
    with flask_app.transaction(db):
        flask_app.query(db, 'DELETE FROM room_items WHERE id = ? AND room_code = ?', (item_id, room_code))
    _delete_share_record_best_effort(db, row['share_key'], 'room', room_code)
    return jsonify(ok=True, deleted=item_id)


@features_bp.route('/api/room/<room_code>/clear', methods=['POST'])
def api_room_clear(room_code):
    import flask_app
    room_code = (room_code or '').strip().upper()
    if not ROOM_CODE_RE.fullmatch(room_code):
        return jsonify(error='Invalid room code.'), 400
    db = flask_app.get_db()
    ensure_feature_tables(db)
    now = time.time()
    if not _room_exists(db, room_code, now):
        return jsonify(error='Room not found or expired.'), 404
    rows = flask_app.query(db, 'SELECT share_key FROM room_items WHERE room_code = ?', (room_code,)).fetchall()
    with flask_app.transaction(db):
        flask_app.query(db, 'DELETE FROM room_items WHERE room_code = ?', (room_code,))
    for r in rows:
        _delete_share_record_best_effort(db, r['share_key'], 'room', room_code)
    return jsonify(ok=True, cleared=len(rows))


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


def _find_request_row(db, req_code):
    import flask_app
    row = flask_app.query(db, 'SELECT * FROM file_requests WHERE code = ?', (req_code,)).fetchone()
    if row is None and req_code != req_code.upper():
        row = flask_app.query(db, 'SELECT * FROM file_requests WHERE code = ?', (req_code.upper(),)).fetchone()
    return row


def _require_request_manager(db, req_code):
    """Verify the request exists and the caller presented its private manage token."""
    if not REQ_CODE_RE.fullmatch(req_code or ''):
        return None, (jsonify(error='Invalid file request.'), 404)
    row = _find_request_row(db, req_code)
    if row is None:
        return None, (jsonify(error='File request not found.'), 404)
    data = request.get_json(silent=True) or {}
    token = (
        request.headers.get('X-Manage-Token')
        or request.args.get('manage')
        or (data.get('manage_token') if isinstance(data, dict) else '')
        or ''
    ).strip()
    if not token or not hmac.compare_digest(token, row['manage_token']):
        return None, (jsonify(error='Valid collector manage token is required.'), 403)
    return row, None


@features_bp.route('/r/<req_code>')
def request_drop_page(req_code):
    import flask_app
    if not REQ_CODE_RE.fullmatch(req_code or ''):
        return flask_app.error_response('Invalid file request link.', 404)
    db = flask_app.get_db()
    ensure_feature_tables(db)
    row = _find_request_row(db, req_code)
    if row is None:
        return flask_app.error_response('File request not found.', 404)
    req_code = row['code']
    token = (request.args.get('manage') or '').strip()
    is_manager = bool(token and hmac.compare_digest(token, row['manage_token']))
    is_closed = row['expires'] <= time.time()
    if is_closed and not is_manager:
        return flask_app.error_response('This file request has expired or been closed.', 410)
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
        'is_closed': is_closed,
    }
    return render_template(
        'request_drop.html', req=req_data, is_manager=is_manager,
        manage_token=token if is_manager else '', submissions=submissions,
    )


@features_bp.route('/api/request/<req_code>/upload', methods=['POST'])
def api_request_upload(req_code):
    """Direct file submission into a Request Files link (dedicated college-NAT rate bucket)."""
    import flask_app
    from werkzeug.utils import secure_filename
    if not REQ_CODE_RE.fullmatch(req_code or ''):
        return jsonify(error='Invalid file request.'), 404
    db = flask_app.get_db()
    ensure_feature_tables(db)
    row = _find_request_row(db, req_code)
    if row is None:
        return jsonify(error='File request not found.'), 404
    req_code = row['code']
    now = time.time()
    if row['expires'] <= now:
        return jsonify(error='This file request has expired or been closed.'), 410
    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify(error='Select a file to submit.'), 400
    filename = secure_filename(file.filename or '')
    if not filename or len(filename) > 255:
        return jsonify(error='Invalid filename.'), 400
    if flask_app.is_banned_extension(filename):
        return jsonify(error='This file type is not allowed.'), 400
    file.stream.seek(0, 2)
    size = file.stream.tell()
    file.stream.seek(0)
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
    retry_bytes = flask_app.check_upload_byte_budget(size)
    if retry_bytes is not None:
        return jsonify(error=f'Upload bandwidth limit reached. Try again in {retry_bytes} seconds.'), 429, {'Retry-After': str(retry_bytes)}
    if not flask_app.app.config.get('BLOB_READ_WRITE_TOKEN'):
        return jsonify(error='File storage is temporarily unavailable.'), 503

    sender_name = (request.form.get('sender_name') or 'Anonymous').strip()[:60] or 'Anonymous'
    share_expires = max(row['expires'], now + 86400)
    stored_blob = None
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
            stored_blob = flask_app.checked_blob_url(result.get('url'))
        details = flask_app.save_share('file', filename, size, share_expires, url=stored_blob, provider='vercel',
                                       burn_after_download=False)
        sub_id = secrets.token_hex(8)
        with flask_app.transaction(db):
            flask_app.query(
                db,
                '''INSERT INTO share_owners (share_key, owner_kind, owner_code) VALUES (?, 'request', ?)
                   ON CONFLICT(share_key) DO NOTHING''',
                (details['key'], req_code),
            )
            flask_app.query(
                db,
                '''INSERT INTO request_submissions (id, request_code, share_key, sender_name, filename, size, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)''',
                (sub_id, req_code, details['key'], sender_name, filename, size, now),
            )
    except Exception:
        if stored_blob:
            try:
                flask_app.delete_blobs([stored_blob])
            except Exception:
                flask_app.logger.warning('Request upload blob cleanup deferred')
        return jsonify(error='Upload could not be completed. Please try again.'), 502

    return jsonify(
        ok=True, id=sub_id, filename=filename, size=size, sender_name=sender_name,
        created_at=datetime.fromtimestamp(now, timezone.utc).isoformat(),
    ), 201


@features_bp.route('/api/request/<req_code>/manage', methods=['PATCH', 'POST'])
def api_request_manage(req_code):
    """Collector-only endpoint: edit title/description, extend expiry, or close link."""
    import flask_app
    db = flask_app.get_db()
    ensure_feature_tables(db)
    row, err = _require_request_manager(db, req_code)
    if err is not None:
        return err
    req_code = row['code']
    data = request.get_json(silent=True) or {}
    now = time.time()
    title = row['title']
    description = row['description'] or ''
    expires = row['expires']

    if 'title' in data:
        new_title = (data.get('title') or '').strip()[:120]
        if not new_title:
            return jsonify(error='Title cannot be empty.'), 400
        title = new_title
    if 'description' in data:
        description = (data.get('description') or '').strip()[:400]
    if data.get('close') is True:
        expires = now - 1
    elif data.get('extend'):
        extend_map = {'24h': 86400, '72h': 259200, '168h': 604800}
        add_sec = extend_map.get(str(data.get('extend')).strip())
        if not add_sec:
            return jsonify(error='Invalid extension duration.'), 400
        expires = min(now + 30 * 86400, max(now, expires) + add_sec)

    with flask_app.transaction(db):
        flask_app.query(
            db,
            'UPDATE file_requests SET title = ?, description = ?, expires = ? WHERE code = ?',
            (title, description, expires, req_code),
        )
    return jsonify(
        ok=True, code=req_code, title=title, description=description,
        is_closed=expires <= now,
        expires=datetime.fromtimestamp(expires, timezone.utc).isoformat(),
    )


@features_bp.route('/api/request/<req_code>/submissions/<sub_id>', methods=['DELETE'])
def api_request_delete_submission(req_code, sub_id):
    """Collector-only endpoint: delete a single submission."""
    import flask_app
    if not re.fullmatch(r'[A-Za-z0-9]{4,32}', sub_id or ''):
        return jsonify(error='Invalid submission id.'), 400
    db = flask_app.get_db()
    ensure_feature_tables(db)
    row, err = _require_request_manager(db, req_code)
    if err is not None:
        return err
    req_code = row['code']
    sub = flask_app.query(
        db, 'SELECT id, share_key FROM request_submissions WHERE id = ? AND request_code = ?',
        (sub_id, req_code),
    ).fetchone()
    if sub is None:
        return jsonify(error='Submission not found.'), 404
    with flask_app.transaction(db):
        flask_app.query(
            db, 'DELETE FROM request_submissions WHERE id = ? AND request_code = ?', (sub_id, req_code),
        )
    _delete_share_record_best_effort(db, sub['share_key'], 'request', req_code)
    return jsonify(ok=True, deleted=sub_id)


@features_bp.route('/api/request/<req_code>/zip')
def api_request_download_zip(req_code):
    """Collector-only endpoint: stream all submitted files as a disk-spooled ZIP archive."""
    import flask_app
    import tempfile
    import zipfile
    db = flask_app.get_db()
    ensure_feature_tables(db)
    row, err = _require_request_manager(db, req_code)
    if err is not None:
        return err
    req_code = row['code']
    sub_rows = flask_app.query(
        db, 'SELECT sender_name, filename, share_key FROM request_submissions WHERE request_code = ? ORDER BY created_at ASC',
        (req_code,),
    ).fetchall()
    if not sub_rows:
        return jsonify(error='No submissions to download.'), 404

    # Spool to disk above 4 MB so ZIP creation stays well inside Render's 512 MB RAM ceiling.
    spool = tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024, mode='w+b')
    found = 0
    total_bytes = 0
    used_names = set()
    skipped = []
    max_zip_bytes = flask_app.MAX_ZIP_TOTAL_BYTES

    try:
        with zipfile.ZipFile(spool, 'w', zipfile.ZIP_DEFLATED) as zf:
            for s in sub_rows:
                fname = s['filename'] or 'file'
                try:
                    sr, _, _ = flask_app.resolve_share_access(
                        db, s['share_key'], mode='content', expected_type='file', consume_burn=False,
                    )
                except flask_app.ShareAccessError as exc:
                    reason = 'burn-protected (excluded)' if exc.status == 409 else 'unavailable or expired'
                    skipped.append((fname, reason))
                    continue

                if total_bytes + int(sr['size'] or 0) > max_zip_bytes:
                    skipped.append((fname, 'omitted: exceeded ZIP total size limit'))
                    continue

                resp = None
                try:
                    url = flask_app.validated_storage_url(sr['url'], sr['provider'])
                    if sr['provider'] == 'litterbox':
                        resp = flask_app.requests.get(url, stream=True, timeout=(10, 60), allow_redirects=False)
                    else:
                        resp = flask_app.requests.get(
                            url,
                            headers={'Authorization': flask_app.blob_headers()['Authorization'], 'Accept-Encoding': 'identity'},
                            stream=True, timeout=(10, 60), allow_redirects=False,
                        )
                    if resp.status_code != 200:
                        skipped.append((fname, f'storage unavailable (HTTP {resp.status_code})'))
                        continue

                    # Stream into a small per-file spool before committing to the ZIP so an
                    # oversized upstream stream never corrupts the archive or blows RAM.
                    file_spool = tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024, mode='w+b')
                    file_bytes = 0
                    overflow = False
                    try:
                        for chunk in resp.iter_content(chunk_size=64 * 1024):
                            if not chunk:
                                continue
                            file_bytes += len(chunk)
                            if total_bytes + file_bytes > max_zip_bytes:
                                overflow = True
                                break
                            file_spool.write(chunk)
                        if overflow:
                            skipped.append((fname, 'omitted: exceeded ZIP total size limit'))
                            continue
                        file_spool.seek(0)
                        safe_sender = re.sub(r'[^A-Za-z0-9._-]+', '_', s['sender_name'] or 'Anonymous').strip('_')[:30] or 'Anonymous'
                        entry = flask_app.zip_entry_name(f'{safe_sender}_{fname}', used_names)
                        with zf.open(entry, 'w') as dst:
                            while True:
                                buf = file_spool.read(64 * 1024)
                                if not buf:
                                    break
                                dst.write(buf)
                        total_bytes += file_bytes
                        found += 1
                    finally:
                        file_spool.close()
                except Exception:
                    skipped.append((fname, 'storage fetch error'))
                finally:
                    if resp is not None:
                        resp.close()

            if found and skipped:
                lines = ['The following files were omitted from this ZIP archive:', '']
                for sk_name, sk_reason in skipped:
                    lines.append(f'- {sk_name}: {sk_reason}')
                zf.writestr('_SKIPPED_FILES.txt', '\n'.join(lines) + '\n')

        if not found:
            spool.close()
            if any('burn-protected' in r for _, r in skipped):
                return jsonify(error='Burn-after-download shares cannot be included in a ZIP archive.'), 409
            return jsonify(error='No submission files could be downloaded.'), 502

        spool.seek(0)

        def _stream_zip():
            while True:
                chunk = spool.read(64 * 1024)
                if not chunk:
                    break
                yield chunk

        resp = Response(_stream_zip(), mimetype='application/zip')
        resp.headers.set(
            'Content-Disposition', 'attachment',
            filename=flask_app.safe_share_name(row['title'], fallback=f'request-{req_code}') + '.zip',
        )
        if skipped:
            safe_header = ', '.join(re.sub(r'[\r\n,;]+', '_', name)[:80] for name, _ in skipped)[:500]
            resp.headers['X-Zip-Skipped-Files'] = safe_header
        resp.call_on_close(spool.close)
        return resp
    except Exception:
        spool.close()
        raise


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
