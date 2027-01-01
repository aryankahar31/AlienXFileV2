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


if __name__ == '__main__':
    unittest.main()
