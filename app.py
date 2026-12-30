import asyncio
import base64
import copy
import hashlib
import ipaddress
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from collections.abc import Awaitable
from typing import Any, TypeVar
from urllib.parse import urlparse

import requests
import psycopg2
from Crypto.Cipher import AES
from flask import Flask, jsonify, render_template, request
from google.protobuf.message import DecodeError
from dotenv import load_dotenv

import enzoxtsun_pb2

load_dotenv()
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))


class _RedactLogFilter(logging.Filter):
    """Keep guest passwords and API keys out of server logs.

    Werkzeug logs the full request URL, query string included, so without
    this every login writes the guest password to the console/log file.
    """

    _patterns = (
        (re.compile(r"(?i)\b(password|access_token|apikey|api_key|admin_key)=[^&\s\"']+"), r"\1=<redacted>"),
        (re.compile(r"(/v1/auth/)[^?\s\"']+"), r"\1<redacted>"),
    )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = message
        for pattern, replacement in self._patterns:
            redacted = pattern.sub(replacement, redacted)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


for _logger_name in ("werkzeug", "app"):
    logging.getLogger(_logger_name).addFilter(_RedactLogFilter())
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_RedactLogFilter())


class UpstreamTimeoutError(RuntimeError):
    pass


class UpstreamRequestError(RuntimeError):
    pass


class InvalidMajorLoginResponse(RuntimeError):
    def __init__(self, message: str = "", account_id: str | None = None,
                 region: str | None = None):
        super().__init__(message)
        self.account_id = account_id
        self.region = region


class ProtectionBypassError(InvalidMajorLoginResponse):
    """Garena put this account in a timed protection-bypass period.

    MajorLogin answers HTTP 200 with a small field-13 message instead of a
    JWT. Retrying other platforms cannot change it; the account has to wait
    out the timer (about 7 days for fresh VM/emulator-created guests).
    """

    def __init__(self, remaining_seconds: int | None, started_at: int | None,
                 account_id: str | None = None, region: str | None = None):
        super().__init__("Account is under Garena protection bypass period",
                         account_id=account_id, region=region)
        self.remaining_seconds = remaining_seconds
        self.started_at = started_at

    @property
    def protection_until(self) -> str | None:
        # Upstream value is untrusted; an oversized timer must not turn the
        # intended 403 into an OverflowError 500.
        if self.remaining_seconds is None or not 0 <= self.remaining_seconds <= 315576000:
            return None
        try:
            until = datetime.now(timezone.utc) + timedelta(seconds=self.remaining_seconds)
        except OverflowError:
            return None
        return until.isoformat()


