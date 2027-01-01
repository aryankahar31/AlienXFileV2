"""Tests for Burn After Download, Live Room, Request Files Link, and PWA Share Target."""
import os
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import patch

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
            UPLOAD_RATE_LIMIT=100, LOOKUP_RATE_LIMIT=100,
        ))
        self.client = app.test_client()

    def test_burn_after_download_text_share_self_destructs_after_first_view(self):
        up = self.client.post('/upload', data={
            'mode': 'text', 'text': 'top secret one-time note', 'expire': '1h',
            'burnAfterDownload': '1',
        })
        self.assertEqual(up.status_code, 200)
        share = up.get_json()['uploads'][0]
        self.assertTrue(share.get('burn_after_download'))
        key = share['key']

        first = self.client.get(f'/share/{key}')
        self.assertEqual(first.status_code, 200)
        self.assertIn(b'top secret one-time note', first.data)

        second = self.client.get(f'/share/{key}')
        self.assertEqual(second.status_code, 404)

    def test_live_room_create_sync_and_qr(self):
        created = self.client.post('/api/room/create')
        self.assertEqual(created.status_code, 200)
        code = created.get_json()['code']

        page = self.client.get(f'/room/{code}')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers.get('Cache-Control'), 'no-store')
        self.assertIn('noindex', page.headers.get('X-Robots-Tag', ''))

        qr = self.client.get(f'/qr/room/{code}')
        self.assertEqual(qr.status_code, 200)
        self.assertEqual(qr.mimetype, 'image/svg+xml')

        post = self.client.post(f'/api/room/{code}/items', json={
            'kind': 'text', 'sender': 'MacBook', 'name': 'Snippet', 'content': 'https://example.com/hello',
        })
        self.assertEqual(post.status_code, 201)

        feed = self.client.get(f'/api/room/{code}/items')
        self.assertEqual(feed.status_code, 200)
        items = feed.get_json()['items']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['content'], 'https://example.com/hello')

    def test_request_files_link_isolates_submissions_to_manager(self):
        created = self.client.post('/api/request/create', json={
            'title': 'CS-101 Assignment 2', 'description': 'PDF only', 'expire': '24h',
        })
        self.assertEqual(created.status_code, 201)
        data = created.get_json()
        code = data['code']
        manage_url = data['manage_url']

        # Upload a file/text share and attach as submission
        up = self.client.post('/upload', data={'mode': 'text', 'text': 'assignment body', 'expire': '24h'})
        share_key = up.get_json()['uploads'][0]['key']
        sub = self.client.post(f'/api/request/{code}/submit', json={
            'share_key': share_key, 'sender_name': 'Aryan', 'filename': 'lab2.pdf', 'size': 1234,
        })
        self.assertEqual(sub.status_code, 201)

        # Public uploader view must NOT leak submitted files
        public_page = self.client.get(f'/r/{code}')
        self.assertEqual(public_page.status_code, 200)
        self.assertNotIn(b'lab2.pdf', public_page.data)

        # Wrong manage token must NOT leak submitted files
        bad_mgr = self.client.get(f'/r/{code}?manage=wrongtoken')
        self.assertEqual(bad_mgr.status_code, 200)
        self.assertNotIn(b'lab2.pdf', bad_mgr.data)

        # Valid collector manage link shows submissions
        mgr_path = manage_url.split('localhost')[-1] if 'localhost' in manage_url else f'/r/{code}?' + manage_url.split('?')[1]
        mgr_page = self.client.get(mgr_path)
        self.assertEqual(mgr_page.status_code, 200)
        self.assertIn(b'lab2.pdf', mgr_page.data)
        self.assertIn(b'Aryan', mgr_page.data)

    def test_pwa_manifest_service_worker_and_share_target(self):
        manifest = self.client.get('/static/manifest.json')
        self.assertEqual(manifest.status_code, 200)
        mjson = manifest.get_json()
        self.assertEqual(mjson['share_target']['action'], '/share-target')

        sw = self.client.get('/sw.js')
        self.assertEqual(sw.status_code, 200)
        self.assertEqual(sw.headers.get('Service-Worker-Allowed'), '/')

        shared = self.client.post('/share-target', data={'title': 'From Android', 'url': 'https://alienxfilev2.onrender.com'})
        self.assertEqual(shared.status_code, 302)
        self.assertIn('/share/', shared.location)


if __name__ == '__main__':
    unittest.main()
