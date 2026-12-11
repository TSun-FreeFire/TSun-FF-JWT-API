import asyncio
import base64
import copy
import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from collections.abc import Awaitable
from typing import Any, TypeVar, cast

import httpx
import psycopg2
from Crypto.Cipher import AES
from flask import Flask, jsonify, render_template, request
from google.protobuf.message import DecodeError
from dotenv import load_dotenv

import my_pb2
import enzoxtsun_pb2

import debug_trace as dt

load_dotenv()
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))


class UpstreamTimeoutError(RuntimeError):
    pass


class UpstreamRequestError(RuntimeError):
    pass


class InvalidMajorLoginResponse(RuntimeError):
    pass


# === Configuration ===
MAIN_KEY = base64.b64decode(
    os.environ.get("MAIN_KEY_B64", "WWcmdGMlREV1aDYlWmNeOA==")
)
MAIN_IV = base64.b64decode(
    os.environ.get("MAIN_IV_B64", "Nm95WkRyMjJFM3ljaGpNJQ==")
)
USERAGENT = os.environ.get(
    "USERAGENT",
    "UnityPlayer/2018.4.12f1 (UnityWebRequest/1.0, libcurl/8.5.0-DEV)",
)
RELEASEVERSION = os.environ.get("RELEASEVERSION", "OB55")
MAJOR_LOGIN_URL = os.environ.get(
    "MAJOR_LOGIN_URL", "https://loginbp.ppmainecoonghj.com"
).rstrip("/")
TOKEN_GRANT_URL = os.environ.get(
    "TOKEN_GRANT_URL", "https://100067.connect.garena.com/oauth/guest/token/grant"
)
TOKEN_INSPECT_URL = os.environ.get(
    "TOKEN_INSPECT_URL", "https://100067.connect.garena.com/oauth/token/inspect"
)
CONFIG_URL = os.environ.get("CONFIG_URL")
REQUEST_TIMEOUT = float(os.environ.get("UPSTREAM_TIMEOUT", "15"))
T = TypeVar("T")
CACHE_TTL = int(os.environ.get("TOKEN_CACHE_TTL", "25200"))
CACHE_ENABLED = os.environ.get("TOKEN_CACHE_ENABLED", "1").lower() not in {
    "0",
    "false",
    "no",
}
TEMPLATE_FILE = os.path.join(os.path.dirname(__file__), "template_gamedata.bin")


