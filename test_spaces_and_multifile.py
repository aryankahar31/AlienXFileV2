"""Tests for multi-file rooms/requests, collector permissions, college-NAT rate limits, and icon assets."""
import io
import os
import tempfile
import unittest
import zipfile
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import requests

import features
import flask_app
from flask_app import app

BLOB_TOKEN = 'vercel_blob_rw_teststore_fakecredential'
BLOB_URL = 'https://teststore.private.blob.vercel-storage.com/shares/' + 'c' * 32 + '/item.txt'


def _mock_blob_put(url=BLOB_URL):
    resp = requests.Response()
    resp.status_code = 200
    resp._content = ('{"url": "' + url + '"}').encode()
    resp._content_consumed = True
    return resp


def _mock_blob_get(body=b'SUBMISSION_CONTENT'):
    resp = MagicMock()
    resp.status_code = 200
    resp.content = body
    resp.iter_content.return_value = iter([body])
    resp.close = MagicMock()
    return resp


class SpacesAndMultiFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = os.path.join(self.tmp.name, 'spaces.db')
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(patch.dict(
            app.config,
            TESTING=True,
            DATABASE_URL='',
            DATABASE=self.db_path,
            BLOB_READ_WRITE_TOKEN=BLOB_TOKEN,
            UPLOAD_RATE_LIMIT=120,
            REQUEST_SUBMIT_RATE_LIMIT=250,
            LOOKUP_RATE_LIMIT=30,
            RATE_WINDOW_SECONDS=600,
        ))
        self.client = app.test_client()

    def test_live_room_multifile_delete_clear_and_expiry_metadata(self):
        created = self.client.post('/api/room/create')
        self.assertEqual(created.status_code, 200)
        code = created.get_json()['code']
        self.assertIn('expires', created.get_json())

        # Blocked file fails 400 without stopping subsequent valid files
        with patch('flask_app.requests.put', return_value=_mock_blob_put()):
            bad = self.client.post(f'/api/room/{code}/upload', data={
                'sender': 'Laptop', 'file': (io.BytesIO(b'MZ'), 'malware.exe'),
            })
            self.assertEqual(bad.status_code, 400)

            ok1 = self.client.post(f'/api/room/{code}/upload', data={
                'sender': 'Laptop', 'file': (io.BytesIO(b'file one'), 'one.txt'),
            })
            ok2 = self.client.post(f'/api/room/{code}/upload', data={
                'sender': 'Phone', 'file': (io.BytesIO(b'file two'), 'two.txt'),
            })
            self.assertEqual(ok1.status_code, 201)
            self.assertEqual(ok2.status_code, 201)
            id1 = ok1.get_json()['id']

        feed = self.client.get(f'/api/room/{code}/items')
        self.assertEqual(feed.status_code, 200)
        data = feed.get_json()
        self.assertIn('expires', data)
        self.assertEqual(len(data['items']), 2)

        # Delete single item
        with patch('flask_app.delete_blobs'):
            d1 = self.client.delete(f'/api/room/{code}/items/{id1}')
            self.assertEqual(d1.status_code, 200)
        self.assertEqual(len(self.client.get(f'/api/room/{code}/items').get_json()['items']), 1)

        # Clear room
        with patch('flask_app.delete_blobs'):
            clr = self.client.post(f'/api/room/{code}/clear')
            self.assertEqual(clr.status_code, 200)
            self.assertEqual(clr.get_json()['cleared'], 1)
        self.assertEqual(len(self.client.get(f'/api/room/{code}/items').get_json()['items']), 0)

    def test_request_collector_permissions_manage_zip_delete_and_close(self):
        created = self.client.post('/api/request/create', json={
            'title': 'CS-101 Lab', 'description': 'Upload PDF', 'expire': '24h',
        })
        self.assertEqual(created.status_code, 201)
        info = created.get_json()
        code = info['code']
        manage_token = info['manage_url'].split('manage=')[1]

        # Submit two files via direct request upload endpoint (one blocked file rejected before storage)
        with patch('flask_app.requests.put', return_value=_mock_blob_put()):
            bad = self.client.post(f'/api/request/{code}/upload', data={
                'sender_name': 'Alice', 'file': (io.BytesIO(b'bad'), 'virus.exe'),
            })
            self.assertEqual(bad.status_code, 400)

            s1 = self.client.post(f'/api/request/{code}/upload', data={
                'sender_name': 'Alice', 'file': (io.BytesIO(b'ALICE_WORK'), 'alice.txt'),
            })
            s2 = self.client.post(f'/api/request/{code}/upload', data={
                'sender_name': 'Bob', 'file': (io.BytesIO(b'BOB_WORK'), 'bob.txt'),
            })
            self.assertEqual(s1.status_code, 201)
            self.assertEqual(s2.status_code, 201)
            sub1_id = s1.get_json()['id']

        # Submitter page NEVER exposes Alice/Bob submissions
        pub_page = self.client.get(f'/r/{code}').get_data(as_text=True)
        self.assertNotIn('alice.txt', pub_page)
        self.assertNotIn('bob.txt', pub_page)

        # Unauthorized callers (no token or wrong token) are blocked with 403 on every collector route
        for headers in ({}, {'X-Manage-Token': 'wrong-token'}):
            self.assertEqual(
                self.client.patch(f'/api/request/{code}/manage', json={'title': 'Hacked'}, headers=headers).status_code,
                403,
            )
            self.assertEqual(
                self.client.delete(f'/api/request/{code}/submissions/{sub1_id}', headers=headers).status_code,
                403,
            )
            self.assertEqual(
                self.client.get(f'/api/request/{code}/zip', headers=headers).status_code,
                403,
            )

        # Collector with valid manage token can edit title/description & extend expiry
        upd = self.client.patch(
            f'/api/request/{code}/manage',
            json={'title': 'CS-101 Lab Updated', 'description': 'New instructions', 'extend': '24h'},
            headers={'X-Manage-Token': manage_token},
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.get_json()['title'], 'CS-101 Lab Updated')

        # Collector can download all submissions as ZIP
        with patch('flask_app.requests.get', return_value=_mock_blob_get(b'SUBMISSION_BYTES')):
            zresp = self.client.get(f'/api/request/{code}/zip?manage={manage_token}')
            self.assertEqual(zresp.status_code, 200)
            self.assertEqual(zresp.mimetype, 'application/zip')
            with zipfile.ZipFile(io.BytesIO(zresp.get_data())) as zf:
                names = zf.namelist()
                self.assertEqual(len(names), 2)
                self.assertTrue(any('alice.txt' in n for n in names))
                self.assertTrue(any('bob.txt' in n for n in names))

        # Collector can delete a submission
        with patch('flask_app.delete_blobs'):
            del_r = self.client.delete(
                f'/api/request/{code}/submissions/{sub1_id}',
                headers={'X-Manage-Token': manage_token},
            )
            self.assertEqual(del_r.status_code, 200)

        # Collector can close the link -> submitters get 410, collector still sees inbox
        closed = self.client.patch(
            f'/api/request/{code}/manage',
            json={'close': True},
            headers={'X-Manage-Token': manage_token},
        )
        self.assertEqual(closed.status_code, 200)
        self.assertTrue(closed.get_json()['is_closed'])
        self.assertEqual(self.client.get(f'/r/{code}').status_code, 410)
        self.assertEqual(
            self.client.post(f'/api/request/{code}/upload', data={
                'sender_name': 'Late', 'file': (io.BytesIO(b'late'), 'late.txt'),
            }).status_code,
            410,
        )
        self.assertEqual(self.client.get(f'/r/{code}?manage={manage_token}').status_code, 200)

    def test_rate_limits_allow_multifile_and_class_of_60_behind_one_college_ip(self):
        # 1) 35 separate uploads to /upload must NOT hit 429 under default UPLOAD_RATE_LIMIT=120
        for i in range(35):
            r = self.client.post('/upload', data={'mode': 'text', 'text': f'multi {i}', 'expire': '1h'})
            self.assertEqual(r.status_code, 200, f'Upload #{i + 1} hit {r.status_code}')

        # 2) Class of 60+ students behind ONE college IP submitting to one request must NOT hit 429
        created = self.client.post('/api/request/create', json={'title': 'Class of 65', 'expire': '24h'})
        code = created.get_json()['code']
        with patch('flask_app.requests.put', return_value=_mock_blob_put()):
            for i in range(65):
                r = self.client.post(f'/api/request/{code}/upload', data={
                    'sender_name': f'Student {i + 1}',
                    'file': (io.BytesIO(f'work {i}'.encode()), f'lab_{i}.txt'),
                })
                self.assertEqual(r.status_code, 201, f'Student #{i + 1} hit {r.status_code}')

    def test_monochrome_icon_pwa_manifest_and_reduced_motion_favicon(self):
        svg = self.client.get('/static/favicon.svg')
        self.assertEqual(svg.status_code, 200)
        self.assertIn(b'<svg', svg.data)
        self.assertEqual(self.client.get('/static/icon-192.png').status_code, 200)
        self.assertEqual(self.client.get('/static/icon-512.png').status_code, 200)

        manifest = self.client.get('/static/manifest.json').get_json()
        srcs = [i['src'] for i in manifest['icons']]
        self.assertIn('/static/icon-192.png', srcs)
        self.assertIn('/static/icon-512.png', srcs)

        fav_js = self.client.get('/static/js/favicon-upload.js').get_data(as_text=True)
        self.assertIn('prefers-reduced-motion: reduce', fav_js)
        self.assertIn('setUploading', fav_js)

        for path in ('/', '/room', '/request', '/download'):
            html = self.client.get(path).get_data(as_text=True)
            self.assertIn('brand-emblem-svg', html)

    # ── Failing-first tests for PR #8 security audit items 1-4 ───────────────

    def test_1_cannot_attach_or_delete_someone_elses_share_via_room_or_request(self):
        # Victim creates an independent share
        victim = self.client.post('/upload', data={'mode': 'text', 'text': 'VICTIM_SECRET', 'expire': '1h'})
        self.assertEqual(victim.status_code, 200)
        victim_key = victim.get_json()['uploads'][0]['key']

        # Attacker creates a room and tries to attach victim_key via JSON path -> must be rejected
        room_code = self.client.post('/api/room/create').get_json()['code']
        attach_room = self.client.post(f'/api/room/{room_code}/items', json={
            'kind': 'file', 'sender': 'Attacker', 'name': 'stolen.txt', 'share_key': victim_key,
        })
        self.assertEqual(attach_room.status_code, 400, 'Room JSON path must not attach arbitrary share_key')

        # Attacker creates a request and tries to attach victim_key via /submit -> must not exist / rejected
        req = self.client.post('/api/request/create', json={'title': 'Trap', 'expire': '24h'}).get_json()
        req_code = req['code']
        manage_token = req['manage_url'].split('manage=')[1]
        attach_req = self.client.post(f'/api/request/{req_code}/submit', json={
            'share_key': victim_key, 'sender_name': 'Attacker', 'filename': 'stolen.txt',
        })
        self.assertIn(attach_req.status_code, (404, 405, 410), 'Request /submit attach path must be removed')

        # Even if a DB row in room_items/request_submissions somehow points to victim_key without ownership,
        # deleting/clearing MUST NOT delete victim's share!
        with app.app_context():
            db = flask_app.get_db()
            features.ensure_feature_tables(db)
            flask_app.query(
                db,
                '''INSERT INTO room_items (id, room_code, sender, kind, name, content, share_key, created_at, expires)
                   VALUES ('forged01', ?, 'X', 'file', 'f.txt', NULL, ?, 1.0, 9999999999.0)''',
                (room_code, victim_key),
            )
            flask_app.query(
                db,
                '''INSERT INTO request_submissions (id, request_code, share_key, sender_name, filename, size, created_at)
                   VALUES ('forged02', ?, ?, 'X', 'f.txt', 13, 1.0)''',
                (req_code, victim_key),
            )
            db.commit()

        self.client.delete(f'/api/room/{room_code}/items/forged01')
        self.client.post(f'/api/room/{room_code}/clear')
        self.client.delete(f'/api/request/{req_code}/submissions/forged02', headers={'X-Manage-Token': manage_token})
        # Victim's share MUST still exist!
        self.assertEqual(self.client.get(f'/share/{victim_key}').status_code, 200)

    def test_2_request_zip_enforces_resolve_share_access_and_refuses_burn_shares(self):
        with patch('flask_app.requests.put', return_value=_mock_blob_put()), \
             patch('flask_app.requests.get', return_value=_mock_blob_get(b'BURN_CANARY_BYTES')), \
             patch('flask_app.delete_blobs'):
            up = self.client.post('/upload', data={
                'mode': 'file', 'expire': '1h', 'burnAfterDownload': '1',
                'file': (io.BytesIO(b'BURN_CANARY_BYTES'), 'burn.txt'),
            })
            burn_key = up.get_json()['uploads'][0]['key']
            req = self.client.post('/api/request/create', json={'title': 'ZipTest', 'expire': '24h'}).get_json()
            req_code = req['code']
            manage_token = req['manage_url'].split('manage=')[1]

            # Simulate a submission pointing to burn_key directly in DB
            with app.app_context():
                db = flask_app.get_db()
                features.ensure_feature_tables(db)
                flask_app.query(
                    db,
                    '''INSERT INTO request_submissions (id, request_code, share_key, sender_name, filename, size, created_at)
                       VALUES ('burnsub1', ?, ?, 'Eve', 'burn.txt', 17, 1.0)''',
                    (req_code, burn_key),
                )
                db.commit()

            zresp = self.client.get(f'/api/request/{req_code}/zip?manage={manage_token}')
            self.assertNotIn(b'BURN_CANARY_BYTES', zresp.get_data())
            if zresp.status_code == 200 and zresp.mimetype == 'application/zip':
                with zipfile.ZipFile(io.BytesIO(zresp.get_data())) as zf:
                    for name in zf.namelist():
                        self.assertNotIn(b'BURN_CANARY_BYTES', zf.read(name))
            # Burn share must remain unconsumed
            self.assertEqual(self.client.get(f'/share/{burn_key}').status_code, 200)

    def test_3_request_zip_spools_to_disk_and_reports_skipped_files(self):
        req = self.client.post('/api/request/create', json={'title': 'CapTest', 'expire': '24h'}).get_json()
        req_code = req['code']
        manage_token = req['manage_url'].split('manage=')[1]

        with patch('flask_app.requests.put', return_value=_mock_blob_put()):
            r1 = self.client.post(f'/api/request/{req_code}/upload', data={
                'sender_name': 'Alice', 'file': (io.BytesIO(b'A' * 10), 'first.txt'),
            })
            r2 = self.client.post(f'/api/request/{req_code}/upload', data={
                'sender_name': 'Bob', 'file': (io.BytesIO(b'B' * 10), 'second.txt'),
            })
            self.assertEqual(r1.status_code, 201)
            self.assertEqual(r2.status_code, 201)

        with patch.object(flask_app, 'MAX_ZIP_TOTAL_BYTES', 12), \
             patch('flask_app.requests.get', return_value=_mock_blob_get(b'0123456789')):
            zresp = self.client.get(f'/api/request/{req_code}/zip?manage={manage_token}')
            self.assertEqual(zresp.status_code, 200)
            self.assertIn('X-Zip-Skipped-Files', zresp.headers)
            self.assertIn('second.txt', zresp.headers['X-Zip-Skipped-Files'])
            with zipfile.ZipFile(io.BytesIO(zresp.get_data())) as zf:
                names = zf.namelist()
                self.assertIn('_SKIPPED_FILES.txt', names)
                manifest_text = zf.read('_SKIPPED_FILES.txt').decode()
                self.assertIn('second.txt', manifest_text)

    def test_4_per_ip_upload_bytes_cap_blocks_storage_flood_before_blob_upload(self):
        with patch.dict(app.config, UPLOAD_RATE_LIMIT=120, UPLOAD_BYTES_PER_IP_WINDOW=100):
            with patch('flask_app.requests.put', return_value=_mock_blob_put()):
                ok = self.client.post('/upload', data={
                    'mode': 'file', 'expire': '1h',
                    'file': (io.BytesIO(b'X' * 60), 'one.bin'),
                })
                self.assertEqual(ok.status_code, 200)

            with patch('flask_app.requests.put', side_effect=AssertionError('Must not upload over per-IP byte cap')):
                blocked = self.client.post('/upload', data={
                    'mode': 'file', 'expire': '1h',
                    'file': (io.BytesIO(b'Y' * 60), 'two.bin'),
                })
                self.assertEqual(blocked.status_code, 429)
                self.assertIn('Retry-After', blocked.headers)


if __name__ == '__main__':
    unittest.main()
