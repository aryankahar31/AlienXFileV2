"""Security & feature tests for Share Codes, Burn After Download, Live Room, Request Files, and PWA."""
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from unittest.mock import patch

import features
import flask_app
from flask_app import app


class FeaturesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, 'features.db')
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(patch.dict(
            app.config, TESTING=True, DATABASE_URL='', DATABASE=self.db_path,
            UPLOAD_RATE_LIMIT=100, LOOKUP_RATE_LIMIT=100, MCP_ENABLED=True, MCP_API_KEY='',
            MCP_ALLOW_ANONYMOUS=True, MCP_ALLOW_ANONYMOUS_WRITES=True, MCP_OAUTH_ENABLED=False,
        ))
        self.client = app.test_client()

    # ── Item 1: Cryptographically strong share codes & lookup rate limiting ──

    def test_new_share_codes_are_8_char_strong_and_legacy_5_digit_codes_still_work(self):
        up = self.client.post('/upload', data={'mode': 'text', 'text': 'strong code test', 'expire': '1h'})
        self.assertEqual(up.status_code, 200)
        key = up.get_json()['uploads'][0]['key']
        self.assertEqual(len(key), flask_app.SHARE_CODE_LENGTH)
        self.assertTrue(all(ch in flask_app.SHARE_CODE_ALPHABET for ch in key))

        # Legacy 5-digit share codes remain fully accessible.
        with app.app_context():
            db = flask_app.get_db()
            flask_app.query(
                db,
                '''INSERT INTO shares (key, type, name, content, url, size, expires, provider, salt, iv, is_encrypted)
                   VALUES ('00007', 'text', 'Legacy', 'old 5-digit share', NULL, 17, ?, NULL, NULL, NULL, 0)''',
                (9_999_999_999.0,),
            )
            db.commit()
        legacy = self.client.get('/share/00007')
        self.assertEqual(legacy.status_code, 200)
        self.assertIn(b'old 5-digit share', legacy.data)

    def test_failed_lookups_are_rate_limited_across_share_room_request_and_qr_routes(self):
        with patch.dict(app.config, LOOKUP_RATE_LIMIT=2):
            for path in ('/share/NOPE1234', '/api/room/NOPE1234/items'):
                self.client.get(path)
            # 3rd lookup hits 429 across web, API, QR, room, and request routes
            for path in ('/share/NOPE9999', '/qr/NOPE9999', '/api/room/NOPE9999/items',
                         '/qr/room/NOPE9999', '/r/NOPE9999', '/qr/request/NOPE9999'):
                with self.subTest(path=path):
                    resp = self.client.get(path)
                    self.assertEqual(resp.status_code, 429)

    # ── Item 2: Burn After Download — GET safety, explicit POST, atomic race ──

    def test_burn_after_download_get_never_consumes_and_post_burns_once(self):
        up = self.client.post('/upload', data={
            'mode': 'text', 'text': 'top secret one-time note', 'expire': '1h',
            'burnAfterDownload': '1',
        })
        self.assertEqual(up.status_code, 200)
        share = up.get_json()['uploads'][0]
        self.assertTrue(share.get('burn_after_download'))
        key = share['key']

        # Repeated GETs (link previewers, bots, QR fetches) MUST NOT burn or leak text.
        for _ in range(3):
            g1 = self.client.get(f'/share/{key}')
            self.assertEqual(g1.status_code, 200)
            self.assertNotIn(b'top secret one-time note', g1.data)
            self.assertIn(b'Reveal / Download', g1.data)
            qr = self.client.get(f'/qr/{key}')
            self.assertEqual(qr.status_code, 200)
            dl_get = self.client.get(f'/download/{key}')
            self.assertEqual(dl_get.status_code, 409)
            self.assertIn('X-Burn-Confirm', dl_get.headers)

        # Explicit POST /burn/<key> reveals once and destroys the share.
        revealed = self.client.post(f'/burn/{key}')
        self.assertEqual(revealed.status_code, 200)
        self.assertIn(b'top secret one-time note', revealed.data)

        # Subsequent GET or POST fails (burned).
        self.assertEqual(self.client.get(f'/share/{key}').status_code, 404)
        self.assertEqual(self.client.post(f'/burn/{key}').status_code, 404)

    def test_burn_after_download_concurrent_posts_only_one_winner(self):
        up = self.client.post('/upload', data={
            'mode': 'text', 'text': 'atomic race payload', 'expire': '1h',
            'burnAfterDownload': '1',
        })
        key = up.get_json()['uploads'][0]['key']

        def attempt(_):
            c = app.test_client()
            r = c.post(f'/burn/{key}')
            return r.status_code, b'atomic race payload' in r.data

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(attempt, range(6)))

        winners = [r for r in results if r[0] == 200 and r[1]]
        self.assertEqual(len(winners), 1, f'Expected exactly 1 winner, got: {results}')

    def test_burn_after_download_mcp_retrieval_works_once(self):
        up = self.client.post('/upload', data={
            'mode': 'text', 'text': 'mcp burn secret', 'expire': '1h',
            'burnAfterDownload': '1',
        })
        key = up.get_json()['uploads'][0]['key']
        rpc = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
               'params': {'name': 'get_shared_content', 'arguments': {'code': key}}}
        first = self.client.post('/mcp', json=rpc)
        self.assertEqual(first.status_code, 200)
        self.assertIn(b'mcp burn secret', first.data)
        second = self.client.post('/mcp', json=rpc)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.get_json()['result'].get('isError'))

    # ── Item 3: Live Room & Request Files limits, blocked types, rate limits ──

    def test_live_room_limits_blocked_extensions_and_rate_limits(self):
        created = self.client.post('/api/room/create')
        self.assertEqual(created.status_code, 200)
        code = created.get_json()['code']
        self.assertEqual(len(code), 8)

        # Blocked file extension rejected
        up = self.client.post('/upload', data={'mode': 'text', 'text': 'x', 'expire': '1h'})
        sk = up.get_json()['uploads'][0]['key']
        bad_ext = self.client.post(f'/api/room/{code}/items', json={
            'kind': 'file', 'sender': 'Mac', 'name': 'malware.exe', 'share_key': sk,
        })
        self.assertEqual(bad_ext.status_code, 400)

        # Item count cap enforced
        with patch.object(features, 'ROOM_MAX_ITEMS', 2):
            self.assertEqual(self.client.post(f'/api/room/{code}/items', json={'kind': 'text', 'content': 'one'}).status_code, 201)
            self.assertEqual(self.client.post(f'/api/room/{code}/items', json={'kind': 'text', 'content': 'two'}).status_code, 201)
            self.assertEqual(self.client.post(f'/api/room/{code}/items', json={'kind': 'text', 'content': 'three'}).status_code, 429)

        # Creation rate limited under upload bucket
        with patch.dict(app.config, UPLOAD_RATE_LIMIT=1):
            self.client.post('/api/room/create')
            self.assertEqual(self.client.post('/api/room/create').status_code, 429)

    def test_request_files_limits_blocked_extensions_escaping_and_isolation(self):
        import io
        import requests as _req
        created = self.client.post('/api/request/create', json={
            'title': 'CS-101 <script>alert(1)</script>', 'description': 'PDF only', 'expire': '24h',
        })
        self.assertEqual(created.status_code, 201)
        data = created.get_json()
        code = data['code']
        manage_url = data['manage_url']

        blob_resp = _req.Response()
        blob_resp.status_code = 200
        blob_resp._content = b'{"url": "https://teststore.private.blob.vercel-storage.com/shares/' + b'd' * 32 + b'/lab2.pdf"}'
        blob_resp._content_consumed = True

        with patch.dict(app.config, BLOB_READ_WRITE_TOKEN='vercel_blob_rw_teststore_fake'), \
             patch('flask_app.requests.put', return_value=blob_resp):
            # Blocked extension rejected
            bad = self.client.post(f'/api/request/{code}/upload', data={
                'sender_name': 'Aryan', 'file': (io.BytesIO(b'bad'), 'virus.bat'),
            })
            self.assertEqual(bad.status_code, 400)

            # Valid submission succeeds and escapes XSS in collector view
            sub = self.client.post(f'/api/request/{code}/upload', data={
                'sender_name': '<b>Aryan</b>', 'file': (io.BytesIO(b'assignment body'), 'lab2.pdf'),
            })
            self.assertEqual(sub.status_code, 201)

            # Submission count limit enforced
            with patch.object(features, 'REQUEST_MAX_SUBMISSIONS', 1):
                capped = self.client.post(f'/api/request/{code}/upload', data={
                    'sender_name': 'Bob', 'file': (io.BytesIO(b'assignment 2'), 'lab3.pdf'),
                })
                self.assertEqual(capped.status_code, 429)

        # Public view hides submissions & escapes title
        pub = self.client.get(f'/r/{code}')
        self.assertEqual(pub.status_code, 200)
        self.assertNotIn(b'<script>alert(1)</script>', pub.data)
        self.assertNotIn(b'lab2.pdf', pub.data)

        # Collector view shows submission and escapes sender_name
        mgr_path = f'/r/{code}?' + manage_url.split('?')[1]
        mgr = self.client.get(mgr_path)
        self.assertEqual(mgr.status_code, 200)
        self.assertIn(b'lab2.pdf', mgr.data)
        self.assertNotIn(b'<b>Aryan</b>', mgr.data)
        self.assertIn(b'&lt;b&gt;Aryan&lt;/b&gt;', mgr.data)

    def test_pwa_manifest_service_worker_and_share_target(self):
        manifest = self.client.get('/static/manifest.json')
        self.assertEqual(manifest.status_code, 200)
        self.assertEqual(manifest.get_json()['share_target']['action'], '/share-target')
        sw = self.client.get('/sw.js')
        self.assertEqual(sw.status_code, 200)
        self.assertEqual(sw.headers.get('Service-Worker-Allowed'), '/')
        shared = self.client.post('/share-target', data={'title': 'Android', 'url': 'https://alienxfilev2.onrender.com'})
        self.assertEqual(shared.status_code, 302)
        self.assertIn('/share/', shared.location)


if __name__ == '__main__':
    unittest.main()
