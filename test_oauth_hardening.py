"""Registration input hardening and login rate-limit behaviour.

Uses the project's established pattern from ``test_oauth.py``: patch
``app.config`` directly rather than setting environment variables. ``flask_app``
reads its env once at import, so a test that sets ``os.environ`` after another
module has already imported it has no effect, and every test silently shares one
database.
"""

import os
import re
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from argon2 import PasswordHasher

from flask_app import app, initialize_database

OWNER = 'owner'
OWNER_PASSWORD = 'correct-horse-battery-staple'
OWNER_HASH = PasswordHasher().hash(OWNER_PASSWORD)
ISSUER = 'https://example.com'


class _OAuthAppCase(unittest.TestCase):
    """Shared setup: OAuth enabled, own SQLite file, permissive unrelated limits."""

    login_rate_limit = 20

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='alienx-hardening-')
        self.addCleanup(directory.cleanup)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(app.config, **{
            'TESTING': True,
            'DATABASE': str(Path(directory.name) / 'oauth.sqlite3'),
            'DATABASE_URL': None,
            'SECRET_KEY': 'hardening-test-secret-key',
            'OAUTH_ENABLED': True,
            'OAUTH_ISSUER': ISSUER,
            'OAUTH_AUDIENCE': ISSUER + '/mcp',
            'OAUTH_OWNER_CONFIGURED': True,
            'OWNER_USERNAME': OWNER,
            'OWNER_PASSWORD_HASH': OWNER_HASH,
            'OAUTH_LOGIN_WINDOW': 900,
            'OAUTH_DCR_ENABLED': True,
            'OAUTH_COOKIE_SECURE': False,
            'OAUTH_REGISTER_RATE_LIMIT': 1000,
            'OAUTH_ACCOUNT_RATE_LIMIT': 1000,
            'LOGIN_RATE_LIMIT': self.login_rate_limit,
            'RATE_WINDOW_SECONDS': 600,
            'TRUST_PYTHONANYWHERE_PROXY': False,
            'TRUST_RENDER_PROXY': False,
        }))
        with app.app_context():
            initialize_database()
        self.client = app.test_client()


class RegistrationHardeningTest(_OAuthAppCase):
    def setUp(self):
        super().setUp()
        self.base = {'redirect_uris': ['https://example.com/cb']}

    def _register(self, **overrides):
        return self.client.post('/oauth/register', json=dict(self.base, **overrides))

    def test_valid_registration_is_accepted(self):
        self.assertEqual(self._register().status_code, 201)

    def test_valid_metadata_is_accepted(self):
        response = self._register(
            logo_uri='https://example.com/logo.png',
            contacts=['owner@example.com'],
            software_id='alienxfile-client',
        )
        self.assertEqual(response.status_code, 201)

    def test_non_string_grant_type_is_rejected_not_a_server_error(self):
        # A dict entry is unhashable; building a set from it raised TypeError
        # and surfaced as a 500 before this was validated.
        response = self._register(grant_types=[{'injected': 1}])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()['error'], 'invalid_client_metadata')

    def test_oversized_metadata_uri_is_rejected(self):
        response = self._register(logo_uri='https://example.com/' + 'x' * 600)
        self.assertEqual(response.status_code, 400)

    def test_plain_http_metadata_uri_is_rejected(self):
        self.assertEqual(self._register(logo_uri='http://evil.example/x.png').status_code, 400)

    def test_localhost_http_metadata_uri_is_allowed(self):
        self.assertEqual(self._register(logo_uri='http://localhost:8080/l.png').status_code, 201)

    def test_malformed_ipv6_metadata_uri_is_rejected_not_a_server_error(self):
        # urlparse raises ValueError on an unterminated IPv6 literal, which
        # reached the client as a 500 before it was caught.
        for bad in ('https://[oops', 'http://[::1', 'https://user@[v1.x'):
            with self.subTest(logo_uri=bad):
                self.assertEqual(self._register(logo_uri=bad).status_code, 400)

    def test_malformed_contacts_are_rejected(self):
        for contacts in ({'not': 'a list'}, [123], [''], ['x' * 300], ['a'] * 6):
            with self.subTest(contacts=contacts):
                self.assertEqual(self._register(contacts=contacts).status_code, 400)

    def test_malformed_software_fields_are_rejected(self):
        self.assertEqual(self._register(software_id=99).status_code, 400)
        self.assertEqual(self._register(software_version='v' * 200).status_code, 400)

    def test_oversized_body_is_rejected_before_parsing(self):
        body = b'{"redirect_uris":["https://example.com/cb"],"pad":"' + b'x' * 70_000 + b'"}'
        response = self.client.post(
            '/oauth/register', data=body, content_type='application/json')
        self.assertEqual(response.status_code, 413)

    def test_error_responses_do_not_echo_submitted_values(self):
        marker = 'CANARY-VALUE-SHOULD-NOT-APPEAR'
        response = self._register(software_id=marker + 'x' * 200)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(marker, response.get_data(as_text=True))


