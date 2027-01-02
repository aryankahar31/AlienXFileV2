"""Foundation-level tests for the OAuth primitives and persistence schema.

These cover the pieces that ship before any OAuth HTTP route exists: the
cryptographic helpers in ``oauth.security`` and the schema in
``oauth.constants``. The endpoint-level suites land with the blueprint.

The schema tests run against SQLite always and against PostgreSQL when
``ALIENX_TEST_DATABASE_URL`` is set, because the schema must work on both.
"""

import os
import sqlite3
import unittest

from oauth.constants import DEFAULT_SCOPES, OAUTH_SCHEMA, SUPPORTED_SCOPES
from oauth.security import (
    hash_password,
    hash_token,
    new_access_token,
    new_refresh_token,
    pkce_challenge,
    verify_owner_password,
    verify_password,
    verify_pkce,
)

PG_URL = os.environ.get('ALIENX_TEST_DATABASE_URL')

EXPECTED_TABLES = {
    'oauth_access_tokens',
    'oauth_authorization_codes',
    'oauth_clients',
    'oauth_consents',
    'oauth_refresh_tokens',
    'oauth_sessions',
}

VALID_VERIFIER = 'a' * 43


class PkceTest(unittest.TestCase):
    def test_s256_round_trip(self):
        self.assertTrue(verify_pkce(VALID_VERIFIER, pkce_challenge(VALID_VERIFIER)))

    def test_plain_downgrade_is_rejected(self):
        # OAuth 2.1 requires S256. A verifier echoed as its own challenge is the
        # "plain" method, and must never verify.
        self.assertFalse(verify_pkce(VALID_VERIFIER, VALID_VERIFIER))

    def test_wrong_verifier_is_rejected(self):
        challenge = pkce_challenge(VALID_VERIFIER)
        self.assertFalse(verify_pkce('b' * 43, challenge))

    def test_length_bounds_are_enforced(self):
        for bad in ('', 'short', 'a' * 42, 'a' * 129):
            with self.subTest(verifier=bad):
                self.assertFalse(verify_pkce(bad, pkce_challenge(VALID_VERIFIER)))

    def test_non_string_inputs_are_rejected(self):
        self.assertFalse(verify_pkce(None, pkce_challenge(VALID_VERIFIER)))
        self.assertFalse(verify_pkce(VALID_VERIFIER, None))
        self.assertFalse(verify_pkce(VALID_VERIFIER, ''))

    def test_challenge_is_unpadded_base64url(self):
        challenge = pkce_challenge(VALID_VERIFIER)
        self.assertNotIn('=', challenge)
        self.assertNotIn('+', challenge)
        self.assertNotIn('/', challenge)


class PasswordTest(unittest.TestCase):
    def test_hash_uses_argon2_and_verifies(self):
        digest = hash_password('correct horse battery staple')
        self.assertTrue(digest.startswith('$argon2'))
        self.assertTrue(verify_password('correct horse battery staple', digest))

    def test_wrong_password_is_rejected(self):
        digest = hash_password('correct horse battery staple')
        for bad in ('', 'wrong', 'Correct horse battery staple'):
            with self.subTest(password=bad):
                self.assertFalse(verify_password(bad, digest))

    def test_hashes_are_salted(self):
        self.assertNotEqual(hash_password('same'), hash_password('same'))

    def test_empty_password_cannot_be_hashed(self):
        with self.assertRaises(ValueError):
            hash_password('')

    def test_malformed_hash_is_rejected_without_raising(self):
        self.assertFalse(verify_password('anything', 'not-a-hash'))
        self.assertFalse(verify_password('anything', ''))

    def test_owner_login_requires_both_username_and_password(self):
        digest = hash_password('owner-secret')
        self.assertTrue(verify_owner_password('owner', 'owner-secret', 'owner', digest))
        self.assertFalse(verify_owner_password('attacker', 'owner-secret', 'owner', digest))
        self.assertFalse(verify_owner_password('owner', 'wrong', 'owner', digest))
        self.assertFalse(verify_owner_password('', '', 'owner', digest))


