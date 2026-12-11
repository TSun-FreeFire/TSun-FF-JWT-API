"""Unit tests for debug_trace redaction and event capture (stdlib only)."""

import asyncio
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import debug_trace as dt

FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart"
SECRETS = [
    "hunter2-password",
    "master-api-key-value",
    "access-token-value",
    FAKE_JWT,
    "admin-key-value",
    "client-secret-value",
]


class RedactionTests(unittest.TestCase):
    def test_nested_secrets_are_fingerprinted(self):
        payload = {
            "uid": "12345678",
            "password": SECRETS[0],
            "accessToken": SECRETS[2],
            "token": FAKE_JWT,
            "headers": {
                "Authorization": f"Bearer {FAKE_JWT}",
                "X-API-Key": SECRETS[1],
                "X-Admin-Key": SECRETS[4],
                "User-Agent": "test-agent",
            },
            "form": {"client_secret": SECRETS[5], "client_id": "100067"},
            "new_key": "saeed_newkeyvalue",
            "region": "PK",
        }
        rendered = json.dumps(dt.redact(payload))
        for secret in SECRETS + ["saeed_newkeyvalue"]:
            self.assertNotIn(secret, rendered)
        # Non-secret context stays visible.
        self.assertIn("12345678", rendered)
        self.assertIn("test-agent", rendered)
        self.assertIn("PK", rendered)
        self.assertIn('"redacted": true', rendered)

    def test_scrub_text_removes_bearer_jwt_and_query_secrets(self):
        text = (
            f"GET https://example.test/inspect?app_id=100067&token={SECRETS[2]} "
            f"failed with Bearer {FAKE_JWT} and password={SECRETS[0]}"
        )
        scrubbed = dt.scrub_text(text)
        for secret in SECRETS:
            self.assertNotIn(secret, scrubbed)
        self.assertIn("app_id=100067", scrubbed)

    def test_summarize_url_redacts_secret_params_only(self):
        url = dt.summarize_url(
            f"https://example.test/inspect?app_id=100067&token={SECRETS[2]}&uid=42"
        )
        self.assertNotIn(SECRETS[2], url)
        self.assertIn("app_id=100067", url)
        self.assertIn("uid=42", url)

    def test_summarize_body_json_and_binary(self):
        body = json.dumps({"access_token": SECRETS[2], "open_id": "oid-1"}).encode()
        summary = dt.summarize_body(body, "application/json")
        self.assertNotIn(SECRETS[2], json.dumps(summary))
        self.assertNotIn("oid-1", json.dumps(summary))
        self.assertTrue(summary["json"]["open_id"]["redacted"])

        binary = b"\x08\x01" + FAKE_JWT.encode()
        summary = dt.summarize_body(binary, "application/octet-stream")
        self.assertEqual(summary["bytes"], len(binary))
        self.assertNotIn(FAKE_JWT, json.dumps(summary))

    def test_url_fields_and_double_redaction(self):
        fields = {
            "token_grant_url": "https://example.test/oauth/guest/token/grant",
            "body": dt.summarize_body(
                json.dumps({"access_token": SECRETS[2]}).encode(),
                "application/json",
            ),
        }
        once = dt.redact(fields)
        twice = dt.redact(once)
        self.assertEqual(once, twice)
        self.assertEqual(
            once["token_grant_url"],
            "https://example.test/oauth/guest/token/grant",
        )
        fp = once["body"]["json"]["access_token"]
        self.assertEqual(fp["len"], len(SECRETS[2]))

    def test_fingerprint_presence_and_length(self):
        self.assertFalse(dt.fingerprint(None)["present"])
        self.assertFalse(dt.fingerprint("")["present"])
        fp = dt.fingerprint(SECRETS[0])
        self.assertTrue(fp["present"])
        self.assertEqual(fp["len"], len(SECRETS[0]))
        self.assertNotIn(SECRETS[0], json.dumps(fp))


class TraceCaptureTests(unittest.TestCase):
    def tearDown(self):
        dt.clear()
        os.environ.pop("DEBUG_TRACE", None)

    def test_events_are_ordered_and_secret_free(self):
        dt.start(collect=True)
        with self.assertLogs("tsun.debug", level="INFO") as logs:
            dt.trace("request.incoming", method="GET", password=SECRETS[0])
            dt.trace("upstream.request", name="guest_token_grant", uid="42")
            dt.trace("request.outgoing", status=200)
        events = dt.events()
        self.assertEqual(
            [e["event"] for e in events],
            ["request.incoming", "upstream.request", "request.outgoing"],
        )
        self.assertEqual([e["step"] for e in events], [1, 2, 3])
        rendered = json.dumps(events) + "\n".join(logs.output)
        self.assertNotIn(SECRETS[0], rendered)
        self.assertIn("[DEBUG-TRACE]", rendered)

    def test_async_steps_are_captured_in_order(self):
        async def fake_upstream():
            dt.trace("upstream.request", name="major_login")
            await asyncio.sleep(0)
            dt.trace("upstream.response", name="major_login", status=200)
            return {"ok": True}

        dt.start(collect=True)
        dt.trace("generate.start", mode="credentials", uid="42")
        result = asyncio.run(fake_upstream())
        dt.trace("generate.done")
        self.assertTrue(result["ok"])
        self.assertEqual(
            [e["event"] for e in dt.events()],
            [
                "generate.start",
                "upstream.request",
                "upstream.response",
                "generate.done",
            ],
        )

    def test_debug_trace_env_toggle(self):
        os.environ["DEBUG_TRACE"] = "0"
        self.assertFalse(dt.enabled())
        dt.start(collect=True)
        dt.trace("should.not.appear")
        self.assertEqual(dt.events(), [])
        os.environ["DEBUG_TRACE"] = "1"
        self.assertTrue(dt.enabled())


if __name__ == "__main__":
    unittest.main()
