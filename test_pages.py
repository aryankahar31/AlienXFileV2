import os
import re
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from flask_app import app

CHALLENGE_PATH = '/.well-known/openai-apps-challenge'
PUBLIC_PAGES = ('/privacy', '/terms', '/support')
# Claims the pages must not make: nothing here has been verified for this service.
FORBIDDEN_CLAIMS = (
    'GDPR', 'CCPA', 'HIPAA', 'SOC 2', 'ISO 27001', 'PCI', '99.9',
    'end-to-end encrypted', 'zero-knowledge', 'encrypted at rest',
    'we never store', 'we will notify', 'guaranteed uptime', 'California',
    'iron-clad', 'military-grade',
)


class PagesTest(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.enter_context(patch.dict(app.config, TESTING=True, SUPPORT_EMAIL=''))
        self.client = app.test_client()

    # ── public legal/support pages ────────────────────────────────────────────

    def test_public_pages_render_without_a_database(self):
        for path in PUBLIC_PAGES:
            with self.subTest(path=path):
                with patch('flask_app.get_db',
                           side_effect=AssertionError('Public pages must not need a database')):
                    response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, 'text/html')
                html = response.get_data(as_text=True)
                self.assertIn('<h1>', html)
                # Indexable: no noindex header, index,follow meta, canonical URL.
                self.assertNotIn('noindex', response.headers.get('X-Robots-Tag', ''))
                self.assertIn('<meta name="robots" content="index, follow">', html)
                self.assertIn(f'<link rel="canonical" href="https://alienxfilev2.onrender.com{path}">',
                              html)
                self.assertIn('Content-Security-Policy', response.headers)
                # Cross-links between the sibling pages.
                for target in ('/', '/privacy', '/terms', '/support'):
                    self.assertIn(f'href="{target}"', html)
                # No internals ever reach the page.
                for needle in ('Traceback', '/Users/', 'sqlite3', 'DATABASE_URL',
                               'BLOB_READ_WRITE_TOKEN', 'SECRET'):
                    self.assertNotIn(needle, html)

    def test_privacy_policy_states_only_verifiable_facts(self):
        html = self.client.get('/privacy').get_data(as_text=True)
        # Facts we can point at in the code/config.
        for fact in ('no accounts', 'AES-GCM', 'PBKDF2', 'is never sent to the',
                     '12 hours, 1 day or 3 days', 'Neon', 'Vercel Blob',
                     'Litterbox', 'Fly.io', 'oaiusercontent.com', 'Google Fonts',
                     '10 minutes', '24 hours', 'do not set cookies', 'no ads',
                     'localStorage', 'Singapore'):
            with self.subTest(fact=fact):
                self.assertIn(fact, html)
        for claim in FORBIDDEN_CLAIMS:
            with self.subTest(claim=claim):
                self.assertNotIn(claim, html)

    def test_terms_cover_required_elements(self):
        html = self.client.get('/terms').get_data(as_text=True)
        for element in ('Child sexual abuse material', 'Malware', 'copyright',
                        'at least <strong>13 years old</strong>', 'as is',
                        'as available', 'may remove', 'Support page',
                        'temporary sharing, not a backup', 'Limitation of liability'):
            with self.subTest(element=element):
                self.assertIn(element, html)
        for claim in FORBIDDEN_CLAIMS:
            with self.subTest(claim=claim):
                self.assertNotIn(claim, html)

    def test_support_page_hides_contact_until_configured(self):
        html = self.client.get('/support').get_data(as_text=True)
        self.assertNotIn('mailto:', html)
        self.assertIn('not published at the moment', html)
        self.assertIn('Report abuse', html)
        self.assertIn('share code', html)
        with patch.dict(app.config, SUPPORT_EMAIL='help@example.com'):
            html = self.client.get('/support').get_data(as_text=True)
        self.assertIn('mailto:help@example.com', html)
        self.assertIn('help@example.com', html)
        for claim in FORBIDDEN_CLAIMS:
            self.assertNotIn(claim, html)

    def test_support_template_contains_no_hardcoded_address(self):
        source = Path(__file__).with_name('templates') / 'support.html'
        text = source.read_text(encoding='utf-8')
        self.assertEqual(re.findall(r'[\w.+-]+@[\w-]+\.[A-Za-z]{2,}', text), [])
        self.assertIn('{{ support_email }}', text)

    # ── challenge route ───────────────────────────────────────────────────────

    def test_challenge_route_serves_exact_token_as_plain_text(self):
        with patch.dict(os.environ):
            os.environ.pop('OPENAI_APPS_CHALLENGE_TOKEN', None)
            response = self.client.get(CHALLENGE_PATH)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.get_data(), b'')
            os.environ['OPENAI_APPS_CHALLENGE_TOKEN'] = 'challenge-token-123'
            response = self.client.get(CHALLENGE_PATH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'text/plain')
        self.assertEqual(response.get_data(), b'challenge-token-123')
        self.assertTrue(response.headers['Content-Type'].startswith('text/plain'))
        # The token path stays out of the crawlers' way.
        self.assertIn('noindex', response.headers.get('X-Robots-Tag', ''))
        # Unset again: back to a plain 404 with no body.
        response = self.client.get(CHALLENGE_PATH)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_data(), b'')

    def test_challenge_and_public_pages_do_not_disturb_discovery(self):
        robots = self.client.get('/robots.txt').get_data(as_text=True)
        sitemap = self.client.get('/sitemap.xml').get_data(as_text=True)
        self.assertIn('Sitemap: https://alienxfilev2.onrender.com/sitemap.xml', robots)
        self.assertNotIn('/privacy', sitemap)
        self.assertNotIn('openai-apps-challenge', robots)
        self.assertNotIn('openai-apps-challenge', sitemap)

    # ── crawler caching & startup regression tests ───────────────────────────

    def test_robots_and_sitemap_allow_public_caching_while_other_routes_stay_no_store(self):
        for ua in ('curl/8.5.0', 'Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)'):
            for path in ('/robots.txt', '/sitemap.xml'):
                with self.subTest(ua=ua, path=path):
                    resp = self.client.get(path, headers={'User-Agent': ua})
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.headers.get('Cache-Control'), 'public, max-age=3600')
                    self.assertNotIn('noindex', resp.headers.get('X-Robots-Tag', ''))
                    self.assertEqual(resp.headers.get('X-Content-Type-Options'), 'nosniff')

        # Dynamic, private, legal, and error routes must remain strictly no-store.
        for path in ('/', '/privacy', '/terms', '/support', '/share/nonexistent',
                     '/download/nonexistent', '/qr/nonexistent', '/api/preview/nonexistent'):
            with self.subTest(path=path):
                resp = self.client.get(path)
                self.assertEqual(resp.headers.get('Cache-Control'), 'no-store')
        for private_path in ('/share/nonexistent', '/download/nonexistent',
                             '/qr/nonexistent', '/api/preview/nonexistent'):
            with self.subTest(private_path=private_path):
                resp = self.client.get(private_path)
                self.assertIn('noindex', resp.headers.get('X-Robots-Tag', ''))

    def test_route_specific_dependencies_are_not_imported_at_startup(self):
        import subprocess
        import sys
        result = subprocess.run(
            [sys.executable, '-c',
             'import sys, flask_app; '
             'assert "qrcode" not in sys.modules, "qrcode imported eagerly"; '
             'assert "requests_toolbelt" not in sys.modules, "requests_toolbelt imported eagerly"'],
            cwd=Path(__file__).resolve().parent,
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_gunicorn_on_starting_initializes_database_and_pg_fast_path(self):
        import importlib.util
        import tempfile
        from unittest.mock import MagicMock
        import flask_app

        # 1) SQLite fresh & existing DB idempotency via gunicorn on_starting hook.
        spec = importlib.util.spec_from_file_location(
            'gunicorn_conf', Path(__file__).resolve().parent / 'gunicorn.conf.py'
        )
        conf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(conf)
        self.assertTrue(conf.preload_app)

        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, 'startup.db')
            with patch.dict(app.config, DATABASE_URL='', DATABASE=db_path):
                conf.on_starting(None)  # fresh DB
                conf.on_starting(None)  # existing DB (idempotent)

        # 2) PostgreSQL fast-path skips DDL when schema is already ready.
        ready_conn = MagicMock(spec=flask_app.psycopg.Connection)
        ready_conn.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value={
                'has_shares': True, 'has_rate_limits': True, 'has_oauth': True,
                'col_count': 4, 'provider_default': "'vercel'::text",
            })),
            MagicMock(fetchone=MagicMock(return_value=None)),
        ]
        with patch('flask_app.get_db', return_value=ready_conn):
            flask_app.initialize_database()
        ready_conn.transaction.assert_not_called()

        # 3) PostgreSQL fresh DB triggers full idempotent DDL transaction.
        fresh_conn = MagicMock(spec=flask_app.psycopg.Connection)
        fresh_conn.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value={
                'has_shares': False, 'has_rate_limits': False, 'has_oauth': False,
                'col_count': 0, 'provider_default': None,
            })),
            MagicMock(), MagicMock(), MagicMock(), MagicMock(),
            MagicMock(), MagicMock(), MagicMock(),
        ]
        with patch('flask_app.get_db', return_value=fresh_conn):
            flask_app.initialize_database()
        fresh_conn.transaction.assert_called_once()

        # 4) A database predating the OAuth tables must not count as ready, or the
        # idempotent OAUTH_SCHEMA never runs and enabling OAuth fails at runtime.
        legacy_conn = MagicMock(spec=flask_app.psycopg.Connection)
        legacy_conn.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value={
                'has_shares': True, 'has_rate_limits': True, 'has_oauth': False,
                'col_count': 4, 'provider_default': "'vercel'::text",
            })),
            MagicMock(), MagicMock(), MagicMock(), MagicMock(),
            MagicMock(), MagicMock(), MagicMock(),
        ]
        with patch('flask_app.get_db', return_value=legacy_conn):
            flask_app.initialize_database()
        legacy_conn.transaction.assert_called_once()
        self.assertIn(
            flask_app.SCHEMA,
            [call.args[0] for call in legacy_conn.execute.call_args_list if call.args],
            'the OAuth-aware schema must be executed against a pre-OAuth database',
        )


if __name__ == '__main__':
    unittest.main()