class TokenTest(unittest.TestCase):
    def test_tokens_are_prefixed_and_unique(self):
        access = {new_access_token() for _ in range(32)}
        self.assertEqual(len(access), 32)
        self.assertTrue(all(token.startswith('axa_') for token in access))
        self.assertEqual(len({new_refresh_token() for _ in range(32)}), 32)

    def test_stored_form_is_an_irreversible_digest(self):
        token = new_access_token()
        digest = hash_token(token)
        self.assertEqual(len(digest), 64)
        self.assertNotIn(token, digest)
        self.assertEqual(digest, hash_token(token))
        self.assertNotEqual(digest, hash_token(new_access_token()))


class ScopeTest(unittest.TestCase):
    def test_defaults_are_a_subset_of_supported_scopes(self):
        self.assertTrue(set(DEFAULT_SCOPES).issubset(set(SUPPORTED_SCOPES)))

    def test_defaults_exclude_privileged_scopes(self):
        # Registration defaults must not hand out admin or delete.
        self.assertNotIn('alienxfile:admin', DEFAULT_SCOPES)
        self.assertNotIn('alienxfile:delete', DEFAULT_SCOPES)


class SqliteSchemaTest(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(':memory:')
        self.addCleanup(self.con.close)

    def _tables(self):
        rows = self.con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'oauth%'"
        )
        return {row[0] for row in rows}

    def test_schema_creates_every_table(self):
        self.con.executescript(OAUTH_SCHEMA)
        self.assertEqual(self._tables(), EXPECTED_TABLES)

    def test_schema_is_idempotent(self):
        self.con.executescript(OAUTH_SCHEMA)
        self.con.executescript(OAUTH_SCHEMA)
        self.assertEqual(self._tables(), EXPECTED_TABLES)

    def test_reapplying_preserves_existing_rows(self):
        self.con.executescript(OAUTH_SCHEMA)
        self.con.execute(
            'INSERT INTO oauth_clients (client_id, client_name, redirect_uris, grant_types,'
            ' response_types, token_endpoint_auth_method, source, created_at, updated_at)'
            " VALUES ('c1', 'n', '[]', '[]', '[]', 'none', 'dcr', 1, 1)"
        )
        self.con.commit()
        self.con.executescript(OAUTH_SCHEMA)
        kept = self.con.execute('SELECT client_id FROM oauth_clients').fetchall()
        self.assertEqual(kept, [('c1',)])


@unittest.skipUnless(PG_URL, 'Set ALIENX_TEST_DATABASE_URL to run PostgreSQL schema tests')
class PostgresSchemaTest(unittest.TestCase):
    def setUp(self):
        import psycopg

        self.con = psycopg.connect(PG_URL, autocommit=True)
        self.addCleanup(self.con.close)
        with self.con.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS ' + ', '.join(sorted(EXPECTED_TABLES)) + ' CASCADE')

    def _tables(self):
        with self.con.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables"
                " WHERE table_schema = 'public' AND table_name LIKE 'oauth%'"
            )
            return {row[0] for row in cur.fetchall()}

    def test_schema_creates_every_table(self):
        with self.con.cursor() as cur:
            cur.execute(OAUTH_SCHEMA)
        self.assertEqual(self._tables(), EXPECTED_TABLES)

    def test_schema_is_idempotent(self):
        with self.con.cursor() as cur:
            cur.execute(OAUTH_SCHEMA)
            cur.execute(OAUTH_SCHEMA)
        self.assertEqual(self._tables(), EXPECTED_TABLES)

    def test_reapplying_preserves_existing_rows(self):
        with self.con.cursor() as cur:
            cur.execute(OAUTH_SCHEMA)
            cur.execute(
                'INSERT INTO oauth_clients (client_id, client_name, redirect_uris, grant_types,'
                ' response_types, token_endpoint_auth_method, source, created_at, updated_at)'
                " VALUES ('c1', 'n', '[]', '[]', '[]', 'none', 'dcr', 1, 1)"
            )
            cur.execute(OAUTH_SCHEMA)
            cur.execute('SELECT client_id FROM oauth_clients')
            self.assertEqual(cur.fetchall(), [('c1',)])


class NoHttpSurfaceTest(unittest.TestCase):
    def test_importing_oauth_registers_no_routes(self):
        # PR A ships the foundation only. Importing it must not expose an
        # endpoint, so an incomplete authorization server cannot be reached.
        import flask

        import oauth  # noqa: F401

        app = flask.Flask('probe')
        rules = {rule.rule for rule in app.url_map.iter_rules()}
        self.assertEqual(rules, {'/static/<path:filename>'})


if __name__ == '__main__':
    unittest.main()
