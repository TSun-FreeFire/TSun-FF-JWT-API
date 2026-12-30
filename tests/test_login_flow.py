"""Tests for the Garena login flow. No network or real credentials."""

import logging
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ.setdefault("VALID_API_KEY", "test-master-key")
os.environ.setdefault("ADMIN_KEY", "test-admin-key")
os.environ.setdefault("DATABASE_URL", "postgresql://test.invalid/test")
os.environ.pop("CONFIG_URL", None)

if "psycopg2" not in sys.modules:
    _fake_psycopg2 = types.ModuleType("psycopg2")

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

    _fake_psycopg2.connect = lambda *a, **k: _FakeConnection()
    _fake_psycopg2.extensions = types.SimpleNamespace(connection=_FakeConnection)
    sys.modules["psycopg2"] = _fake_psycopg2

import app as app_module  # noqa: E402
import enzoxtsun_pb2  # noqa: E402


def _parse_fields(data):
    fields = {}
    offset = 0
    while offset < len(data):
        tag, offset = _read_varint(data, offset)
        number, wire_type = tag >> 3, tag & 7
        if wire_type == 0:
            fields[number], offset = _read_varint(data, offset)
        elif wire_type == 2:
            length, offset = _read_varint(data, offset)
            raw = data[offset:offset + length]
            offset += length
            try:
                fields[number] = raw.decode("utf-8")
            except UnicodeDecodeError:
                fields[number] = raw
        else:
            break
    return fields


def _read_varint(data, offset):
    value = 0
    shift = 0
    while True:
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7


class PayloadTests(unittest.TestCase):
    def test_payload_fields(self):
        payload = app_module.build_login_request(
            "open-id-123", "access-token-456", "1.135.4", "2019121503", 4
        )
        fields = _parse_fields(payload)
        self.assertEqual(fields[4], "free fire")
        self.assertEqual(fields[7], "1.135.4")
        self.assertEqual(fields[22], "open-id-123")
        self.assertEqual(fields[29], "access-token-456")
        self.assertEqual(fields[70], 4)
        self.assertEqual(fields[83], "2019121503")
        self.assertEqual(fields[94], app_module.FIELD_94)
        self.assertEqual(fields[102].encode("utf-8"), app_module.FIELD_102)
        self.assertEqual(fields[108], app_module.FIELD_108)

    def test_platform_order_tries_preferred_first(self):
        self.assertEqual(app_module._platform_order(4), [4, 1, 2, 3, 5, 6, 7, 8, 9])
        self.assertEqual(app_module._platform_order(99)[0], 4)
        self.assertEqual(app_module._preferred_platform({"main_active_platform": 7}), 7)
        self.assertEqual(app_module._preferred_platform({}), 4)


class ResponseShapeTests(unittest.TestCase):
    def test_parse_major_login_response_with_prefix(self):
        message = enzoxtsun_pb2.MajorLoginRes()
        message.account_id = 1234567897
        message.region = "PK"
        message.token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature"
        message.url = "https://clientbp.example.test"
        content = b"\x00" * 64 + message.SerializeToString()
        result = app_module._parse_major_login_response(content)
        self.assertEqual(result["account_id"], "1234567897")
        self.assertEqual(result["region"], "PK")
        self.assertEqual(result["token"], message.token)
        self.assertEqual(result["location"], "https://clientbp.example.test")

    def test_normalized_response_keeps_old_json_shape(self):
        result = app_module._normalize_result(
            {
                "account_id": "1234567897",
                "name": "PlayerName",
                "region": "PK",
                "location": "https://clientbp.example.test",
                "token": "eyJ.example.token",
            },
            "access-token-456",
            "42424242",
        )
        self.assertEqual(
            list(result.keys()),
            [
                "accountId", "name", "agoraEnvironment", "ipRegion",
                "lockRegion", "notiRegion", "serverUrl", "accessToken",
                "token", "region", "status", "uid",
            ],
        )

    def test_routes_and_saeed_key_prefix(self):
        rules = {rule.rule for rule in app_module.app.url_map.iter_rules()}
        self.assertIn("/v1/auth/<string:apikey>", rules)
        source = open(app_module.__file__, encoding="utf-8").read()
        self.assertIn('"saeed_" + secrets.token_hex(12)', source)


class LogRedactionTests(unittest.TestCase):
    def test_werkzeug_url_password_and_key_are_redacted(self):
        record = logging.LogRecord(
            "werkzeug", logging.INFO, __file__, 1,
            '127.0.0.1 - - "GET /v1/auth/saeed_secretkey?uid=1&password=hunter2 HTTP/1.1" 200 -',
            (), None,
        )
        self.assertTrue(app_module._RedactLogFilter().filter(record))
        message = record.getMessage()
        self.assertNotIn("hunter2", message)
        self.assertNotIn("saeed_secretkey", message)
        self.assertIn("password=<redacted>", message)