def _load_remote_config() -> None:
    """Apply optional remote runtime overrides without hiding local defaults."""
    global RELEASEVERSION, MAJOR_LOGIN_URL
    if not CONFIG_URL:
        dt.trace("startup.remote_config_skipped", reason="CONFIG_URL not set")
        return
    dt.trace(
        "upstream.request",
        name="remote_config",
        method="GET",
        url=dt.summarize_url(CONFIG_URL),
        timeout_seconds=10.0,
    )
    started = time.monotonic()
    try:
        response = httpx.get(CONFIG_URL, timeout=10.0)
        dt.trace(
            "upstream.response",
            name="remote_config",
            status=response.status_code,
            headers=response.headers,
            body=dt.summarize_body(
                response.content, response.headers.get("content-type")
            ),
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        response.raise_for_status()
        config = response.json()
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        dt.trace("startup.remote_config_error", **dt.exception_fields(exc))
        raise RuntimeError("Failed to load runtime configuration") from exc
    if not isinstance(config, dict):
        dt.trace(
            "startup.remote_config_ignored",
            reason="config is not a JSON object",
            config_type=type(config).__name__,
        )
        return

    release_version = config.get("RELEASEVERSION")
    if isinstance(release_version, str):
        RELEASEVERSION = release_version
    major_login_url = config.get("MAJOR_LOGIN_URL")
    if isinstance(major_login_url, str):
        MAJOR_LOGIN_URL = major_login_url.rstrip("/")
    dt.trace(
        "startup.remote_config_applied",
        release_version=RELEASEVERSION,
        major_login_url=MAJOR_LOGIN_URL,
    )


_load_remote_config()
dt.trace(
    "startup.config",
    debug_trace_enabled=dt.enabled(),
    release_version=RELEASEVERSION,
    major_login_url=MAJOR_LOGIN_URL,
    token_grant_url=TOKEN_GRANT_URL,
    token_inspect_url=TOKEN_INSPECT_URL,
    config_url_present=bool(CONFIG_URL),
    request_timeout_seconds=REQUEST_TIMEOUT,
    cache_enabled=CACHE_ENABLED,
    cache_ttl_seconds=CACHE_TTL,
    user_agent=USERAGENT,
)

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


# === Template and cache ===

def _load_template() -> bytes:
    try:
        with open(TEMPLATE_FILE, "rb") as template_handle:
            template = template_handle.read()
        message = cast(Any, getattr(my_pb2, "GameData"))()
        message.ParseFromString(template)
    except (OSError, ValueError) as exc:
        dt.trace("startup.template_error", **dt.exception_fields(exc))
        raise RuntimeError("Invalid or missing OB55 template_gamedata.bin") from exc
    dt.trace("startup.template_loaded", template=dt.summarize_bytes(template))
    return template


RAW_TEMPLATE = _load_template()
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()


def _cache_key(kind: str, *values: str) -> str:
    digest = hashlib.sha256("\0".join(values).encode("utf-8")).hexdigest()
    return f"{kind}:{digest}"


def _cache_get(key: str) -> dict[str, Any] | None:
    cache_kind = key.split(":", 1)[0]
    if not CACHE_ENABLED or CACHE_TTL <= 0:
        dt.trace("cache.lookup_skipped", cache_kind=cache_kind, cache_key=key,
                 cache_enabled=CACHE_ENABLED, cache_ttl_seconds=CACHE_TTL)
        return None
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if not entry:
            dt.trace("cache.miss", cache_kind=cache_kind, cache_key=key,
                     cache_size=len(_CACHE))
            return None
        expires_at, value = entry
        if expires_at <= time.monotonic():
            _CACHE.pop(key, None)
            dt.trace("cache.expired", cache_kind=cache_kind, cache_key=key,
                     cache_size=len(_CACHE))
            return None
        dt.trace("cache.hit", cache_kind=cache_kind, cache_key=key,
                 expires_in_seconds=round(expires_at - time.monotonic(), 1),
                 result=value)
        return copy.deepcopy(value)


def _cache_set(key: str, value: dict[str, Any]) -> None:
    cache_kind = key.split(":", 1)[0]
    if not CACHE_ENABLED or CACHE_TTL <= 0:
        dt.trace("cache.store_skipped", cache_kind=cache_kind, cache_key=key,
                 cache_enabled=CACHE_ENABLED, cache_ttl_seconds=CACHE_TTL)
        return
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic() + CACHE_TTL, copy.deepcopy(value))
        dt.trace("cache.stored", cache_kind=cache_kind, cache_key=key,
                 cache_ttl_seconds=CACHE_TTL, cache_size=len(_CACHE),
                 result=value)


# === Database and API-key validation ===

def get_db_connection() -> psycopg2.extensions.connection:
    dt.trace("db.connect_start")
    conn = psycopg2.connect(DATABASE_URL)
    dt.trace("db.connected")
    return conn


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
        conn.commit()
    finally:
        conn.close()


try:
    dt.trace("startup.db_init_start")
    _initialize_database()
    dt.trace("startup.db_init_done")
except Exception as exc:
    dt.trace("startup.db_init_error", **dt.exception_fields(exc))
    raise RuntimeError("Failed to initialize the API-key database") from exc


def validate_api_key(apikey: str | None) -> tuple[dict[str, str] | None, int | None]:
    dt.trace("auth.validate_start", apikey=apikey)
    if not apikey:
        dt.trace("auth.validate_result", outcome="missing")
        return {"error": "API key required."}, 401
    if apikey == VALID_API_KEY:
        dt.trace("auth.validate_result", outcome="master_key")
        return None, None

    dt.trace("auth.db_lookup_start")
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
    except Exception as exc:
        dt.trace("auth.validate_result", outcome="db_error",
                 **dt.exception_fields(exc))
        app.logger.error("Database verification failed")
        return {"error": "Database verification failed."}, 500

    if not row:
        dt.trace("auth.validate_result", outcome="not_found")
        return {"error": "Invalid API key."}, 401
    expires_at, status = row
    dt.trace(
        "auth.db_lookup_result",
        status=status,
        expires_at=expires_at.isoformat() if hasattr(expires_at, "isoformat") else str(expires_at),
    )
    if status != "active" or datetime.now(timezone.utc) > expires_at:
        dt.trace("auth.validate_result", outcome="expired_or_inactive", status=status)
        return {"error": "API key has expired or is invalid."}, 401
    dt.trace("auth.validate_result", outcome="valid_db_key")
    return None, None


def _require_header_api_key() -> tuple[Any, int] | None:
    dt.trace("auth.header_check", x_api_key=request.headers.get("X-API-Key"))
    error, status = validate_api_key(request.headers.get("X-API-Key"))
    if error is not None:
        return jsonify(error), status or 500
    return None


