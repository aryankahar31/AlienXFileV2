"""Targeted regression tests for the 5 PR #6 bugs (written failing-first with production rate limits & Vercel blobs)."""
import io
import os
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import requests

import features
import flask_app
from flask_app import app

BLOB_TOKEN = 'vercel_blob_rw_teststore_fakecredential'
BLOB_URL = 'https://teststore.private.blob.vercel-storage.com/shares/' + 'a' * 32 + '/secret.pdf'


def _mock_blob_put_response(url=BLOB_URL):
    resp = requests.Response()
    resp.status_code = 200
    resp._content = ('{"url": "' + url + '"}').encode()
    resp._content_consumed = True
    return resp


def _mock_blob_get_response(body=b'VERCEL_SECRET_BYTES'):
    resp = MagicMock()
    resp.status_code = 200
    resp.iter_content.return_value = iter([body])
    resp.close = MagicMock()
    return resp


class SecurityBugRegressionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, 'reg.db')
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        # Production rate limits (30 uploads / 30 lookups per 10 min) + Vercel Blob configured.
        contexts.enter_context(patch.dict(
            app.config,
            TESTING=True,
            DATABASE_URL='',
            DATABASE=self.db_path,
            UPLOAD_RATE_LIMIT=30,
            LOOKUP_RATE_LIMIT=30,
            RATE_WINDOW_SECONDS=600,
            BLOB_READ_WRITE_TOKEN=BLOB_TOKEN,
            MCP_ENABLED=True,
            MCP_API_KEY='',
            # Anonymous MCP is opt-in since OAuth landed; without a credential
            # the endpoint refuses requests rather than serving them.
            MCP_ALLOW_ANONYMOUS=True, MCP_ALLOW_ANONYMOUS_WRITES=True,
            MCP_OAUTH_ENABLED=False,
        ))
        self.client = app.test_client()

    # Bug 1: Live Room polling must NOT hit 429 on request 31 for a valid room,
    # while guessed/nonexistent room codes MUST still be strictly rate-limited.
    def test_bug1_live_room_polling_survives_past_30_while_bad_room_guesses_hit_429(self):
        created = self.client.post('/api/room/create')
        self.assertEqual(created.status_code, 200)
        code = created.get_json()['code']

        # Verify room.html implements 429 backoff (before exhausting the lookup bucket below)
        html = self.client.get(f'/room/{code}').get_data(as_text=True)
        self.assertIn('r.status === 429', html)
        self.assertIn('Retry-After', html)

        # 35 polls on a valid room must all succeed (no 429 on request 31).
        for i in range(35):
            r = self.client.get(f'/api/room/{code}/items')
            self.assertEqual(r.status_code, 200, f'Valid room poll #{i + 1} returned {r.status_code}')

        # 31 guesses of nonexistent room codes must hit 429 under production LOOKUP_RATE_LIMIT=30.
        responses = [self.client.get(f'/api/room/GUESS{i:03d}/items') for i in range(32)]
        statuses = [r.status_code for r in responses]
        self.assertIn(429, statuses, 'Failed room code guesses were not rate-limited')
        rate_limited = [r for r in responses if r.status_code == 429][0]
        self.assertIn('Retry-After', rate_limited.headers)

    # Bug 2: Burn + Vercel file must stream the file BEFORE deleting the Vercel blob,
    # keep atomic single-winner claim, and handle cleanup errors safely!
    def test_bug2_burn_vercel_file_fetches_and_streams_before_deleting_blob(self):
        events = []

        def fake_put(*args, **kwargs):
            return _mock_blob_put_response(BLOB_URL)

        def fake_get(url, *args, **kwargs):
            # If blob was deleted before GET, simulate Vercel returning 404!
            if 'delete' in events:
                r = MagicMock()
                r.status_code = 404
                return r
            events.append('get')
            return _mock_blob_get_response(b'VERCEL_BURN_PAYLOAD')

        def fake_delete(urls):
            events.append('delete')

        with patch('flask_app.requests.put', side_effect=fake_put), \
             patch('flask_app.requests.get', side_effect=fake_get), \
             patch('flask_app.delete_blobs', side_effect=fake_delete):
            up = self.client.post('/upload', data={
                'mode': 'file', 'expire': '1h', 'burnAfterDownload': '1',
                'file': (io.BytesIO(b'VERCEL_BURN_PAYLOAD'), 'secret.pdf'),
            })
            self.assertEqual(up.status_code, 200)
            key = up.get_json()['uploads'][0]['key']

            dl = self.client.post(f'/download/{key}')
            self.assertEqual(dl.status_code, 200)
            body = dl.get_data()
            dl.close()
            self.assertEqual(body, b'VERCEL_BURN_PAYLOAD')
            self.assertEqual(events, ['get', 'delete'], f'Wrong order: {events}')
            # Second POST fails (already burned)
            self.assertEqual(self.client.post(f'/download/{key}').status_code, 404)

        # If blob deletion fails after streaming, the download still succeeds cleanly without crashing.
        with patch('flask_app.requests.put', side_effect=fake_put), \
             patch('flask_app.requests.get', return_value=_mock_blob_get_response(b'SAFE_CLEANUP_BYTES')), \
             patch('flask_app.delete_blobs', side_effect=RuntimeError('transient blob API error')):
            up2 = self.client.post('/upload', data={
                'mode': 'file', 'expire': '1h', 'burnAfterDownload': '1',
                'file': (io.BytesIO(b'SAFE_CLEANUP_BYTES'), 'safe.pdf'),
            })
            key2 = up2.get_json()['uploads'][0]['key']
            dl2 = self.client.post(f'/download/{key2}')
            self.assertEqual(dl2.status_code, 200)
            self.assertEqual(dl2.get_data(), b'SAFE_CLEANUP_BYTES')
            dl2.close()

    # Bug 3: MCP get_shared_content must NOT burn binary/large/folder shares,
    # and MUST successfully inline small text files and burn plain text shares.
    def test_bug3_mcp_burn_does_not_destroy_binary_file_and_inlines_small_text_file(self):
        def fake_put(*args, **kwargs):
            return _mock_blob_put_response(BLOB_URL)

        def fake_get(url, *args, **kwargs):
            return _mock_blob_get_response(b'hello inline text')

        with patch('flask_app.requests.put', side_effect=fake_put), \
             patch('flask_app.requests.get', side_effect=fake_get), \
             patch('flask_app.delete_blobs') as mock_del:
            # 3a) Binary burn file: MCP returns link, MUST NOT burn the share!
            up_bin = self.client.post('/upload', data={
                'mode': 'file', 'expire': '1h', 'burnAfterDownload': '1',
                'file': (io.BytesIO(b'\x89PNG\r\n\x1a\n'), 'pic.png'),
            })
            bin_key = up_bin.get_json()['uploads'][0]['key']
            rpc_bin = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                       'params': {'name': 'get_shared_content', 'arguments': {'code': bin_key}}}
            r_bin = self.client.post('/mcp', json=rpc_bin)
            self.assertEqual(r_bin.status_code, 200)
            self.assertFalse(r_bin.get_json()['result'].get('isError'))
            # Share MUST STILL EXIST so recipient can actually download it!
            self.assertEqual(self.client.get(f'/share/{bin_key}').status_code, 200)
            mock_del.assert_not_called()

            # 3b) Large text burn file (>100KB): MCP returns link, MUST NOT burn!
            up_big = self.client.post('/upload', data={
                'mode': 'file', 'expire': '1h', 'burnAfterDownload': '1',
                'file': (io.BytesIO(b'A' * 120_000), 'big.txt'),
            })
            big_key = up_big.get_json()['uploads'][0]['key']
            rpc_big = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                       'params': {'name': 'get_shared_content', 'arguments': {'code': big_key}}}
            r_big = self.client.post('/mcp', json=rpc_big)
            self.assertEqual(r_big.status_code, 200)
            self.assertEqual(self.client.get(f'/share/{big_key}').status_code, 200)
            mock_del.assert_not_called()

            # 3c) Small text burn file: MCP returns inline content AND burns it after reading!
            up_txt = self.client.post('/upload', data={
                'mode': 'file', 'expire': '1h', 'burnAfterDownload': '1',
                'file': (io.BytesIO(b'hello inline text'), 'notes.txt'),
            })
            txt_key = up_txt.get_json()['uploads'][0]['key']
            rpc_txt = {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                       'params': {'name': 'get_shared_content', 'arguments': {'code': txt_key}}}
            r_txt = self.client.post('/mcp', json=rpc_txt)
            self.assertEqual(r_txt.status_code, 200)
            self.assertIn(b'hello inline text', r_txt.data)
            # Now it SHOULD be burned!
            self.assertEqual(self.client.get(f'/share/{txt_key}').status_code, 404)

    # Bug 4: Lowercase input of uppercase 8-char codes works on web, download, burn, QR, MCP, and room,
    # without breaking legacy 5-digit codes or mixed-case custom codes.
    def test_bug4_lowercase_code_lookup_works_everywhere_without_breaking_custom_codes(self):
        up = self.client.post('/upload', data={'mode': 'text', 'text': 'case test', 'expire': '1h'})
        code = up.get_json()['uploads'][0]['key']
        lower = code.lower()
        self.assertNotEqual(code, lower)

        self.assertEqual(self.client.get(f'/share/{lower}').status_code, 200)
        self.assertIn(b'case test', self.client.get(f'/share/{lower}').data)
        self.assertEqual(self.client.get(f'/download/{lower}').status_code, 200)
        self.assertEqual(self.client.get(f'/qr/{lower}').status_code, 200)
        rpc = {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
               'params': {'name': 'get_shared_content', 'arguments': {'code': lower}}}
        r_mcp = self.client.post('/mcp', json=rpc)
        self.assertIn(b'case test', r_mcp.data)

        # Lowercase burn share also works end-to-end
        up_burn = self.client.post('/upload', data={
            'mode': 'text', 'text': 'lower burn', 'expire': '1h', 'burnAfterDownload': '1',
        })
        bcode = up_burn.get_json()['uploads'][0]['key']
        self.assertEqual(self.client.get(f'/share/{bcode.lower()}').status_code, 200)
        self.assertEqual(self.client.post(f'/burn/{bcode.lower()}').status_code, 200)
        self.assertEqual(self.client.get(f'/share/{bcode}').status_code, 404)

        # Lowercase room code works
        rc = self.client.post('/api/room/create').get_json()['code']
        self.assertEqual(self.client.get(f'/api/room/{rc.lower()}/items').status_code, 200)

        # Custom mixed-case code and legacy 5-digit numeric code still work
        up_custom = self.client.post('/upload', data={
            'mode': 'text', 'text': 'custom mixed', 'expire': '1h', 'customKey': 'MyDrop99',
        })
        self.assertEqual(up_custom.status_code, 200)
        self.assertEqual(self.client.get('/share/MyDrop99').status_code, 200)

        up_legacy = self.client.post('/upload', data={
            'mode': 'text', 'text': 'legacy five', 'expire': '1h', 'customKey': '00007',
        })
        self.assertEqual(up_legacy.status_code, 200)
        self.assertEqual(self.client.get('/share/00007').status_code, 200)

    # Bug 5: Live Room direct upload endpoint enforces 100 MB per-file and 500 MB total caps
    # BEFORE uploading to Vercel Blob, and allows valid files cleanly!
    def test_bug5_live_room_upload_rejects_oversize_before_storage_upload(self):
        created = self.client.post('/api/room/create')
        code = created.get_json()['code']

        # Per-file cap blocks BEFORE storage upload
        with patch.object(features, 'ROOM_MAX_FILE_BYTES', 10), \
             patch('flask_app.requests.put', side_effect=AssertionError('Must not upload oversize room file to Blob')):
            r = self.client.post(f'/api/room/{code}/upload', data={
                'sender': 'MacBook',
                'file': (io.BytesIO(b'0123456789ABCDEF'), 'too_big.txt'),
            })
            self.assertEqual(r.status_code, 413)

        # Total room cap blocks BEFORE storage upload
        with patch.object(features, 'ROOM_MAX_TOTAL_BYTES', 12), \
             patch('flask_app.requests.put', return_value=_mock_blob_put_response(BLOB_URL)):
            r1 = self.client.post(f'/api/room/{code}/upload', data={
                'sender': 'MacBook',
                'file': (io.BytesIO(b'12345678'), 'ok.txt'),
            })
            self.assertEqual(r1.status_code, 201)
        with patch.object(features, 'ROOM_MAX_TOTAL_BYTES', 12), \
             patch('flask_app.requests.put', side_effect=AssertionError('Must not upload when total cap exceeded')):
            r2 = self.client.post(f'/api/room/{code}/upload', data={
                'sender': 'MacBook',
                'file': (io.BytesIO(b'12345678'), 'over_total.txt'),
            })
            self.assertEqual(r2.status_code, 413)

    # Exhaustive burn-after-download audit: loops over EVERY Flask route taking a share <key>
    # (plus /bulk-download) for text, file, and folder burn shares, failing if content can be
    # obtained via GET or obtained twice.
    def test_all_share_key_routes_enforce_burn_for_text_file_and_folder(self):
        # Raise rate limits only for this exhaustive multi-route sweep so every route is exercised.
        with patch.dict(app.config, UPLOAD_RATE_LIMIT=500, LOOKUP_RATE_LIMIT=500, PREVIEW_RATE_LIMIT=500):
            secret_text = b'BURN_TEXT_CANARY_987654'
            secret_file = b'BURN_FILE_CANARY_123456'
            secret_folder_file = b'BURN_FOLDER_CANARY_555555'

            def make_burn_share(kind):
                if kind == 'text':
                    r = self.client.post('/upload', data={
                        'mode': 'text', 'expire': '1h', 'burnAfterDownload': '1',
                        'text': secret_text.decode(),
                    })
                    self.assertEqual(r.status_code, 200)
                    return r.get_json()['uploads'][0]['key'], secret_text
                if kind == 'file':
                    r = self.client.post('/upload', data={
                        'mode': 'file', 'expire': '1h', 'burnAfterDownload': '1',
                        'file': (io.BytesIO(secret_file), 'secret.txt'),
                    })
                    self.assertEqual(r.status_code, 200)
                    return r.get_json()['uploads'][0]['key'], secret_file
                if kind == 'folder':
                    r = self.client.post('/upload-folder', data={
                        'expire': '1h', 'burnAfterDownload': '1',
                        'file': [(io.BytesIO(secret_folder_file), 'inside.txt')],
                    })
                    self.assertEqual(r.status_code, 200)
                    return r.get_json()['uploads'][0]['key'], secret_folder_file
                raise ValueError(kind)

            def fake_blob_get(url, *args, **kwargs):
                body = secret_folder_file if 'inside.txt' in url else secret_file
                resp = MagicMock()
                resp.status_code = 200
                resp.headers = {'Content-Type': 'text/plain'}
                resp.content = body
                resp.iter_content.return_value = iter([body])
                resp.close = MagicMock()
                return resp

            # Discover every Flask route taking <key> plus /bulk-download.
            key_routes = []
            for rule in app.url_map.iter_rules():
                if 'key' in rule.arguments or rule.rule == '/bulk-download':
                    methods = sorted(rule.methods - {'HEAD', 'OPTIONS'})
                    key_routes.append((rule.rule, methods, rule.endpoint))
            self.assertGreaterEqual(len(key_routes), 8)

            def _contains_secret(resp, canary):
                data = resp.get_data()
                if canary in data:
                    return True
                # Also inspect ZIP payloads returned by /bulk-download or /download-folder-zip
                if resp.mimetype == 'application/zip' or data.startswith(b'PK\x03\x04'):
                    import zipfile
                    with zipfile.ZipFile(io.BytesIO(data)) as zf:
                        for name in zf.namelist():
                            if canary in zf.read(name):
                                return True
                return False

            with patch('flask_app.requests.put', side_effect=lambda *a, **kw: _mock_blob_put_response(
                'https://teststore.private.blob.vercel-storage.com/shares/' + 'b' * 32 + '/' + (kw.get('params', {}).get('pathname', 'f.txt').split('/')[-1])
            )), patch('flask_app.requests.get', side_effect=fake_blob_get), \
                 patch('flask_app.delete_blobs'):
                for kind in ('text', 'file', 'folder'):
                    for rule_str, methods, endpoint in key_routes:
                        for method in methods:
                            with self.subTest(kind=kind, method=method, rule=rule_str, endpoint=endpoint):
                                key, canary = make_burn_share(kind)
                                path = rule_str.replace('<key>', key).replace('<int:index>', '0')

                                if method == 'GET':
                                    r1 = self.client.get(path)
                                    self.assertFalse(
                                        _contains_secret(r1, canary),
                                        f'GET {rule_str} ({endpoint}) leaked {kind} burn share content!',
                                    )
                                    r1.close()
                                    # GET must also never consume the burn share
                                    self.assertEqual(
                                        self.client.get(f'/share/{key}').status_code, 200,
                                        f'GET {rule_str} ({endpoint}) consumed {kind} burn share!',
                                    )
                                elif method == 'POST':
                                    if rule_str == '/bulk-download':
                                        r1 = self.client.post(path, json={'keys': [key]})
                                        r2 = self.client.post(path, json={'keys': [key]})
                                    else:
                                        r1 = self.client.post(path)
                                        r2 = self.client.post(path)
                                    got1 = _contains_secret(r1, canary)
                                    got2 = _contains_secret(r2, canary)
                                    r1.close()
                                    r2.close()
                                    self.assertFalse(
                                        got1 and got2,
                                        f'POST {rule_str} ({endpoint}) served {kind} burn share content TWICE!',
                                    )
                                    if got1:
                                        # If first POST served content, share must now be gone
                                        self.assertEqual(
                                            self.client.get(f'/share/{key}').status_code, 404,
                                            f'POST {rule_str} ({endpoint}) served {kind} burn content without burning!',
                                        )

                # Explicit check: encrypted folder burn share is refused by /download-folder-cipher/<key>
                # (simulated via direct DB insert since upload paths now reject encrypted folder + burn).
                import base64, json, time
                enc_manifest = base64.b64encode(b'X' * 48).decode()
                enc_salt = base64.b64encode(b'S' * 16).decode()
                enc_iv = base64.b64encode(b'I' * 12).decode()
                with app.test_request_context():
                    db = flask_app.get_db()
                    content_json = json.dumps({
                        'enc': 1, 'v': 1,
                        'manifest': {'iv': enc_iv, 'data': enc_manifest},
                        'files': [{'name': 'enc.bin', 'url': BLOB_URL, 'size': 17, 'provider': 'vercel'}],
                    })
                    flask_app.save_share(
                        'folder', '1 file', 17, time.time() + 3600,
                        content=content_json, provider='vercel', custom_key='ENCBURN1',
                        salt=enc_salt, iv=enc_iv, is_encrypted=True, burn_after_download=True,
                    )
                r_cipher = self.client.get('/download-folder-cipher/ENCBURN1')
                self.assertEqual(r_cipher.status_code, 409)
                self.assertIn('X-Burn-Confirm', r_cipher.headers)
                self.assertNotIn(b'CIPHER_CANARY_999', r_cipher.get_data())
                self.assertEqual(self.client.get('/share/ENCBURN1').status_code, 200)

    def test_burn_plus_password_rejected_for_files_and_folders_before_storage_but_allowed_for_text(self):
        import base64
        salt = base64.b64encode(b'S' * 16).decode()
        iv = base64.b64encode(b'I' * 12).decode()
        manifest = base64.b64encode(b'M' * 48).decode()

        # 1) /upload file + encrypted + burn -> rejected 400 BEFORE any blob upload
        with patch('flask_app.requests.put', side_effect=AssertionError('Must not store encrypted burn file')):
            r_file = self.client.post('/upload', data={
                'mode': 'file', 'expire': '1h', 'burnAfterDownload': '1',
                'isEncrypted': '1', 'salt': salt, 'iv': iv,
                'file': (io.BytesIO(b'CIPHERTEXT'), 'secret.pdf'),
            })
            self.assertEqual(r_file.status_code, 400)
            self.assertIn('Burn after download cannot be combined', r_file.get_json()['error'])

        # 2) /upload-folder + encrypted + burn -> rejected 400 BEFORE any blob upload
        with patch('flask_app.requests.put', side_effect=AssertionError('Must not store encrypted burn folder')):
            r_folder = self.client.post('/upload-folder', data={
                'expire': '1h', 'burnAfterDownload': '1',
                'isEncrypted': '1', 'salt': salt, 'iv': iv, 'manifest': manifest,
                'file': [(io.BytesIO(b'CIPHERTEXT'), 'secret.pdf')],
            })
            self.assertEqual(r_folder.status_code, 400)
            self.assertIn('Burn after download cannot be combined', r_folder.get_json()['error'])

        # 3) /upload-litterbox + encrypted + burn -> rejected 400 BEFORE saving share
        r_lb = self.client.post('/upload-litterbox', json={
            'url': 'https://litter.catbox.moe/abc123.bin',
            'name': 'secret.pdf', 'size': 123, 'expire': '1h',
            'isEncrypted': True, 'salt': salt, 'iv': iv, 'burnAfterDownload': True,
        })
        self.assertEqual(r_lb.status_code, 400)
        self.assertIn('Burn after download cannot be combined', r_lb.get_json()['error'])

        # 4) Unencrypted file + burn still works
        with patch('flask_app.requests.put', return_value=_mock_blob_put_response(BLOB_URL)):
            r_plain_file = self.client.post('/upload', data={
                'mode': 'file', 'expire': '1h', 'burnAfterDownload': '1',
                'file': (io.BytesIO(b'PLAIN_FILE'), 'plain.txt'),
            })
            self.assertEqual(r_plain_file.status_code, 200)

        # 5) Encrypted text + burn still works and delivers password prompt + ciphertext on POST /burn
        r_enc_text = self.client.post('/upload', data={
            'mode': 'text', 'expire': '1h', 'burnAfterDownload': '1',
            'isEncrypted': '1', 'salt': salt, 'iv': iv, 'text': 'Q0lQSEVSVEVYVA==',
        })
        self.assertEqual(r_enc_text.status_code, 200)
        tkey = r_enc_text.get_json()['uploads'][0]['key']
        # GET /share/<key> shows burn_pending without leaking ciphertext
        get_share = self.client.get(f'/share/{tkey}')
        self.assertEqual(get_share.status_code, 200)
        self.assertNotIn(b'Q0lQSEVSVEVYVA==', get_share.data)
        # POST /burn/<key> consumes once and renders password prompt + encrypted payload for client decryption
        burned = self.client.post(f'/burn/{tkey}')
        self.assertEqual(burned.status_code, 200)
        html = burned.get_data(as_text=True)
        self.assertIn('id="passwordPrompt"', html)
        self.assertIn(f'data-salt="{salt}"', html)
        self.assertIn(f'data-iv="{iv}"', html)
        self.assertIn('data-encrypted="Q0lQSEVSVEVYVA=="', html)
        # Subsequent access is gone
        self.assertEqual(self.client.get(f'/share/{tkey}').status_code, 404)

        # 6) UI disables burn checkbox when password is set in file/folder mode
        js = self.client.get('/static/upload.js').get_data(as_text=True)
        self.assertIn('burnInput.disabled = blockBurn', js)
        self.assertIn('Burn after download is unavailable for password-protected files and folders.', js)

    def test_spaced_and_lowercase_share_code_receiving_and_success_card_markup(self):
        up = self.client.post('/upload', data={'mode': 'text', 'text': 'SPACED_CODE_OK', 'expire': '1h'})
        self.assertEqual(up.status_code, 200)
        code = up.get_json()['uploads'][0]['key']
        spaced_lower = f' {code[:4].lower()} {code[4:].lower()} '

        # POST /download strips spaces and redirects to /share/<stripped>
        r_post = self.client.post('/download', data={'key': spaced_lower})
        self.assertEqual(r_post.status_code, 303)
        r_follow = self.client.get(r_post.headers['Location'])
        self.assertEqual(r_follow.status_code, 200)
        self.assertIn(b'SPACED_CODE_OK', r_follow.data)

        # Direct GET /share/<spaced lower> also resolves cleanly
        r_direct = self.client.get(f'/share/{code[:4].lower()}%20{code[4:].lower()}')
        self.assertEqual(r_direct.status_code, 200)
        self.assertIn(b'SPACED_CODE_OK', r_direct.data)

        # Home page places #result before #uploadForm and allows spaces in code input
        home_html = self.client.get('/').get_data(as_text=True)
        self.assertLess(home_html.index('id="result"'), home_html.index('id="uploadForm"'))
        self.assertIn('pattern="[A-Za-z0-9\\s]{3,26}"', home_html)

        # upload.js renders grouped code, Copy Code, Copy Link, Share on WhatsApp, open QR, and Send another
        js = self.client.get('/static/upload.js').get_data(as_text=True)
        for token in ('formatDisplayCode', 'share-code-box', 'Copy Code', 'Copy Link', 'Share on WhatsApp', 'sendAnotherBtn'):
            self.assertIn(token, js)


if __name__ == '__main__':
    unittest.main()