class LoginUrlValidationTests(unittest.TestCase):
    def test_expected_https_hosts_accepted(self):
        for url in (
            "https://loginbp.ppmainecoonghj.com/",
            "https://clientbp.ggpolarbear.com",
            "https://client.ind.freefiremobile.com",
        ):
            self.assertEqual(
                app_module._validate_login_url(url), url.rstrip("/")
            )

    def test_unexpected_and_internal_hosts_rejected(self):
        for url in (
            "http://loginbp.ppmainecoonghj.com",
            "https://evil.example.com",
            "https://loginbp.ppmainecoonghj.com.evil.example.com",
            "https://127.0.0.1",
            "https://10.0.0.5",
            "https://192.168.1.1",
            "https://169.254.169.254",
            "https://localhost",
            "https://metadata.google.internal",
            "https://user:pass@loginbp.ppmainecoonghj.com",
        ):
            with self.assertRaises(app_module.UpstreamRequestError, msg=url):
                app_module._validate_login_url(url)

    def test_operator_override_skips_allowlist_but_not_safety(self):
        self.assertEqual(
            app_module._validate_login_url(
                "https://login.example.com", trusted_operator=True
            ),
            "https://login.example.com",
        )
        with self.assertRaises(app_module.UpstreamRequestError):
            app_module._validate_login_url(
                "https://127.0.0.1", trusted_operator=True
            )

    def test_tls_verification_and_redirects(self):
        source = open(app_module.__file__, encoding="utf-8").read()
        self.assertNotIn("verify=False", source)
        self.assertNotIn("disable_warnings", source)
        self.assertIn("allow_redirects=False", source)


    def test_protection_bypass_response_is_detected(self):
        # Issue #10 sample: 64-byte transport prefix + field-13 message.
        body = bytes(64) + bytes.fromhex(
            "6a1f08011091ef2418faa2bdd906221150726f74656374696f6e"
            "204279706173737a020801"
        )
        self.assertEqual(len(body), 101)
        error = app_module._protection_bypass_error(body)
        self.assertIsNotNone(error)
        self.assertEqual(error.remaining_seconds, 604049)
        self.assertEqual(error.started_at, 1798263162)
        self.assertIsNotNone(error.protection_until)

    def test_oversized_protection_timer_does_not_overflow(self):
        error = app_module.ProtectionBypassError(2**64 - 1, None)
        self.assertIsNone(error.protection_until)

    def test_large_response_is_not_scanned_for_protection(self):
        body = bytes(64) + b"Protection Bypass" + bytes(4096)
        self.assertIsNone(app_module._protection_bypass_error(body))

    def test_normal_response_is_not_protection_bypass(self):
        self.assertIsNone(app_module._protection_bypass_error(b""))
        self.assertIsNone(app_module._protection_bypass_error(bytes(64) + b"\x08\x01"))


    def test_partial_major_login_info(self):
        message = enzoxtsun_pb2.MajorLoginRes()
        message.account_id = 19432709708
        message.region = "IND"
        body = bytes(64) + message.SerializeToString()
        self.assertEqual(
            app_module._partial_major_login_info(body),
            ("19432709708", "IND"),
        )

    def test_failed_token_response_banned(self):
        import asyncio

        class FakeResponse:
            status_code = 200

            def json(self):
                return {
                    "nickname": "arpit", "AccountLevel": 2, "region": "IND",
                    "status": "BANNED", "is_banned": True,
                }

        async def fake_request(method, url, **kwargs):
            self.assertEqual(kwargs["params"], {"uid": "19432709708"})
            return FakeResponse()

        original = app_module._request
        app_module._request = fake_request
        try:
            result = asyncio.run(app_module._failed_token_response(
                app_module.InvalidMajorLoginResponse(
                    "no token", account_id="19432709708", region="IND"
                )
            ))
        finally:
            app_module._request = original
        self.assertEqual(result, {
            "success": False, "account_id": "19432709708",
            "nickname": "arpit", "region": "IND", "level": 2,
            "token": None, "decoded": {},
            "note": "Token generation failed — account banned",
        })

    def test_failed_token_response_keeps_protection_timer(self):
        import asyncio
        result = asyncio.run(app_module._failed_token_response(
            app_module.ProtectionBypassError(604049, None)
        ))
        self.assertEqual(result["protection_remaining_seconds"], 604049)
        self.assertIsNotNone(result["protection_until"])

    def test_failed_token_response_uses_remembered_account(self):
        import asyncio

        class FakeResponse:
            status_code = 200

            def json(self):
                return {"nickname": "arpit", "AccountLevel": 2,
                        "region": "IND", "status": "BANNED", "is_banned": True}

        async def fake_request(method, url, **kwargs):
            return FakeResponse()

        original_request = app_module._request
        original_lookup = app_module._lookup_account
        app_module._request = fake_request
        app_module._lookup_account = lambda uid: {
            "account_id": "19432709708", "nickname": "arpit", "region": "IND",
        }
        try:
            result = asyncio.run(app_module._failed_token_response(
                app_module.ProtectionBypassError(None, None), "8568955200"
            ))
        finally:
            app_module._request = original_request
            app_module._lookup_account = original_lookup
        self.assertEqual(result["account_id"], "19432709708")
        self.assertEqual(result["nickname"], "arpit")
        self.assertEqual(result["level"], 2)
        self.assertIn("account banned", result["note"])

    def test_failed_token_response_platform_rejected(self):
        import asyncio
        result = asyncio.run(app_module._failed_token_response(
            app_module.InvalidMajorLoginResponse("no token")
        ))
        self.assertFalse(result["success"])
        self.assertIsNone(result["token"])
        self.assertEqual(
            result["note"], "Token generation failed — platform rejected"
        )


if __name__ == "__main__":
    unittest.main()
