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
        return
    try:
        response = httpx.get(CONFIG_URL, timeout=10.0)
        response.raise_for_status()
        config = response.json()
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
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


# === Template and cache ===

def _load_template() -> bytes:
    try:
        with open(TEMPLATE_FILE, "rb") as template_handle:
            template = template_handle.read()
        message = cast(Any, getattr(my_pb2, "GameData"))()
        message.ParseFromString(template)
    except (OSError, ValueError) as exc:
        raise RuntimeError("Invalid or missing OB55 template_gamedata.bin") from exc
    return template


RAW_TEMPLATE = _load_template()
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


# === OB55 protocol ===

def pad(data: bytes) -> bytes:
    pad_len = AES.block_size - len(data) % AES.block_size
    return data + bytes([pad_len] * pad_len)


def aes_encrypt(data: bytes) -> bytes:
    cipher = AES.new(MAIN_KEY, AES.MODE_CBC, MAIN_IV)
    return cipher.encrypt(pad(data))


def build_login_request(open_id: str, access_token: str) -> bytes:
    message = cast(Any, getattr(my_pb2, "GameData"))()
    message.ParseFromString(RAW_TEMPLATE)
    message.open_id = open_id
    message.access_token = access_token
    return message.SerializeToString()


def _raise_upstream_error(exc: Exception) -> None:
    if isinstance(exc, httpx.TimeoutException):
        raise UpstreamTimeoutError from exc
    if isinstance(exc, (httpx.HTTPStatusError, httpx.RequestError, json.JSONDecodeError)):
        raise UpstreamRequestError from exc
    raise UpstreamRequestError from exc


async def get_access_token(uid: str, password: str) -> tuple[str | None, str | None]:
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
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(TOKEN_GRANT_URL, data=data, headers=headers)
            response.raise_for_status()
            payload = response.json()
    except (httpx.TimeoutException, httpx.HTTPStatusError, httpx.RequestError, json.JSONDecodeError) as exc:
        _raise_upstream_error(exc)
    result = payload if isinstance(payload, dict) else {}
    access_token = result.get("access_token")
    open_id = result.get("open_id")
    return (
        access_token if isinstance(access_token, str) else None,
        open_id if isinstance(open_id, str) else None,
    )


async def inspect_access_token(access_token: str) -> dict[str, Any] | None:
    headers = {
        "User-Agent": "GarenaMSDK/4.0.44(SM-G998B ;Android 9;en;US;app 1.132.1 2019121229;)",
        "Connection": "close",
    }
    timeout = httpx.Timeout(REQUEST_TIMEOUT)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                TOKEN_INSPECT_URL,
                params={"app_id": "100067", "token": access_token},
                headers=headers,
            )
            response.raise_for_status()
            payload = response.json()
    except (httpx.TimeoutException, httpx.HTTPStatusError, httpx.RequestError, json.JSONDecodeError) as exc:
        _raise_upstream_error(exc)
    result = payload if isinstance(payload, dict) else {}
    open_id = result.get("open_id")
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
            return message.nickname.strip() or None
    return None


async def _fetch_login_data_nickname(
    encrypted_data: bytes, location: str | None, major_token: str | None
) -> str | None:
    if not location or not major_token:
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
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT)) as client:
            response = await client.post(
                f"{location.rstrip('/')}/GetLoginData",
                content=encrypted_data,
                headers=headers,
            )
            response.raise_for_status()
        if not response.content:
            return None
        return _extract_get_login_nickname(response.content)
    except (httpx.TimeoutException, httpx.RequestError, httpx.HTTPStatusError, InvalidMajorLoginResponse):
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
        return {
            "account_id": str(message.account_id),
            "region": message.region,
            "token": message.token,
            "location": message.url,
            "server_time": message.server_time,
            "aes_ak": message.aes_ak,
            "iv_i": message.iv_i,
        }
    raise InvalidMajorLoginResponse


async def send_major_login(open_id: str, access_token: str) -> dict[str, Any]:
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
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{MAJOR_LOGIN_URL}/MajorLogin",
                content=encrypted_data,
                headers=headers,
            )
            response.raise_for_status()
    except httpx.TimeoutException as exc:
        raise UpstreamTimeoutError from exc
    except httpx.HTTPStatusError as exc:
        app.logger.warning(
            "MajorLogin upstream returned HTTP %s (content_type=%s, bytes=%d)",
            exc.response.status_code,
            exc.response.headers.get("content-type", "unknown"),
            len(exc.response.content),
        )
        raise UpstreamRequestError from exc
    except httpx.RequestError as exc:
        raise UpstreamRequestError from exc

    content_type = response.headers.get("content-type", "unknown")
    content = response.content
    if not content:
        app.logger.warning("MajorLogin upstream returned an empty response (content_type=%s)", content_type)
        raise InvalidMajorLoginResponse
    try:
        result = _parse_major_login_response(content)
        nickname = await _fetch_login_data_nickname(
            encrypted_data,
            result.get("location") if isinstance(result.get("location"), str) else None,
            result.get("token") if isinstance(result.get("token"), str) else None,
        )
        if nickname:
            result["name"] = nickname
        return result
    except InvalidMajorLoginResponse:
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


async def generate_from_credentials(uid: str, password: str) -> dict[str, Any]:
    access_token, open_id = await get_access_token(uid, password)
    if not access_token or not open_id:
        raise ValueError("Guest token response was incomplete")
    return _normalize_result(await send_major_login(open_id, access_token), access_token, uid)


async def generate_from_access_token(access_token: str) -> dict[str, Any]:
    token_data = await inspect_access_token(access_token)
    if not token_data:
        raise ValueError("Access token is invalid")
    result = await send_major_login(
        token_data["open_id"], access_token
    )
    return _normalize_result(result, access_token, str(token_data.get("uid", "")))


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
        return jsonify(_token_response(access_token, uid, password))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except UpstreamTimeoutError:
        app.logger.warning("OB55 JWT generation timed out")
        return jsonify({"error": "Upstream service timed out."}), 504
    except (UpstreamRequestError, InvalidMajorLoginResponse):
        app.logger.warning("OB55 JWT generation received an invalid upstream response")
        return jsonify({"error": "Upstream login response was invalid."}), 502
    except Exception:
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
    if access_token and (uid or password):
        return jsonify({"error": "Provide access_token or uid/password, not both."}), 400
    try:
        response = _token_response(access_token, uid, password)
        return jsonify(response)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except UpstreamTimeoutError:
        return jsonify({"error": "Upstream service timed out."}), 504
    except (UpstreamRequestError, InvalidMajorLoginResponse):
        return jsonify({"error": "Upstream login response was invalid."}), 502
    except Exception:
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
        if not response.get("token"):
            return jsonify(
                {"success": False, "message": "unregistered or banned account."}
            ), 502
        return jsonify({"success": True, "BearerAuth": response["token"]})
    except ValueError:
        return jsonify({"success": False, "error": "INVALID_TOKEN"}), 400
    except UpstreamTimeoutError:
        return jsonify({"success": False, "message": "Upstream service timed out."}), 504
    except (UpstreamRequestError, InvalidMajorLoginResponse):
        return jsonify({"success": False, "message": "Upstream login response was invalid."}), 502
    except Exception:
        app.logger.exception("OB55 compatibility request failed")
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