class LoginRateLimitTest(_OAuthAppCase):

    def _attempt(self, username, password):
        page = self.client.get('/login')
        token = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)
        self.assertIsNotNone(token, 'login form must expose a CSRF token')
        return self.client.post('/login', data={
            'csrf_token': token.group(1).decode(),
            'username': username,
            'password': password,
        })

    def test_correct_password_signs_in_immediately(self):
        self.assertEqual(self._attempt('owner', OWNER_PASSWORD).status_code, 303)

    def test_username_rotation_from_one_address_is_still_limited(self):
        # The per-username counter alone is trivially reset by changing the
        # username, so the independent per-address counter has to stop this.
        codes = [self._attempt(f'user{i}', 'wrong').status_code for i in range(26)]
        self.assertIn(429, codes, 'rotating usernames must not bypass the limit')
        first = codes.index(429)
        self.assertGreater(first, 0, 'a first attempt must never be throttled')
        self.assertTrue(all(code == 401 for code in codes[:first]))

    def test_successful_sign_in_does_not_consume_the_budget(self):
        from oauth import blueprint
        # Sign in, drop the session, repeat. A success must not charge the
        # counter, so the owner can never lock themselves out by logging in.
        for _ in range(5):
            self.assertEqual(self._attempt('owner', OWNER_PASSWORD).status_code, 303)
            # Drop the session cookie so the next GET /login renders the form
            # again rather than redirecting an already-signed-in caller.
            self.client.delete_cookie(blueprint.SESSION_COOKIE)

        from flask_app import get_db, query

        # Assert the counters gained no hits at all, rather than merely staying
        # under the limit: a leak of a few units would pass a limit-only check.
        with app.test_request_context('/login'):
            rows = query(
                get_db(),
                "SELECT ip, action, hits FROM rate_limits WHERE action IN "
                "('login_addr', 'login_user')",
                (),
            ).fetchall()
        self.assertEqual(
            [(row['ip'], row['action'], row['hits']) for row in rows], [],
            'successful sign-ins must leave no login rate-limit rows behind',
        )

    def test_throttled_response_carries_retry_after(self):
        response = None
        for i in range(30):
            response = self._attempt(f'u{i}', 'wrong')
            if response.status_code == 429:
                break
        self.assertEqual(response.status_code, 429)
        self.assertTrue(response.headers.get('Retry-After'))

    def test_unrelated_request_does_not_clear_login_throttling_early(self):
        import time

        from flask_app import check_rate_limit, get_db, query
        from oauth import store

        with app.test_request_context('/login'):
            initialize_database()
            address = store.client_address()
            for _ in range(self.login_rate_limit + 5):
                store.record_rate_limit('login_addr', address, self.login_rate_limit, 900)
            self.assertTrue(store.rate_limited('login_addr', address, self.login_rate_limit, 900))

            # 700s old: inside the 900s login window but outside the 600s sweep
            # cutoff, so an unrelated request used to delete the counter and
            # hand an attacker a fresh brute-force budget.
            query(get_db(), "UPDATE rate_limits SET started = ? WHERE action = 'login_addr'",
                  (time.time() - 700,))
            check_rate_limit('lookup', 1000, 600)
            self.assertTrue(
                store.rate_limited('login_addr', address, self.login_rate_limit, 900),
                'an unrelated request must not clear login throttling early',
            )

            # Past the login window the counter should genuinely be gone.
            query(get_db(), "UPDATE rate_limits SET started = ? WHERE action = 'login_addr'",
                  (time.time() - 1000,))
            check_rate_limit('lookup', 1000, 600)
            self.assertFalse(
                store.rate_limited('login_addr', address, self.login_rate_limit, 900))

    def test_concurrent_attempts_cannot_overrun_the_budget(self):
        """The reservation must serialise concurrent callers.

        Check-then-act admitted every concurrent request, because each read the
        same stale count before any of them wrote. The sleep stands in for the
        Argon2 verification that sits between the two steps in the real handler.
        """
        import threading
        import time

        from oauth import store

        limit = 5
        workers = 12
        admitted = []
        lock = threading.Lock()
        barrier = threading.Barrier(workers)

        def attempt():
            with app.test_request_context('/login'):
                barrier.wait()
                if not store.reserve_rate_limit('login_addr', '198.51.100.7', limit, 900):
                    with lock:
                        admitted.append(1)
                    time.sleep(0.05)

        with app.test_request_context('/login'):
            initialize_database()
        threads = [threading.Thread(target=attempt) for _ in range(workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertLessEqual(
            len(admitted), limit + 1,
            f'{len(admitted)} of {workers} concurrent attempts were admitted against '
            f'limit {limit}; the reservation is not atomic',
        )

    def test_successful_sign_in_releases_its_reservation(self):
        from oauth import store

        with app.test_request_context('/login'):
            initialize_database()
            address = '203.0.113.42'
            self.assertFalse(store.reserve_rate_limit('login_addr', address, 5, 900))
            self.assertFalse(store.reserve_rate_limit('login_addr', address, 5, 900))
            store.release_rate_limit('login_addr', address)
            store.release_rate_limit('login_addr', address)
            # Both reservations released, so the row is gone rather than negative.
            self.assertFalse(store.rate_limited('login_addr', address, 5, 900))
            # Releasing past zero must not underflow into a negative budget.
            store.release_rate_limit('login_addr', address)
            self.assertFalse(store.rate_limited('login_addr', address, 5, 900))

    def test_expired_window_recovers(self):
        from oauth import store

        with app.test_request_context('/login'):
            initialize_database()
            address = store.client_address()
            for _ in range(25):
                store.record_rate_limit('login_addr', address, 20, 900)
            self.assertTrue(store.rate_limited('login_addr', address, 20, 900))
            # Same counter, read against an already-elapsed window: the row is
            # expired and must be pruned rather than read as still over budget.
            self.assertFalse(store.rate_limited('login_addr', address, 20, 0))


if __name__ == '__main__':
    unittest.main()