# === Configuration ===
# Upstream protocol values from the verified working login flow.
# The public API stays Saeed's: same routes, saeed_ API keys, and the old
# JSON response shape. Only the Garena login flow underneath changed.
MAIN_KEY = base64.b64decode(
    os.environ.get("MAIN_KEY_B64", "ND4hP0RNRio0VSs6VCQuNA==")
)
MAIN_IV = base64.b64decode(
    os.environ.get("MAIN_IV_B64", "dHJ1MSplTiF0SUMuYn1qfg==")
)
USERAGENT = os.environ.get(
    "USERAGENT",
    "UnityPlayer/2018.4.12f1 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)",
)
BOOTSTRAP_VERSION = os.environ.get("BOOTSTRAP_VERSION", "1.135.4")
BOOTSTRAP_RELEASE = os.environ.get("BOOTSTRAP_RELEASE", "OB56")
FALLBACK_VERSION_CODE = os.environ.get("FALLBACK_VERSION_CODE", "2019121503")
VERSION_INFO_URL = os.environ.get(
    "VERSION_INFO_URL", "https://version.ggwhitehawk.com/live/ver.php"
)
# The version response chooses the MajorLogin host, so it is only trusted
# for known Garena login domains. Override with a comma-separated list of
# host suffixes if Garena moves login to a new domain.
ALLOWED_LOGIN_HOST_SUFFIXES = tuple(
    suffix.strip().lower()
    if suffix.strip().startswith(".")
    else "." + suffix.strip().lower()
    for suffix in os.environ.get(
        "ALLOWED_LOGIN_HOST_SUFFIXES",
        ".ppmainecoonghj.com,.ggpolarbear.com,.freefiremobile.com",
    ).split(",")
    if suffix.strip()
)
# Optional path to a CA bundle for upstream TLS. Verification stays on;
# this only changes which CA is trusted, never disables it.
UPSTREAM_CA_BUNDLE = os.environ.get("UPSTREAM_CA_BUNDLE") or None
# Optional explicit overrides. When unset, the live version endpoint decides
# the release version and MajorLogin server at request time.
RELEASEVERSION = os.environ.get("RELEASEVERSION") or None
MAJOR_LOGIN_URL = (os.environ.get("MAJOR_LOGIN_URL") or "").rstrip("/") or None
TOKEN_GRANT_URL = os.environ.get(
    "TOKEN_GRANT_URL",
    "https://100067.connect.garena.com/api/v2/oauth/guest/token:grant",
)
TOKEN_INSPECT_URL = os.environ.get(
    "TOKEN_INSPECT_URL", "https://100067.connect.garena.com/oauth/token/inspect"
)
CONFIG_URL = os.environ.get("CONFIG_URL")
REQUEST_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "30"))
PLATFORM_FIELD = 70
FIELD_94 = (
    "KqsHTwiTohVhL9t8dpkxEb+jnDYS4XLx3F617IpTZGMdiHOry35g2vDq4qeKEYV2tvoXWzkaKK46"
    "MPd0Zxrs7OgDN9vPvi4c64TQffvaCBIFBMOH"
)
FIELD_102 = bytes.fromhex("4001164e020d0b5364")
FIELD_108 = bytes.fromhex(
    "47475245010101006b020000966fe669f7b53b3a128690a879e4888138ef11480103b4902e4200ad68fba25ce117cc06f1715112325b0f0c53657c1ad2a7e37e35a95df28b709e091343dbb55e132ce3f387c2d9e5becfe6cbdfc8a4c30450fbca3b80c87b53e999dd3534be12ac811ee8c043a262f2c64c7a461cea083d9415d392eeeddeeeeac4735834db3459d2551f771d4752d8dc1b28cef9b9702b4191ec3619091dfb1b54ac47af3915d7afeaf9f45e33a878e846502f5aaefd2ba5faa44958df675130fa55902901f009cc4dc0fe067ddf88b71c5490ff5d0243c7ffdf3dd224f1902ca718bbd36d32c082e6127ebe9f054cad8a372fdc50d6dd464ba3e441f2628a3a7507428c2a32626699e1ba790958e0720ac708cc9e00b1c52ded33c87cf8909eec19a07c8623b826a575d5e19381f794d7a15c103ffc26be796eadf06734a9adb819a6d9204785fa4fd0dc71750a623e17adcf737aaff94f5622874c617520df8fde6ccc74403a5b75b492bbad087615a1e51ba34807227a74f39ebe6adf526d92dee15af15dc11953b6ee66ef8d37a9850a3e1dbdca9992ace8d7695af15c178702627436e25b9433dbee11d4cdd33e3edf54c41eca69a27164289238239797fc1434dc6f74ea31af405276b06027e3b5579208553881d7c24afc118ce32d487c9c7daf1a0b00088d96cffb558e6b6833e1f9c2045f036d99ca8343db484d00beb5bf0ad49f9a4943df914d56c55783455470a6d062c98ce8fe18104d2c93ac15d51a436102f3a08358bdcd9ec9efad6fd9ee894249d6645d920a33da8f601587c713b259e534ae9d58440a7db42ac0a45997dd81273a5559a4288aade781a4fca201d569603949b6c633e6ee6b09b0b3895ca76a705695f299e6a41757897c55cf4b5f84c3eed8a0d6dc3e9aea426ec1c75a5c7a916ab6"
)
T = TypeVar("T")
CACHE_TTL = int(os.environ.get("TOKEN_CACHE_TTL", "25200"))
CACHE_ENABLED = os.environ.get("TOKEN_CACHE_ENABLED", "1").lower() not in {
    "0",
    "false",
    "no",
}