# === OB55 protocol ===

def pad(data: bytes) -> bytes:
    pad_len = AES.block_size - len(data) % AES.block_size
    return data + bytes([pad_len] * pad_len)


def aes_encrypt(data: bytes) -> bytes:
    cipher = AES.new(MAIN_KEY, AES.MODE_CBC, MAIN_IV)
    padded = pad(data)
    encrypted = cipher.encrypt(padded)
    dt.trace(
        "crypto.aes_encrypt",
        plaintext_bytes=len(data),
        padded_bytes=len(padded),
        ciphertext=dt.summarize_bytes(encrypted),
    )
    return encrypted


def build_login_request(open_id: str, access_token: str) -> bytes:
    message = cast(Any, getattr(my_pb2, "GameData"))()
    message.ParseFromString(RAW_TEMPLATE)
    message.open_id = open_id
    message.access_token = access_token
    serialized = message.SerializeToString()
    dt.trace(
        "protobuf.build_login_request",
        open_id=dt.fingerprint(open_id),
        access_token=access_token,
        plaintext=dt.summarize_bytes(serialized),
    )
    return serialized


def _raise_upstream_error(exc: Exception) -> None:
    if isinstance(exc, httpx.TimeoutException):
        dt.trace("upstream.error", mapped_to="UpstreamTimeoutError",
                 **dt.exception_fields(exc))
        raise UpstreamTimeoutError from exc
    dt.trace("upstream.error", mapped_to="UpstreamRequestError",
             **dt.exception_fields(exc))
    raise UpstreamRequestError from exc


