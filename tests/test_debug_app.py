"""Flask smoke tests for the debug branch.

The database is stubbed and the upstream Garena flow is replaced with a
fake, so no real credentials or network calls are involved. What is
verified: default responses are unchanged, ?debug=1 attaches an ordered
trace, and secrets never appear inside that trace.
"""

import json
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ["VALID_API_KEY"] = "test-master-key"
os.environ["ADMIN_KEY"] = "test-admin-key"
os.environ["DATABASE_URL"] = "postgresql://fake.invalid/db"
os.environ["DEBUG_TRACE"] = "1"
os.environ.pop("CONFIG_URL", None)


class _FakeCursor:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args, **kwargs):
        pass

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    rowcount = 0


class _FakeConnection:
    def cursor(self):
        return _FakeCursor()

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


_fake_psycopg2 = types.ModuleType("psycopg2")
_fake_psycopg2.connect = lambda *a, **k: _FakeConnection()
_fake_psycopg2.extensions = types.SimpleNamespace(connection=_FakeConnection)
sys.modules.setdefault("psycopg2", _fake_psycopg2)

import app as app_module  # noqa: E402

FAKE_RESULT = {
    "accountId": "1234567897",
    "name": "PlayerName",
    "agoraEnvironment": None,
    "ipRegion": "PK",
    "lockRegion": "PK",
    "notiRegion": "PK",
    "serverUrl": "https://clientbp.example.test",
    "accessToken": "fake-access-token",
    "token": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.fakesignature",
    "region": "PK",
    "status": "N/A",
    "uid": "42424242",
}


async def _fake_generate(uid, secret_value):
    app_module.dt.trace("upstream.request", name="guest_token_grant", uid=uid)
    app_module.dt.trace("upstream.response", name="guest_token_grant", status=200)
    return dict(FAKE_RESULT)


class DebugAppTests(unittest.TestCase):
    def setUp(self):
        self.client = app_module.app.test_client()
        self._original_generate = app_module.generate_from_credentials
        app_module.generate_from_credentials = _fake_generate
        app_module._CACHE.clear()

    def tearDown(self):
        app_module.generate_from_credentials = self._original_generate
        app_module._CACHE.clear()

    def test_default_response_shape_unchanged(self):
        response = self.client.get(
            "/v1/auth/test-master-key?uid=42424242&password=hunter2-password"
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertNotIn("_debug", payload)
        self.assertEqual(payload, FAKE_RESULT)

    def test_debug_param_attaches_ordered_secret_free_trace(self):
        response = self.client.get(
            "/v1/auth/test-master-key"
            "?uid=42424242&password=hunter2-password&debug=1"
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertIn("_debug", payload)
        events = payload["_debug"]["events"]
        names = [e["event"] for e in events]
        self.assertEqual(names[0], "request.incoming")
        self.assertEqual(names[-1], "request.outgoing")
        for expected in (
            "auth.validate_result",
            "route.auth.params",
            "cache.miss",
            "upstream.request",
            "upstream.response",
            "route.auth.success",
        ):
            self.assertIn(expected, names)
        self.assertEqual(
            [e["step"] for e in events], list(range(1, len(events) + 1))
        )
        rendered = json.dumps(payload["_debug"])
        for secret in (
            "hunter2-password",
            "test-master-key",
            "fake-access-token",
            FAKE_RESULT["token"],
        ):
            self.assertNotIn(secret, rendered)
        # The apikey in the URL path is masked too.
        incoming = events[0]
        self.assertIn("<redacted>", incoming["path"])

    def test_debug_header_and_cache_hit_trace(self):
        url = "/v1/auth/test-master-key?uid=42424242&password=hunter2-password"
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.get(url, headers={"X-Debug-Trace": "1"})
        names = [e["event"] for e in response.get_json()["_debug"]["events"]]
        self.assertIn("cache.hit", names)
        self.assertIn("token_response.cache_hit", names)

    def test_invalid_key_trace_shows_outcome_without_key(self):
        response = self.client.get(
            "/v1/auth/wrong-key-value?uid=1&password=x&debug=1"
        )
        self.assertEqual(response.status_code, 401)
        payload = response.get_json()
        names = [e["event"] for e in payload["_debug"]["events"]]
        self.assertIn("auth.validate_result", names)
        self.assertIn("route.auth.rejected", names)
        self.assertNotIn("wrong-key-value", json.dumps(payload["_debug"]))

    def test_missing_params_and_admin_rejection_are_traced(self):
        response = self.client.get("/v1/auth/test-master-key?debug=1")
        self.assertEqual(response.status_code, 400)
        names = [e["event"] for e in response.get_json()["_debug"]["events"]]
        self.assertIn("route.auth.validation_failed", names)

        response = self.client.post(
            "/v1/admin/list-keys?debug=1",
            headers={"X-Admin-Key": "wrong-admin-value"},
        )
        self.assertEqual(response.status_code, 401)
        payload = response.get_json()
        names = [e["event"] for e in payload["_debug"]["events"]]
        self.assertIn("admin.authorized_check", names)
        self.assertIn("admin.rejected", names)
        self.assertNotIn("wrong-admin-value", json.dumps(payload["_debug"]))


if __name__ == "__main__":
    unittest.main()