def _validate_login_url(url: str, *, trusted_operator: bool = False) -> str:
    """Only send login data/tokens to expected public HTTPS login hosts.

    The MajorLogin host comes from the remote version response, so an
    unrestricted value could point credentials at internal addresses.
    Operator-set overrides (env/remote config) skip the domain allowlist
    but must still be public HTTPS.
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise UpstreamRequestError(f"Refusing non-HTTPS login URL: {url!r}")
    if host == "localhost" or host.endswith(".local"):
        raise UpstreamRequestError(f"Refusing local login host: {host}")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise UpstreamRequestError(f"Refusing non-public login host: {host}")
    if not trusted_operator and not any(
        host == suffix[1:] or host.endswith(suffix)
        for suffix in ALLOWED_LOGIN_HOST_SUFFIXES
    ):
        raise UpstreamRequestError(f"Refusing unexpected login host: {host}")
    return url.rstrip("/")


class _UpstreamResponse:
    def __init__(self, response: "requests.Response") -> None:
        self.status_code = response.status_code
        self.headers = dict(response.headers)
        self.content = response.content
        self._response = response

    def json(self) -> Any:
        return self._response.json()


def _request_sync(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    data: bytes | None = None,
    timeout: float = REQUEST_TIMEOUT,
) -> _UpstreamResponse:
    last_error: Exception | None = None
    for attempt in (1, 2):
        try:
            response = requests.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                data=data,
                verify=UPSTREAM_CA_BUNDLE or True,
                allow_redirects=False,
                timeout=timeout,
            )
            return _UpstreamResponse(response)
        except requests.Timeout as exc:
            raise UpstreamTimeoutError from exc
        except requests.ConnectionError as exc:
            last_error = exc
            if attempt == 1:
                time.sleep(1)
                continue
        except requests.RequestException as exc:
            raise UpstreamRequestError(str(exc)) from exc
    raise UpstreamRequestError(
        f"Could not connect to upstream: {last_error}"
    ) from last_error


async def _request(method: str, url: str, **kwargs: Any) -> _UpstreamResponse:
    return await asyncio.to_thread(_request_sync, method, url, **kwargs)


def _load_remote_config() -> None:
    """Apply optional remote runtime overrides without hiding local defaults."""
    global RELEASEVERSION, MAJOR_LOGIN_URL
    if not CONFIG_URL:
        return
    try:
        response = _request_sync("GET", CONFIG_URL, timeout=10.0)
        if response.status_code != 200:
            raise UpstreamRequestError(f"HTTP {response.status_code}")
        config = response.json()
    except (UpstreamTimeoutError, UpstreamRequestError, ValueError) as exc:
        raise RuntimeError("Failed to load runtime configuration") from exc
    if not isinstance(config, dict):
        return

    release_version = config.get("RELEASEVERSION")
    if isinstance(release_version, str):
        RELEASEVERSION = release_version
    major_login_url = config.get("MAJOR_LOGIN_URL")
    if isinstance(major_login_url, str):
        MAJOR_LOGIN_URL = major_login_url.rstrip("/")


_load_remote_config()

VALID_API_KEY = os.environ.get("VALID_API_KEY")
ADMIN_KEY = os.environ.get("ADMIN_KEY")
DATABASE_URL = os.environ.get("DATABASE_URL")
if not VALID_API_KEY or not ADMIN_KEY or not DATABASE_URL:
    missing = [
        name
        for name, value in (
            ("VALID_API_KEY", VALID_API_KEY),
            ("ADMIN_KEY", ADMIN_KEY),
            ("DATABASE_URL", DATABASE_URL),
        )
        if not value
    ]
    raise RuntimeError(f"Missing required environment variable(s): {', '.join(missing)}")


# === Cache ===

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()


def _cache_key(kind: str, *values: str) -> str:
    digest = hashlib.sha256("\0".join(values).encode("utf-8")).hexdigest()
    return f"{kind}:{digest}"


def _cache_get(key: str) -> dict[str, Any] | None:
    if not CACHE_ENABLED or CACHE_TTL <= 0:
        return None
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if not entry:
            return None
        expires_at, value = entry
        if expires_at <= time.monotonic():
            _CACHE.pop(key, None)
            return None
        return copy.deepcopy(value)


def _cache_set(key: str, value: dict[str, Any]) -> None:
    if not CACHE_ENABLED or CACHE_TTL <= 0:
        return
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic() + CACHE_TTL, copy.deepcopy(value))


# === Database and API-key validation ===


def get_db_connection() -> psycopg2.extensions.connection:
    return psycopg2.connect(DATABASE_URL)


def _initialize_database() -> None:
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS api_keys (
                    key VARCHAR(255) PRIMARY KEY,
                    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                    status VARCHAR(50) DEFAULT 'active'
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS account_map (
                    guest_uid TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    nickname TEXT,
                    region TEXT,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
        conn.commit()
    finally:
        conn.close()


try:
    _initialize_database()
except Exception as exc:
    raise RuntimeError("Failed to initialize the API-key database") from exc


def validate_api_key(apikey: str | None) -> tuple[dict[str, str] | None, int | None]:
    if not apikey:
        return {"error": "API key required."}, 401
    if apikey == VALID_API_KEY:
        return None, None

    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT expires_at, status FROM api_keys WHERE key = %s", (apikey,)
                )
                row = cur.fetchone()
        finally:
            conn.close()
    except Exception:
        app.logger.error("Database verification failed")
        return {"error": "Database verification failed."}, 500

    if not row:
        return {"error": "Invalid API key."}, 401
    expires_at, status = row
    if status != "active" or datetime.now(timezone.utc) > expires_at:
        return {"error": "API key has expired or is invalid."}, 401
    return None, None


def _require_header_api_key() -> tuple[Any, int] | None:
    error, status = validate_api_key(request.headers.get("X-API-Key"))
    if error is not None:
        return jsonify(error), status or 500
    return None


# === Garena login protocol ===


def pad(data: bytes) -> bytes:
    pad_len = AES.block_size - len(data) % AES.block_size
    return data + bytes([pad_len] * pad_len)


def aes_encrypt(data: bytes) -> bytes:
    cipher = AES.new(MAIN_KEY, AES.MODE_CBC, MAIN_IV)
    padded = pad(data)
    encrypted = cipher.encrypt(padded)
    return encrypted


def _wire_varint(value: int) -> bytes:
    out = bytearray()
    while value > 127:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _wire_field(field_number: int, value: Any) -> bytes:
    if isinstance(value, bool):
        value = 1 if value else 0
    if isinstance(value, int):
        return _wire_varint((field_number << 3) | 0) + _wire_varint(value)
    raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    return _wire_varint((field_number << 3) | 2) + _wire_varint(len(raw)) + raw


def build_login_request(
    open_id: str,
    access_token: str,
    client_version: str,
    client_version_code: str,
    platform: int,
) -> bytes:
    fields: dict[int, Any] = {
        3: time.strftime("%Y-%m-%d %H:%M:%S"),
        4: "free fire",
        5: 1,
        7: client_version,
        8: "Android OS 13 / API-33 (TP1A.220624.014_MOD1/eng.compil.20241021.172233)",
        9: "Handheld",
        10: "45412",
        11: "WIFI",
        12: 1280,
        13: 720,
        14: "360",
        15: "ARM64 FP ASIMD AES | 2256 | 8",
        16: 5459,
        17: "Mali-G610",
        18: "OpenGL ES 3.2 v1.g18p0-01eac0.cd571ae59e7ea544df5464df2f921592",
        19: "Google|dcb19845-ccc2-461c-b25d-3649968b6e56",
        20: "162.128.225.202",
        21: "en",
        22: open_id,
        23: "4",
        24: "Handheld",
        25: "vivo V2238",
        26: "SG",
        29: access_token,
        30: 1,
        41: "45412",
        42: "WIFI",
        57: "1ac4b80ecf0478a44203bf8fac6120f5",
        60: 28294,
        61: 23330,
        62: 2268,
        64: 23458,
        65: 28294,
        66: 23458,
        67: 28294,
        PLATFORM_FIELD: platform,
        73: 1,
        74: "/data/app/~~WdrRGrSpLpM8bAOBWGlNbA==/com.dts.freefireth-6xEWJNa-_NAixi-6sdVZ4Q==/lib/arm64",
        76: 1,
        77: "5c88d87289ac28a96ef28de08b51e00c|/data/app/~~WdrRGrSpLpM8bAOBWGlNbA==/com.dts.freefireth-6xEWJNa-_NAixi-6sdVZ4Q==/base.apk",
        78: 6,
        79: 2,
        81: "64",
        83: client_version_code,
        85: 3,
        86: "OpenGLES2",
        87: 8191,
        88: 4,
        92: 10247,
        93: "3rd_party",
        94: FIELD_94,
        95: 2000000,
        96: '{"cur_rate":[30,45,60],"support_etc2":false}',
        97: 1,
        98: 1,
        99: "4",
        100: "4",
        102: FIELD_102,
        104: 54817,
        105: 1,
        106: "https://dl.cdn.freefiremobile.com/live/ABHotUpdates/|https://dl-core.cdn.freefiremobile.com/live/ABHotUpdates/|6a424c8e961f5b2ca2bb70259b5a2685",
        107: "1.4ef81b4991eb0446",
        108: FIELD_108,
    }
    serialized = b"".join(_wire_field(number, value) for number, value in fields.items())
    return serialized


def _preferred_platform(data: dict[str, Any]) -> int:
    try:
        platform = int(data.get("main_active_platform") or data.get("platform") or 4)
    except (TypeError, ValueError):
        return 4
    return platform if 1 <= platform <= 9 else 4


def _platform_order(preferred_platform: int) -> list[int]:
    preferred = _preferred_platform({"platform": preferred_platform})
    return [preferred] + [p for p in range(1, 10) if p != preferred]


async def get_access_token(uid: str, password: str) -> dict[str, Any]:
    try:
        uid_value = int(uid)
    except (TypeError, ValueError) as exc:
        raise ValueError("uid must be a number") from exc
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "GarenaMSDK/4.0.19",
    }
    payload = {
        "client_id": 100067,
        "client_secret": os.environ.get(
            "CLIENT_SECRET",
            "2ee44819e9b4598845141067b281621874d0d5d7af9d8f7e00c1e54715b7d1e3",
        ),
        "client_type": 2,
        "password": password,
        "response_type": "token",
        "uid": uid_value,
    }
    response = await _request(
        "POST", TOKEN_GRANT_URL, json_body=payload, headers=headers
    )
    try:
        result = response.json()
    except ValueError as exc:
        raise UpstreamRequestError("Guest token grant returned non-JSON") from exc
    if response.status_code != 200 or not isinstance(result, dict) or result.get("code") != 0:
        if response.status_code >= 500:
            raise UpstreamRequestError("Guest token grant failed upstream")
        raise ValueError("Guest token grant failed")
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    access_token = data.get("access_token")
    open_id = data.get("open_id")
    if not isinstance(access_token, str) or not isinstance(open_id, str):
        raise ValueError("Guest token response was incomplete")
    return {
        "access_token": access_token,
        "open_id": open_id,
        "uid": str(data.get("uid", uid)),
        "platform": _preferred_platform(data),
    }


async def inspect_access_token(access_token: str) -> dict[str, Any]:
    response = await _request(
        "GET", TOKEN_INSPECT_URL, params={"token": access_token}
    )
    if response.status_code != 200:
        if response.status_code >= 500:
            raise UpstreamRequestError("Token inspect failed upstream")
        raise ValueError("Access token is invalid")
    try:
        result = response.json()
    except ValueError as exc:
        raise UpstreamRequestError("Token inspect returned non-JSON") from exc
    data = result.get("data", result) if isinstance(result, dict) else {}
    if not isinstance(data, dict):
        data = {}
    open_id = data.get("open_id")
    if not isinstance(open_id, str) or not open_id:
        raise ValueError("Access token is invalid")
    return {
        "access_token": access_token,
        "open_id": open_id,
        "uid": str(data.get("uid", "")),
        "platform": _preferred_platform(data),
    }


async def _fetch_version_info() -> dict[str, str]:
    params = {
        "version": BOOTSTRAP_VERSION,
        "lang": "en",
        "device": "android",
        "channel": "3rd_party",
        "appstore": "thirdparty",
        "region": "DEFAULT",
        "release_version": BOOTSTRAP_RELEASE,
        "whitelist_version": "1.8.1",
        "whitelist_sp_version": "1.0.0",
        "device_name": "vivo V2238",
        "device_CPU": "ARM64 FP ASIMD AES",
        "device_GPU": "Mali-G610",
        "device_mem": "5460",
    }
    headers = {
        "Host": "version.ggwhitehawk.com",
        "User-Agent": USERAGENT,
        "Accept": "*/*",
        "Accept-Encoding": "deflate, gzip",
        "X-GA-SV": str(int(time.time())),
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Unity-Version": "2018.4.12f1",
    }
    response = await _request(
        "GET", VERSION_INFO_URL, params=params, headers=headers
    )
    if response.status_code != 200:
        raise UpstreamRequestError(
            f"Version info failed with HTTP {response.status_code}"
        )
    try:
        info = response.json()
    except ValueError as exc:
        raise UpstreamRequestError("Version info returned non-JSON") from exc
    if not isinstance(info, dict):
        raise UpstreamRequestError("Version info response was invalid")
    raw_server_url = MAJOR_LOGIN_URL or str(info.get("server_url") or "")
    if not raw_server_url:
        raise UpstreamRequestError("Version info returned no server_url")
    server_url = _validate_login_url(
        raw_server_url, trusted_operator=bool(MAJOR_LOGIN_URL)
    )
    version = {
        "client_version": str(info.get("remote_version") or BOOTSTRAP_VERSION),
        "release_version": RELEASEVERSION
        or str(info.get("latest_release_version") or BOOTSTRAP_RELEASE),
        "client_version_code": str(
            info.get("client_version_code")
            or info.get("version_code")
            or FALLBACK_VERSION_CODE
        ),
        "server_url": server_url,
    }
    return version


def _extract_get_login_nickname(content: bytes) -> str | None:
    """Parse the known GetLoginDataRes.nickname field (protobuf field 4)."""
    for offset in range(min(128, len(content))):
        message = enzoxtsun_pb2.GetLoginDataRes()
        try:
            message.ParseFromString(content[offset:])
        except DecodeError:
            continue
        if message.nickname and len(message.nickname) <= 128:
            nickname = message.nickname.strip() or None
            return nickname
    return None


async def _fetch_login_data_nickname(
    encrypted_data: bytes,
    location: str | None,
    major_token: str | None,
    release_version: str,
) -> str | None:
    if location:
        try:
            location = _validate_login_url(location)
        except UpstreamRequestError:
            app.logger.warning("Refusing unexpected GetLoginData host")
            return None
    if not location or not major_token:
        return None
    headers = {
        "User-Agent": USERAGENT,
        "Connection": "Keep-Alive",
        "Accept-Encoding": "deflate, gzip",
        "Content-Type": "application/x-www-form-urlencoded",
        "X-GA-SV": str(int(time.time())),
        "X-Unity-Version": "2018.4.12f1",
        "X-GA": "v1 1",
        "ReleaseVersion": release_version,
        "Authorization": f"Bearer {major_token}",
    }
    try:
        response = await _request(
            "POST",
            f"{location.rstrip('/')}/GetLoginData",
            data=encrypted_data,
            headers=headers,
        )
        if response.status_code != 200:
            raise UpstreamRequestError(f"HTTP {response.status_code}")
        if not response.content:
            return None
        return _extract_get_login_nickname(response.content)
    except (UpstreamTimeoutError, UpstreamRequestError, InvalidMajorLoginResponse) as exc:
        app.logger.warning("GetLoginData nickname enrichment failed")
        return None


def _parse_major_login_response(content: bytes) -> dict[str, Any]:
    """Parse MajorLoginRes, tolerating known transport prefixes."""
    for offset in (64, 0, 8, 16, 32, 48, 56, 72, 80, 96, 112, 128):
        if offset >= len(content):
            continue
        message = enzoxtsun_pb2.MajorLoginRes()
        try:
            message.ParseFromString(content[offset:])
        except DecodeError:
            continue
        if not message.token.startswith("eyJ"):
            continue
        return {
            "account_id": str(message.account_id) if message.account_id else None,
            "region": message.region or "N/A",
            "token": message.token,
            "location": message.url or None,
            "server_time": message.server_time,
            "aes_ak": message.aes_ak,
            "iv_i": message.iv_i,
        }
    raise InvalidMajorLoginResponse


def _read_varint(content: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while pos < len(content):
        byte = content[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7
        if shift > 63:
            break
    raise ValueError("truncated varint")


def _wire_fields(content: bytes) -> dict[int, list[Any]]:
    fields: dict[int, list[Any]] = {}
    pos = 0
    while pos < len(content):
        tag, pos = _read_varint(content, pos)
        number, wire_type = tag >> 3, tag & 7
        if number == 0:
            raise ValueError("invalid field number")
        if wire_type == 0:
            value, pos = _read_varint(content, pos)
        elif wire_type == 2:
            length, pos = _read_varint(content, pos)
            value = content[pos:pos + length]
            if len(value) != length:
                raise ValueError("truncated field")
            pos += length
        elif wire_type == 1:
            value = content[pos:pos + 8]
            pos += 8
        elif wire_type == 5:
            value = content[pos:pos + 4]
            pos += 4
        else:
            raise ValueError("unsupported wire type")
        fields.setdefault(number, []).append(value)
    return fields


def _partial_major_login_info(content: bytes) -> tuple[str | None, str | None]:
    """Best-effort account_id/region from a tokenless MajorLogin body."""
    if len(content) > 8192:
        return None, None
    for offset in (64, 0, 8, 16, 32, 48, 56, 72, 80, 96, 112, 128):
        if offset >= len(content):
            continue
        try:
            top = _wire_fields(content[offset:])
        except ValueError:
            continue
        account_id = next(
            (str(v) for v in top.get(1, []) if isinstance(v, int) and v > 0), None
        )
        region = next(
            (v.decode("utf-8", "ignore") for v in top.get(2, [])
             if isinstance(v, bytes) and 1 < len(v) <= 8),
            None,
        )
        if account_id or region:
            return account_id, region or None
    return None, None


def _protection_bypass_error(content: bytes) -> ProtectionBypassError | None:
    """Detect the field-13 "Protection Bypass" MajorLogin response."""
    # Protection bodies are ~101 bytes; never scan large login replies.
    if len(content) > 2048 or b"Protection Bypass" not in content:
        return None
    for offset in (64, 0, 8, 16, 32, 48, 56, 72, 80, 96, 112, 128):
        if offset >= len(content):
            continue
        try:
            top = _wire_fields(content[offset:])
            for raw in top.get(13, []):
                if not isinstance(raw, bytes):
                    continue
                inner = _wire_fields(raw)
                labels = [v for v in inner.get(4, []) if isinstance(v, bytes)]
                if b"Protection Bypass" not in labels:
                    continue
                remaining = next(
                    (v for v in inner.get(2, []) if isinstance(v, int)), None
                )
                started = next(
                    (v for v in inner.get(3, []) if isinstance(v, int)), None
                )
                account_id, region = _partial_major_login_info(content)
                return ProtectionBypassError(remaining, started, account_id, region)
        except ValueError:
            continue
    return None


async def send_major_login(
    open_id: str, access_token: str, preferred_platform: int = 4
) -> dict[str, Any]:
    version = await _fetch_version_info()
    major_url = f"{version['server_url']}/MajorLogin"
    host = major_url.split("://", 1)[1].split("/", 1)[0]
    tried: list[dict[str, Any]] = []
    partial_account_id: str | None = None
    partial_region: str | None = None

    for platform in _platform_order(preferred_platform):
        encrypted_data = aes_encrypt(
            build_login_request(
                open_id,
                access_token,
                version["client_version"],
                version["client_version_code"],
                platform,
            )
        )
        headers = {
            "Host": host,
            "User-Agent": USERAGENT,
            "Accept": "*/*",
            "Accept-Encoding": "deflate, gzip",
            "X-GA-SV": str(int(time.time())),
            "Authorization": "Bearer",
            "X-GA": "v1 1",
            "ReleaseVersion": version["release_version"],
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Unity-Version": "2018.4.12f1",
            "Content-Length": str(len(encrypted_data)),
        }
        try:
            response = await _request(
                "POST", major_url, data=encrypted_data, headers=headers,
            )
        except UpstreamTimeoutError as exc:
            tried.append({"platform": platform, "status": 0, "error": "timeout"})
            continue
        except UpstreamRequestError as exc:
            tried.append({"platform": platform, "status": 0, "error": "request_error"})
            continue

        content = response.content
        tried.append(
            {"platform": platform, "status": response.status_code, "bytes": len(content)}
        )
        if response.status_code != 200 or not content:
            continue
        found_id, found_region = _partial_major_login_info(content)
        partial_account_id = partial_account_id or found_id
        partial_region = partial_region or found_region
        protection = _protection_bypass_error(content)
        if protection is not None:
            # Account-level timer: other platforms return the same body.
            raise protection
        try:
            result = _parse_major_login_response(content)
        except InvalidMajorLoginResponse:
            continue
        result["platform"] = platform
        nickname = await _fetch_login_data_nickname(
            encrypted_data,
            result.get("location") if isinstance(result.get("location"), str) else None,
            result.get("token") if isinstance(result.get("token"), str) else None,
            version["release_version"],
        )
        if nickname:
            result["name"] = nickname
        return result

    app.logger.warning("MajorLogin failed on every platform: %s", tried)
    raise InvalidMajorLoginResponse(
        "No platform returned a valid JWT",
        account_id=partial_account_id, region=partial_region,
    )


def _normalize_result(
    result: dict[str, Any], access_token: str, uid: str | None = None
) -> dict[str, Any]:
    token = result.get("token")
    account_id = result.get("account_id")
    name = result.get("name")
    if not isinstance(name, str) or not name.strip():
        name = f"Player_{account_id}" if account_id else None
    region = result.get("region", "N/A")
    return {
        "accountId": account_id,
        "name": name,
        "agoraEnvironment": result.get("agora_environment"),
        "ipRegion": result.get("ip_region", region),
        "lockRegion": result.get("lock_region", region),
        "notiRegion": result.get("noti_region", region),
        "serverUrl": result.get("location"),
        "accessToken": access_token,
        "token": token,
        "region": region,
        "status": result.get("status", "N/A"),
        "uid": uid,
    }


def _remember_account(guest_uid: str | None, account_id: str | None,
                      nickname: str | None, region: str | None) -> None:
    """Cache guest uid -> account_id so tokenless logins can still bancheck.

    Protection-bypass MajorLogin bodies carry no account_id at all, so the
    only way to name the account later is remembering it from a login that
    succeeded.
    """
    if not guest_uid or not account_id:
        return
    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO account_map (guest_uid, account_id, nickname, region)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (guest_uid) DO UPDATE SET
                        account_id = EXCLUDED.account_id,
                        nickname = EXCLUDED.nickname,
                        region = EXCLUDED.region,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (str(guest_uid), str(account_id), nickname, region),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        app.logger.warning("Account map save failed")


def _lookup_account(guest_uid: str | None) -> dict[str, Any]:
    if not guest_uid:
        return {}
    try:
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT account_id, nickname, region FROM account_map "
                    "WHERE guest_uid = %s",
                    (str(guest_uid),),
                )
                row = cur.fetchone()
        finally:
            conn.close()
    except Exception:
        app.logger.warning("Account map lookup failed")
        return {}
    if not row:
        return {}
    return {"account_id": row[0], "nickname": row[1], "region": row[2]}


BANCHECK_API_URL = os.environ.get(
    "BANCHECK_API_URL", "https://bancheck.tsunstudio.me/bancheck"
)


async def _failed_token_response(exc: InvalidMajorLoginResponse,
                                 guest_uid: str | None = None) -> dict[str, Any]:
    """Tokenless-login shape: bancheck decides banned vs platform rejected."""
    known = _lookup_account(guest_uid) if not exc.account_id else {}
    account_id = exc.account_id or known.get("account_id")
    nickname = known.get("nickname")
    level = None
    region = exc.region or known.get("region")
    banned = False
    if account_id:
        try:
            response = await _request(
                "GET", BANCHECK_API_URL,
                params={"uid": account_id}, timeout=20.0,
            )
            data = response.json() if response.status_code == 200 else {}
            if isinstance(data, dict):
                nickname = data.get("nickname") or nickname
                level = data.get("AccountLevel")
                region = data.get("region") or region
                banned = data.get("is_banned") is True or str(
                    data.get("status") or ""
                ).upper() == "BANNED"
        except Exception:
            app.logger.exception("Bancheck lookup failed for failed login")
    result = {
        "success": False,
        "account_id": account_id,
        "nickname": nickname,
        "region": region,
        "level": level,
        "token": None,
        "decoded": {},
        "note": (
            "Token generation failed — account banned" if banned
            else "Token generation failed — platform rejected"
        ),
    }
    if isinstance(exc, ProtectionBypassError):
        result["protection_remaining_seconds"] = exc.remaining_seconds
        result["protection_until"] = exc.protection_until
    return result


async def generate_from_credentials(uid: str, password: str) -> dict[str, Any]:
    grant = await get_access_token(uid, password)
    try:
        result = await send_major_login(
            grant["open_id"], grant["access_token"], grant["platform"]
        )
    except InvalidMajorLoginResponse as exc:
        return await _failed_token_response(exc, grant["uid"])
    _remember_account(grant["uid"], result.get("account_id"),
                      result.get("name"), result.get("region"))
    return _normalize_result(result, grant["access_token"], grant["uid"])


async def generate_from_access_token(access_token: str) -> dict[str, Any]:
    token_data = await inspect_access_token(access_token)
    try:
        result = await send_major_login(
            token_data["open_id"], access_token, token_data["platform"]
        )
    except InvalidMajorLoginResponse as exc:
        return await _failed_token_response(exc, token_data["uid"])
    _remember_account(token_data["uid"], result.get("account_id"),
                      result.get("name"), result.get("region"))
    return _normalize_result(result, access_token, token_data["uid"])


def _run(coroutine: Awaitable[T]) -> T:
    return asyncio.run(coroutine)


def _token_response(
    access_token: str | None, uid: str | None, password: str | None
) -> dict[str, Any]:
    if access_token:
        key = _cache_key("access", access_token)
        cached = _cache_get(key)
        if cached:
            return cached
        response = _run(generate_from_access_token(access_token))
    elif uid and password:
        key = _cache_key("credentials", uid, password)
        cached = _cache_get(key)
        if cached:
            return cached
        response = _run(generate_from_credentials(uid, password))
    else:
        raise ValueError("Missing uid/password or access_token")

    if response.get("token"):
        _cache_set(key, response)
    return response


# === Flask app and routes ===
def _request_json_object() -> dict[str, Any]:
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


app = Flask(__name__)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/v1/auth/<string:apikey>", methods=["GET"])
def auth_route(apikey: str) -> Any:
    error, status = validate_api_key(apikey)
    if error is not None:
        return jsonify(error), status or 500

    uid = request.args.get("uid")
    password = request.args.get("password")
    access_token = request.args.get("access_token")
    if access_token and (uid or password):
        return jsonify({"error": "Provide access_token or uid/password, not both."}), 400
    if not access_token and (not uid or not password):
        return jsonify({"error": "Missing uid/password or access_token."}), 400

    try:
        response = _token_response(access_token, uid, password)
        if response.get("success") is False:
            status = 403 if "protection_remaining_seconds" in response else 502
            return jsonify(response), status
        return jsonify(response)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except ProtectionBypassError as exc:
        return jsonify({
            "error": "Account is under Garena protection bypass period. "
                     "MajorLogin will not issue a JWT until the timer ends.",
            "protection_remaining_seconds": exc.remaining_seconds,
            "protection_until": exc.protection_until,
        }), 403
    except UpstreamTimeoutError:
        app.logger.warning("JWT generation timed out")
        return jsonify({"error": "Upstream service timed out."}), 504
    except (UpstreamRequestError, InvalidMajorLoginResponse):
        app.logger.warning("JWT generation received an invalid upstream response")
        return jsonify({"error": "Upstream login response was invalid."}), 502
    except Exception:
        app.logger.exception("JWT generation failed")
        return jsonify({"error": "Token generation failed."}), 502


@app.route("/token", methods=["GET"])
def get_responses():
    auth_error = _require_header_api_key()
    if auth_error:
        return auth_error
    access_token = request.args.get("access_token")
    uid = request.args.get("uid")
    password = request.args.get("password")
    if access_token and (uid or password):
        return jsonify({"error": "Provide access_token or uid/password, not both."}), 400
    try:
        response = _token_response(access_token, uid, password)
        if response.get("success") is False:
            status = 403 if "protection_remaining_seconds" in response else 502
            return jsonify(response), status
        return jsonify(response)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except ProtectionBypassError as exc:
        return jsonify({
            "error": "Account is under Garena protection bypass period. "
                     "MajorLogin will not issue a JWT until the timer ends.",
            "protection_remaining_seconds": exc.remaining_seconds,
            "protection_until": exc.protection_until,
        }), 403
    except UpstreamTimeoutError:
        return jsonify({"error": "Upstream service timed out."}), 504
    except (UpstreamRequestError, InvalidMajorLoginResponse):
        return jsonify({"error": "Upstream login response was invalid."}), 502
    except Exception:
        app.logger.exception("Compatibility request failed")
        return jsonify({"error": "Token generation failed."}), 502


@app.route("/api/get_jwt", methods=["GET"])
def get_jwt_compatibility():
    auth_error = _require_header_api_key()
    if auth_error:
        return auth_error

    access_token = request.args.get("access_token")
    uid = request.args.get("guest_uid")
    password = request.args.get("guest_password")
    if access_token and (uid or password):
        return jsonify(
            {"success": False, "message": "Provide access_token or guest credentials, not both."}
        ), 400
    if not access_token and (not uid or not password):
        return jsonify(
            {"success": False, "message": "missing access_token (or guest_uid + guest_password)"}
        ), 400
    try:
        response = _token_response(access_token, uid, password)
        if response.get("success") is False:
            status = 403 if "protection_remaining_seconds" in response else 502
            return jsonify(response), status
        if not response.get("token"):
            return jsonify(
                {"success": False, "message": "unregistered or banned account."}
            ), 502
        return jsonify({"success": True, "BearerAuth": response["token"]})
    except ValueError:
        return jsonify({"success": False, "error": "INVALID_TOKEN"}), 400
    except ProtectionBypassError as exc:
        return jsonify({
            "success": False,
            "message": "Account is under Garena protection bypass period. "
                       "MajorLogin will not issue a JWT until the timer ends.",
            "protection_remaining_seconds": exc.remaining_seconds,
            "protection_until": exc.protection_until,
        }), 403
    except UpstreamTimeoutError:
        return jsonify({"success": False, "message": "Upstream service timed out."}), 504
    except (UpstreamRequestError, InvalidMajorLoginResponse):
        return jsonify({"success": False, "message": "Upstream login response was invalid."}), 502
    except Exception:
        app.logger.exception("Compatibility request failed")
        return jsonify({"success": False, "message": "Token generation failed."}), 502


# === Admin routes ===
def _admin_authorized():
    return request.headers.get("X-Admin-Key") == ADMIN_KEY


@app.route("/v1/admin/create-key", methods=["POST"])
def create_key():
    if not _admin_authorized():
        return jsonify({"error": "Unauthorized admin access."}), 401
    try:
        payload = _request_json_object() if request.is_json else {}
        duration_str = request.args.get("duration") or payload.get("duration")
        if isinstance(duration_str, bool) or not isinstance(duration_str, (str, int)):
            raise ValueError
        duration = int(duration_str)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid duration. Must be an integer representing days."}), 400
    if duration not in [1, 3, 7, 30]:
        return jsonify({"error": "Invalid duration. Supported lifespans: 1, 3, 7, 30 days."}), 400

    import secrets

    new_key = "saeed_" + secrets.token_hex(12)
    expires_at = datetime.now(timezone.utc) + timedelta(days=duration)
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO api_keys (key, expires_at, status) VALUES (%s, %s, %s)",
                (new_key, expires_at, "active"),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        app.logger.exception("Failed to create API key")
        return jsonify({"error": "Database operation failed."}), 500
    finally:
        conn.close()
    return jsonify(
        {
            "status": "success",
            "key": new_key,
            "duration_days": duration,
            "expires_at": expires_at.isoformat(),
        }
    )


@app.route("/v1/admin/list-keys", methods=["POST"])
def list_keys():
    if not _admin_authorized():
        return jsonify({"error": "Unauthorized admin access."}), 401
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT key, expires_at, created_at, status FROM api_keys ORDER BY created_at DESC"
            )
            rows = cur.fetchall()
    except Exception:
        app.logger.exception("Failed to list API keys")
        return jsonify({"error": "Database operation failed."}), 500
    finally:
        conn.close()
    return jsonify(
        {
            "keys": [
                {
                    "key": row[0],
                    "expires_at": row[1].isoformat() if row[1] else None,
                    "created_at": row[2].isoformat() if row[2] else None,
                    "status": row[3],
                }
                for row in rows
            ]
        }
    )


@app.route("/v1/admin/revoke-key", methods=["POST"])
def revoke_key():
    if not _admin_authorized():
        return jsonify({"error": "Unauthorized admin access."}), 401
    payload = _request_json_object() if request.is_json else {}
    target_key = request.args.get("key") or payload.get("key")
    if not target_key:
        return jsonify({"error": "Missing key to revoke."}), 400

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE api_keys SET status = 'revoked' WHERE key = %s", (target_key,))
            rowcount = cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        app.logger.exception("Failed to revoke API key")
        return jsonify({"error": "Database operation failed."}), 500
    finally:
        conn.close()
    if rowcount == 0:
        return jsonify({"error": "Key not found."}), 404
    return jsonify({"status": "success", "message": "Key has been revoked."})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
