# FreeFire JWT API — OB55

A Flask API for the Free Fire OB55 login handshake. It obtains a Garena guest access token, builds the OB55 `GameData` protobuf from the supplied template, encrypts it with AES-CBC, sends `MajorLogin`, and parses the `Lokesh` protobuf response.

## Features

- OB55 `GameData` and `Lokesh` protobuf support
- Template-backed security/device fields from `template_gamedata.bin`
- AES-CBC encrypted MajorLogin requests
- UID/password and existing access-token flows
- Backward-compatible `/v1/auth/<api-key>` endpoint
- Protected `/token` and `/api/get_jwt` compatibility endpoints
- PostgreSQL API-key creation, listing, expiry, and revocation
- Bounded in-memory caching with one-way cache keys
- Sanitized client errors; credentials, access tokens, and JWTs are not logged
- Gunicorn, Docker, and Vercel-compatible Flask deployment

## API

### Legacy-compatible endpoint

```text
GET /v1/auth/{api_key}?uid={uid}&password={password}
GET /v1/auth/{api_key}?access_token={access_token}
```

The master API key or an active PostgreSQL-issued key is required in the path. A successful response includes the legacy fields `accountId`, `serverUrl`, `accessToken`, and `token`, plus OB55 metadata.

### OB55 compatibility endpoint

```text
GET /token?uid={uid}&password={password}
GET /token?access_token={access_token}
```

Send the API key in a header:

```text
X-API-Key: <your-api-key>
```

### External caller compatibility

```text
GET /api/get_jwt?guest_uid={uid}&guest_password={password}
GET /api/get_jwt?access_token={access_token}
```

This endpoint also requires `X-API-Key` and returns:

```json
{
  "success": true,
  "BearerAuth": "<jwt>"
}
```

### Admin endpoints

All admin endpoints are `POST` and require the `X-Admin-Key` header:

```text
POST /v1/admin/create-key?duration=1|3|7|30
POST /v1/admin/list-keys
POST /v1/admin/revoke-key?key=<api-key>
```

Admin request failures return generic messages and never expose database exception details.

## Configuration

Required environment variables:

```text
VALID_API_KEY=<master API key>
ADMIN_KEY=<admin secret>
DATABASE_URL=<PostgreSQL connection URL>
```

Optional variables:

```text
RELEASEVERSION=OB55
MAJOR_LOGIN_URL=https://loginbp.ppmainecoonghj.com
TOKEN_GRANT_URL=https://100067.connect.garena.com/oauth/guest/token/grant
TOKEN_INSPECT_URL=https://100067.connect.garena.com/oauth/token/inspect
UPSTREAM_TIMEOUT=15
TOKEN_CACHE_TTL=25200
TOKEN_CACHE_ENABLED=1
CONFIG_URL=<optional JSON runtime configuration URL>
PORT=5000
```

`CONFIG_URL`, when set, may provide `RELEASEVERSION` and `MAJOR_LOGIN_URL`. Keep it under your control and serve it over HTTPS.

## Local setup

```bash
python -m venv .venv
.venv/Scripts/activate       # Windows
# source .venv/bin/activate  # Linux/macOS
pip install -r requirements.txt
python -m pytest -q
python app.py
```

The Docker/Gunicorn deployment listens on the port configured by `gunicorn.conf.py` (8077 in the included deployment files). The direct development server defaults to port 5000.

## Repository files

```text
app.py                 Flask API and OB55 client
my_pb2.py              OB55 GameData protobuf module
output_pb2.py          OB55 Lokesh response protobuf module
template_gamedata.bin   OB55 request template
requirements.txt       Runtime and test dependencies
tests/test_app.py      Mocked protocol and route regression tests
```

## Security notes

- Never put Garena credentials, API keys, or access tokens in source control.
- Use HTTPS at the reverse proxy in production.
- The compatibility endpoints intentionally require `X-API-Key`; the unauthenticated reference behavior is not enabled.
- The cache uses SHA-256 digests rather than raw credentials as keys and only caches responses containing a token.
- Live Garena requests are not made by the test suite; test network behavior with mocks.

## License

MIT License. See the repository history for attribution.
