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


if __name__ == '__main__':
    unittest.main()