async def get_access_token(uid: str, password: str) -> tuple[str | None, str | None]:
    dt.trace("guest_token_grant.start", uid=uid, password=password)
    headers = {
        "User-Agent": "GarenaMSDK/4.0.44(SM-G998B ;Android 9;en;US;app 1.132.1 2019121229;)",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept-Encoding": "gzip, deflate, br",
        "Connection": "close",
    }
    data = {
        "uid": str(uid),
        "password": str(password),
        "response_type": "token",
        "client_type": "2",
        "client_secret": os.environ.get("CLIENT_SECRET", "2ee44819e9b4598845141067b281621874d0d5d7af9d8f7e00c1e54715b7d1e3"),
        "client_id": "100067",
        "app_id": "100067",
    }
    timeout = httpx.Timeout(REQUEST_TIMEOUT)
    dt.trace(
        "upstream.request",
        name="guest_token_grant",
        method="POST",
        url=dt.summarize_url(TOKEN_GRANT_URL),
        headers=headers,
        form=data,
        timeout_seconds=REQUEST_TIMEOUT,
    )
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(TOKEN_GRANT_URL, data=data, headers=headers)
            dt.trace(
                "upstream.response",
                name="guest_token_grant",
                status=response.status_code,
                headers=response.headers,
                body=dt.summarize_body(
                    response.content, response.headers.get("content-type")
                ),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            response.raise_for_status()
            payload = response.json()
    except (httpx.TimeoutException, httpx.HTTPStatusError, httpx.RequestError, json.JSONDecodeError) as exc:
        _raise_upstream_error(exc)
    result = payload if isinstance(payload, dict) else {}
    access_token = result.get("access_token")
    open_id = result.get("open_id")
    dt.trace(
        "guest_token_grant.parsed",
        payload_keys=sorted(result.keys()),
        access_token=result.get("access_token"),
        open_id=dt.fingerprint(open_id),
    )
    return (
        access_token if isinstance(access_token, str) else None,
        open_id if isinstance(open_id, str) else None,
    )


async def inspect_access_token(access_token: str) -> dict[str, Any] | None:
    dt.trace("token_inspect.start", access_token=access_token)
    headers = {
        "User-Agent": "GarenaMSDK/4.0.44(SM-G998B ;Android 9;en;US;app 1.132.1 2019121229;)",
        "Connection": "close",
    }
    timeout = httpx.Timeout(REQUEST_TIMEOUT)
    dt.trace(
        "upstream.request",
        name="token_inspect",
        method="GET",
        url=dt.summarize_url(TOKEN_INSPECT_URL),
        params={"app_id": "100067", "token": access_token},
        headers=headers,
        timeout_seconds=REQUEST_TIMEOUT,
    )
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                TOKEN_INSPECT_URL,
                params={"app_id": "100067", "token": access_token},
                headers=headers,
            )
            dt.trace(
                "upstream.response",
                name="token_inspect",
                status=response.status_code,
                headers=response.headers,
                body=dt.summarize_body(
                    response.content, response.headers.get("content-type")
                ),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            response.raise_for_status()
            payload = response.json()
    except (httpx.TimeoutException, httpx.HTTPStatusError, httpx.RequestError, json.JSONDecodeError) as exc:
        _raise_upstream_error(exc)
    result = payload if isinstance(payload, dict) else {}
    open_id = result.get("open_id")
    dt.trace(
        "token_inspect.parsed",
        valid=bool(isinstance(open_id, str) and open_id),
        payload={**result, "open_id": dt.fingerprint(open_id)},
    )
    return result if isinstance(open_id, str) and open_id else None


def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while offset < len(data) and shift <= 63:
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
    raise InvalidMajorLoginResponse


def _parse_wire_fields(data: bytes, depth: int = 0) -> list[tuple[int, int, bytes | int]]:
    if depth > 8 or len(data) > 2_000_000:
        raise InvalidMajorLoginResponse
    fields: list[tuple[int, int, bytes | int]] = []
    offset = 0
    while offset < len(data):
        tag, offset = _read_varint(data, offset)
        field_number, wire_type = tag >> 3, tag & 7
        if not field_number:
            raise InvalidMajorLoginResponse
        if wire_type == 0:
            value, offset = _read_varint(data, offset)
        elif wire_type == 2:
            length, offset = _read_varint(data, offset)
            if length > 1_000_000 or offset + length > len(data):
                raise InvalidMajorLoginResponse
            value = data[offset : offset + length]
            offset += length
        else:
            raise InvalidMajorLoginResponse
        fields.append((field_number, wire_type, value))
    return fields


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
            dt.trace("get_login_data.nickname_extracted", nickname=nickname,
                     prefix_offset=offset, content=dt.summarize_bytes(content))
            return nickname
    dt.trace("get_login_data.nickname_not_found",
             content=dt.summarize_bytes(content))
    return None


async def _fetch_login_data_nickname(
    encrypted_data: bytes, location: str | None, major_token: str | None
) -> str | None:
    dt.trace(
        "get_login_data.start",
        location=location,
        major_token=major_token,
        encrypted=dt.summarize_bytes(encrypted_data),
    )
    if not location or not major_token:
        dt.trace(
            "get_login_data.skipped",
            reason="missing location" if not location else "missing major token",
        )
        return None
    headers = {
        "User-Agent": USERAGENT,
        "Connection": "Keep-Alive",
        "Accept-Encoding": "deflate, gzip",
        "Content-Type": "application/x-www-form-urlencoded",
        "X-GA-SV": os.environ.get("X_GA_SV", "1790603268"),
        "X-Unity-Version": "2018.4.12f1",
        "X-GA": "v1 1",
        "ReleaseVersion": RELEASEVERSION,
        "Authorization": f"Bearer {major_token}",
    }
    dt.trace(
        "upstream.request",
        name="get_login_data",
        method="POST",
        url=dt.summarize_url(f"{location.rstrip('/')}/GetLoginData"),
        headers=headers,
        body=dt.summarize_bytes(encrypted_data),
        timeout_seconds=REQUEST_TIMEOUT,
    )
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT)) as client:
            response = await client.post(
                f"{location.rstrip('/')}/GetLoginData",
                content=encrypted_data,
                headers=headers,
            )
            dt.trace(
                "upstream.response",
                name="get_login_data",
                status=response.status_code,
                headers=response.headers,
                body=dt.summarize_body(
                    response.content, response.headers.get("content-type")
                ),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            response.raise_for_status()
        if not response.content:
            dt.trace("get_login_data.empty_response")
            return None
        return _extract_get_login_nickname(response.content)
    except (httpx.TimeoutException, httpx.RequestError, httpx.HTTPStatusError, InvalidMajorLoginResponse) as exc:
        dt.trace("get_login_data.error", **dt.exception_fields(exc))
        app.logger.warning("GetLoginData nickname enrichment failed")
        return None


def _parse_major_login_response(content: bytes) -> dict[str, Any]:
    """Parse the MajorLoginRes schema, tolerating a bounded transport prefix."""
    for offset in range(min(128, len(content))):
        message = enzoxtsun_pb2.MajorLoginRes()
        try:
            message.ParseFromString(content[offset:])
        except DecodeError:
            continue
        if not message.token or not message.account_id:
            continue
        dt.trace(
            "major_login.parsed",
            prefix_offset=offset,
            account_id=str(message.account_id),
            region=message.region,
            location=message.url,
            server_time=message.server_time,
            token=message.token,
            aes_ak=message.aes_ak,
            iv_i=message.iv_i,
        )
        return {
            "account_id": str(message.account_id),
            "region": message.region,
            "token": message.token,
            "location": message.url,
            "server_time": message.server_time,
            "aes_ak": message.aes_ak,
            "iv_i": message.iv_i,
        }
    dt.trace("major_login.parse_failed", content=dt.summarize_bytes(content))
    raise InvalidMajorLoginResponse


async def send_major_login(open_id: str, access_token: str) -> dict[str, Any]:
    dt.trace(
        "major_login.start",
        open_id=dt.fingerprint(open_id),
        access_token=access_token,
        url=dt.summarize_url(f"{MAJOR_LOGIN_URL}/MajorLogin"),
        release_version=RELEASEVERSION,
    )
    encrypted_data = aes_encrypt(build_login_request(open_id, access_token))
    headers = {
        "User-Agent": USERAGENT,
        "Connection": "Keep-Alive",
        "Accept-Encoding": "deflate, gzip",
        "Content-Type": "application/x-www-form-urlencoded",
        "Expect": "100-continue",
        "X-GA-SV": os.environ.get("X_GA_SV", "1790603268"),
        "X-Unity-Version": "2018.4.12f1",
        "X-GA": "v1 1",
        "ReleaseVersion": RELEASEVERSION,
    }
    timeout = httpx.Timeout(REQUEST_TIMEOUT)
    dt.trace(
        "upstream.request",
        name="major_login",
        method="POST",
        url=dt.summarize_url(f"{MAJOR_LOGIN_URL}/MajorLogin"),
        headers=headers,
        body=dt.summarize_bytes(encrypted_data),
        timeout_seconds=REQUEST_TIMEOUT,
    )
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{MAJOR_LOGIN_URL}/MajorLogin",
                content=encrypted_data,
                headers=headers,
            )
            response.raise_for_status()
    except httpx.TimeoutException as exc:
        dt.trace("major_login.error", outcome="timeout",
                 duration_ms=int((time.monotonic() - started) * 1000),
                 **dt.exception_fields(exc))
        raise UpstreamTimeoutError from exc
    except httpx.HTTPStatusError as exc:
        dt.trace("major_login.error", outcome="http_status",
                 duration_ms=int((time.monotonic() - started) * 1000),
                 **dt.exception_fields(exc))
        app.logger.warning(
            "MajorLogin upstream returned HTTP %s (content_type=%s, bytes=%d)",
            exc.response.status_code,
            exc.response.headers.get("content-type", "unknown"),
            len(exc.response.content),
        )
        raise UpstreamRequestError from exc
    except httpx.RequestError as exc:
        dt.trace("major_login.error", outcome="request_error",
                 duration_ms=int((time.monotonic() - started) * 1000),
                 **dt.exception_fields(exc))
        raise UpstreamRequestError from exc

    content_type = response.headers.get("content-type", "unknown")
    content = response.content
    dt.trace(
        "upstream.response",
        name="major_login",
        status=response.status_code,
        headers=response.headers,
        body=dt.summarize_body(content, content_type),
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    if not content:
        dt.trace("major_login.empty_response", content_type=content_type)
        app.logger.warning("MajorLogin upstream returned an empty response (content_type=%s)", content_type)
        raise InvalidMajorLoginResponse
    try:
        result = _parse_major_login_response(content)
        nickname = await _fetch_login_data_nickname(
            encrypted_data,
            result.get("location") if isinstance(result.get("location"), str) else None,
            result.get("token") if isinstance(result.get("token"), str) else None,
        )
        dt.trace("major_login.nickname_result", nickname=nickname,
                 found=bool(nickname))
        if nickname:
            result["name"] = nickname
        return result
    except InvalidMajorLoginResponse as exc:
        dt.trace("major_login.error", outcome="invalid_protobuf",
                 status=response.status_code, content_type=content_type,
                 body=dt.summarize_bytes(content),
                 **dt.exception_fields(exc))
        app.logger.warning(
            "MajorLogin response was not valid protobuf (status=%s, content_type=%s, bytes=%d)",
            response.status_code,
            content_type,
            len(content),
        )
        raise


def _normalize_result(
    result: dict[str, Any], access_token: str, uid: str | None = None
) -> dict[str, Any]:
    token = result.get("token")
    account_id = result.get("account_id")
    name = result.get("name")
    if not isinstance(name, str) or not name.strip():
        name = f"Player_{account_id}" if account_id else None
    region = result.get("region", "N/A")
    normalized = {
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
    dt.trace("result.normalized", result=normalized)
    return normalized


async def generate_from_credentials(uid: str, password: str) -> dict[str, Any]:
    dt.trace("generate.start", mode="credentials", uid=uid, password=password)
    access_token, open_id = await get_access_token(uid, password)
    if not access_token or not open_id:
        dt.trace(
            "generate.incomplete_guest_token",
            access_token=access_token,
            open_id=dt.fingerprint(open_id),
        )
        raise ValueError("Guest token response was incomplete")
    dt.trace("generate.major_login", mode="credentials",
             open_id=dt.fingerprint(open_id))
    return _normalize_result(await send_major_login(open_id, access_token), access_token, uid)


async def generate_from_access_token(access_token: str) -> dict[str, Any]:
    dt.trace("generate.start", mode="access_token", access_token=access_token)
    token_data = await inspect_access_token(access_token)
    if not token_data:
        dt.trace("generate.invalid_access_token", access_token=access_token)
        raise ValueError("Access token is invalid")
    dt.trace("generate.major_login", mode="access_token",
             open_id=dt.fingerprint(token_data["open_id"]),
             uid=token_data.get("uid"))
    result = await send_major_login(
        token_data["open_id"], access_token
    )
    return _normalize_result(result, access_token, str(token_data.get("uid", "")))


def _run(coroutine: Awaitable[T]) -> T:
    dt.trace("async.run_start")
    try:
        result = asyncio.run(coroutine)
    except Exception as exc:
        dt.trace("async.run_error", **dt.exception_fields(exc))
        raise
    dt.trace(
        "async.run_done",
        result_keys=sorted(result.keys()) if isinstance(result, dict) else None,
        result_type=type(result).__name__,
    )
    return result


def _token_response(
    access_token: str | None, uid: str | None, password: str | None
) -> dict[str, Any]:
    dt.trace(
        "token_response.start",
        mode="access_token" if access_token else "credentials" if uid and password else "missing",
        uid=uid,
        password=password,
        access_token=access_token,
    )
    if access_token:
        key = _cache_key("access", access_token)
        cached = _cache_get(key)
        if cached:
            dt.trace("token_response.cache_hit", mode="access_token", result=cached)
            return cached
        response = _run(generate_from_access_token(access_token))
    elif uid and password:
        key = _cache_key("credentials", uid, password)
        cached = _cache_get(key)
        if cached:
            dt.trace("token_response.cache_hit", mode="credentials", result=cached)
            return cached
        response = _run(generate_from_credentials(uid, password))
    else:
        dt.trace("token_response.missing_credentials")
        raise ValueError("Missing uid/password or access_token")

    dt.trace(
        "token_response.generated",
        result=response,
        will_cache=bool(response.get("token")),
    )
    if response.get("token"):
        _cache_set(key, response)
    return response


# === Flask app and routes ===
def _request_json_object() -> dict[str, Any]:
    payload = request.get_json(silent=True)
    dt.trace(
        "request.json_body",
        payload=payload if isinstance(payload, dict) else None,
        payload_type=type(payload).__name__,
    )
    return payload if isinstance(payload, dict) else {}


app = Flask(__name__)


def _debug_requested() -> bool:
    """?debug=1 or X-Debug-Trace: 1 attaches the trace to JSON responses."""
    values = [
        request.args.get("debug", ""),
        request.headers.get("X-Debug-Trace", ""),
    ]
    return any(v.strip().lower() in {"1", "true", "yes"} for v in values)


@app.before_request
def _debug_before_request() -> None:
    dt.start(collect=_debug_requested())
    path = request.path
    for arg_name in ("apikey",):
        arg_value = (request.view_args or {}).get(arg_name)
        if arg_value:
            path = path.replace(str(arg_value), "<redacted>")
    dt.trace(
        "request.incoming",
        method=request.method,
        path=path,
        endpoint=request.endpoint,
        query=dict(request.args),
        headers=dict(request.headers),
        remote_addr=request.remote_addr,
        content_length=request.content_length,
        content_type=request.content_type,
        debug_requested=dt.collecting(),
    )


@app.after_request
def _debug_after_request(response: Any) -> Any:
    dt.trace(
        "request.outgoing",
        status=response.status_code,
        content_type=response.content_type,
        content_length=response.calculate_content_length(),
    )
    if dt.collecting() and response.is_json:
        payload = response.get_json(silent=True)
        if isinstance(payload, dict):
            payload["_debug"] = {
                "trace_id": dt.current_trace_id(),
                "events": dt.events(),
            }
            response.set_data(json.dumps(payload))
            response.content_type = "application/json"
    return response


@app.teardown_request
def _debug_teardown_request(exc: BaseException | None) -> None:
    if exc is not None:
        dt.trace("request.unhandled_error", **dt.exception_fields(exc))
    dt.clear()


@app.route("/")
def index():
    dt.trace("route.index")
    return render_template("index.html")


@app.route("/v1/auth/<string:apikey>", methods=["GET"])
def auth_route(apikey: str) -> Any:
    dt.trace("route.auth.start", apikey=apikey)
    error, status = validate_api_key(apikey)
    if error is not None:
        dt.trace("route.auth.rejected", status=status or 500, error=error)
        return jsonify(error), status or 500

    uid = request.args.get("uid")
    password = request.args.get("password")
    access_token = request.args.get("access_token")
    dt.trace("route.auth.params", uid=uid, password=password,
             access_token=access_token)
    if access_token and (uid or password):
        dt.trace("route.auth.validation_failed",
                 reason="access_token and uid/password both provided")
        return jsonify({"error": "Provide access_token or uid/password, not both."}), 400
    if not access_token and (not uid or not password):
        dt.trace("route.auth.validation_failed",
                 reason="missing uid/password or access_token")
        return jsonify({"error": "Missing uid/password or access_token."}), 400

    try:
        result = _token_response(access_token, uid, password)
        dt.trace("route.auth.success", result=result)
        return jsonify(result)
    except ValueError as exc:
        dt.trace("route.error", outcome="value_error", **dt.exception_fields(exc))
        return jsonify({"error": str(exc)}), 400
    except UpstreamTimeoutError as exc:
        dt.trace("route.error", outcome="upstream_timeout", **dt.exception_fields(exc))
        app.logger.warning("OB55 JWT generation timed out")
        return jsonify({"error": "Upstream service timed out."}), 504
    except (UpstreamRequestError, InvalidMajorLoginResponse) as exc:
        dt.trace("route.error", outcome="invalid_upstream_response", **dt.exception_fields(exc))
        app.logger.warning("OB55 JWT generation received an invalid upstream response")
        return jsonify({"error": "Upstream login response was invalid."}), 502
    except Exception as exc:
        dt.trace("route.error", outcome="unhandled", **dt.exception_fields(exc))
        app.logger.exception("OB55 JWT generation failed")
        return jsonify({"error": "Token generation failed."}), 502


@app.route("/token", methods=["GET"])
def get_responses():
    auth_error = _require_header_api_key()
    if auth_error:
        return auth_error
    access_token = request.args.get("access_token")
    uid = request.args.get("uid")
    password = request.args.get("password")
    dt.trace("route.token.params", uid=uid, password=password,
             access_token=access_token)
    if access_token and (uid or password):
        dt.trace("route.token.validation_failed",
                 reason="access_token and uid/password both provided")
        return jsonify({"error": "Provide access_token or uid/password, not both."}), 400
    try:
        response = _token_response(access_token, uid, password)
        dt.trace("route.token.success", result=response)
        return jsonify(response)
    except ValueError as exc:
        dt.trace("route.error", outcome="value_error", **dt.exception_fields(exc))
        return jsonify({"error": str(exc)}), 400
    except UpstreamTimeoutError as exc:
        dt.trace("route.error", outcome="upstream_timeout", **dt.exception_fields(exc))
        return jsonify({"error": "Upstream service timed out."}), 504
    except (UpstreamRequestError, InvalidMajorLoginResponse) as exc:
        dt.trace("route.error", outcome="invalid_upstream_response", **dt.exception_fields(exc))
        return jsonify({"error": "Upstream login response was invalid."}), 502
    except Exception as exc:
        dt.trace("route.error", outcome="unhandled", **dt.exception_fields(exc))
        app.logger.exception("OB55 compatibility request failed")
        return jsonify({"error": "Token generation failed."}), 502


@app.route("/api/get_jwt", methods=["GET"])
def get_jwt_compatibility():
    auth_error = _require_header_api_key()
    if auth_error:
        return auth_error

    access_token = request.args.get("access_token")
    uid = request.args.get("guest_uid")
    password = request.args.get("guest_password")
    dt.trace("route.get_jwt.params", uid=uid, password=password,
             access_token=access_token)
    if access_token and (uid or password):
        dt.trace("route.get_jwt.validation_failed",
                 reason="access_token and guest credentials both provided")
        return jsonify(
            {"success": False, "message": "Provide access_token or guest credentials, not both."}
        ), 400
    if not access_token and (not uid or not password):
        dt.trace("route.get_jwt.validation_failed",
                 reason="missing access_token or guest credentials")
        return jsonify(
            {"success": False, "message": "missing access_token (or guest_uid + guest_password)"}
        ), 400
    try:
        response = _token_response(access_token, uid, password)
        if not response.get("token"):
            dt.trace("route.get_jwt.no_token", result=response)
            return jsonify(
                {"success": False, "message": "unregistered or banned account."}
            ), 502
        dt.trace("route.get_jwt.success", result=response)
        return jsonify({"success": True, "BearerAuth": response["token"]})
    except ValueError as exc:
        dt.trace("route.error", outcome="value_error", **dt.exception_fields(exc))
        return jsonify({"success": False, "error": "INVALID_TOKEN"}), 400
    except UpstreamTimeoutError as exc:
        dt.trace("route.error", outcome="upstream_timeout", **dt.exception_fields(exc))
        return jsonify({"success": False, "message": "Upstream service timed out."}), 504
    except (UpstreamRequestError, InvalidMajorLoginResponse) as exc:
        dt.trace("route.error", outcome="invalid_upstream_response", **dt.exception_fields(exc))
        return jsonify({"success": False, "message": "Upstream login response was invalid."}), 502
    except Exception as exc:
        dt.trace("route.error", outcome="unhandled", **dt.exception_fields(exc))
        app.logger.exception("OB55 compatibility request failed")
        return jsonify({"success": False, "message": "Token generation failed."}), 502


# === Admin routes ===
def _admin_authorized():
    provided = request.headers.get("X-Admin-Key")
    authorized = provided == ADMIN_KEY
    dt.trace("admin.authorized_check", x_admin_key=provided,
             authorized=authorized)
    return authorized


@app.route("/v1/admin/create-key", methods=["POST"])
def create_key():
    if not _admin_authorized():
        dt.trace("admin.rejected", path=request.path)
        return jsonify({"error": "Unauthorized admin access."}), 401
    try:
        payload = _request_json_object() if request.is_json else {}
        duration_str = request.args.get("duration") or payload.get("duration")
        if isinstance(duration_str, bool) or not isinstance(duration_str, (str, int)):
            raise ValueError
        duration = int(duration_str)
    except (TypeError, ValueError) as exc:
        dt.trace("admin.create_key.invalid_duration",
                 **dt.exception_fields(exc))
        return jsonify({"error": "Invalid duration. Must be an integer representing days."}), 400
    if duration not in [1, 3, 7, 30]:
        dt.trace("admin.create_key.unsupported_duration", duration=duration)
        return jsonify({"error": "Invalid duration. Supported lifespans: 1, 3, 7, 30 days."}), 400
    dt.trace("admin.create_key.start", duration_days=duration)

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
        dt.trace("admin.create_key.db_inserted", new_key=new_key,
                 duration_days=duration,
                 expires_at=expires_at.isoformat())
    except Exception as exc:
        dt.trace("admin.create_key.db_error", **dt.exception_fields(exc))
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
        dt.trace("admin.rejected", path=request.path)
        return jsonify({"error": "Unauthorized admin access."}), 401
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT key, expires_at, created_at, status FROM api_keys ORDER BY created_at DESC"
            )
            rows = cur.fetchall()
        dt.trace(
            "admin.list_keys.db_result",
            count=len(rows),
            statuses=[row[3] for row in rows],
            keys=[dt.fingerprint(row[0]) for row in rows],
        )
    except Exception as exc:
        dt.trace("admin.list_keys.db_error", **dt.exception_fields(exc))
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
        dt.trace("admin.rejected", path=request.path)
        return jsonify({"error": "Unauthorized admin access."}), 401
    payload = _request_json_object() if request.is_json else {}
    target_key = request.args.get("key") or payload.get("key")
    dt.trace("admin.revoke_key.start", target_key=target_key)
    if not target_key:
        dt.trace("admin.revoke_key.missing_key")
        return jsonify({"error": "Missing key to revoke."}), 400

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE api_keys SET status = 'revoked' WHERE key = %s", (target_key,))
            rowcount = cur.rowcount
        conn.commit()
        dt.trace("admin.revoke_key.db_result", target_key=target_key,
                 rowcount=rowcount)
    except Exception as exc:
        dt.trace("admin.revoke_key.db_error", **dt.exception_fields(exc))
        conn.rollback()
        app.logger.exception("Failed to revoke API key")
        return jsonify({"error": "Database operation failed."}), 500
    finally:
        conn.close()
    if rowcount == 0:
        dt.trace("admin.revoke_key.not_found", target_key=target_key)
        return jsonify({"error": "Key not found."}), 404
    return jsonify({"status": "success", "message": "Key has been revoked."})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    dt.trace("startup.server_start", host="0.0.0.0", port=port)
    app.run(host="0.0.0.0", port=port)
