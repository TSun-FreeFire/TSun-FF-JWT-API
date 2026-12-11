<p align="center">
  <img src="https://capsule-render.vercel.app/api?type=waving&color=gradient&height=180&section=header&text=FreeFire%20JWT%20API&fontSize=45&fontAlignY=35&animation=twinkling&fontColor=fff"/>
</p>

<p align="center">
  <a href="#"><img src="https://img.shields.io/badge/Flask-2.0+-black?style=for-the-badge&logo=flask"></a>
  <a href="#"><img src="https://img.shields.io/badge/Python-3.10+-blue?style=for-the-badge&logo=python"></a>
  <a href="#"><img src="https://img.shields.io/github/license/tsunstudio/freefire-bancheck?style=for-the-badge&color=purple"></a>
  <a href="#"><img src="https://komarev.com/ghpvc/?username=tsunstudio-bancheck&label=Views&style=for-the-badge&color=brightgreen"></a>
</p>

---

<p align="center">

A lightweight, asynchronous Flask-based API that emulates Free Fire’s login process to return account ***JWT Token*** in real-time.  
Built using **Protobuf**, **AES encryption**, and **async HTTPX** for maximum accuracy and performance.
</p>

---

<div align="center">

## 🚀 Features
</div>

✅ AES-Encrypted Login Request  
✅ Protobuf Parsing (LoginRes)  
✅ Region, Token, and Ban Info Extraction  
✅ Best-effort in-game nickname enrichment via GetLoginData
✅ Fast Async I/O with `httpx`  
✅ Built-in API Key Security  
✅ Clean JSON Response  

---
<div align="center">

## 🧠 How It Works
</div>

This API simulates the Free Fire login handshake by:
1. Requesting a Garena OAuth token using provided credentials.
2. Building an encrypted protobuf payload.
3. Sending the payload to the official Garena login server.
4. Decoding and returning the structured response as JSON.

---

## 📂 Folder Structure

```

📦 FreeFire-JWT-API
┣ 📜 app.py
┣ 📜 FreeFire.proto
┣ 📜 requirements.txt
┗ 📜 README.md

````

---

## ⚙️ Installation

### Step 1 — Clone Repository
```bash
git clone https://github.com/TSun-FreeFire/TSun-FF-JWT-API.git
cd TSun-FF-JWT-API
````

### Step 2 — Install Dependencies

```bash
pip install flask httpx pycryptodome protobuf
```

### Step 3 — Run Server

```bash
python app.py
```

---

## 🔑 Endpoint

### **GET /v1/auth/{apikey}?uid={uid}&password={password}**

**Example Request:**

```
http://127.0.0.1:5000/v1/auth/tsun?uid=12345678&password=754NCUB3ZYJNAX1OI24B
```

**Example Response:**

```json
{
  "accessToken": "f9596a1377d3daf61a",
  "accountId": "1234567897",
  "name": "PlayerName",
  "agoraEnvironment": "live",
  "ipRegion": "PK",
  "lockRegion": "PK",
  "notiRegion": "SG",
  "serverUrl": "https://clientbp.ggpolarbear.com",
  "token": "eyJhbGciOiJIUzI1NiIsInN2ciI6IjEiLCJ0eXAiOiJ"
}
```

**Error Responses:**

```json
{
  "error": "Error parsing message with type 'LoginRes'"
}
```

```json
{
  "error": "Invalid format. Use uid={uid}&password={password}"
}
```

---

## 🧩 Environment Variables (Optional)

You can modify the following in `app.py`:

```python
VALID_API_KEY = "tsun"  #Line:33
RELEASEVERSION = "OB55" #Line:32
```

---

## 🛡️ Security Notes

* API key check prevents unauthorized access.
* Use in a secure environment only (localhost or private server).
* Do **not** expose Garena credentials publicly.

---

## 🐛 Debug Branch

This branch is the same API as `main` — same routes, same status codes,
same default JSON responses — with one change: **every call shows
everything that is happening**, step by step.

Each request gets a `trace_id`, and every step is logged to the server
console as one structured line:

```text
[DEBUG-TRACE] trace_id=ab12cd34 step=1 +0ms event=request.incoming {"method": "GET", "path": "/v1/auth/<redacted>", ...}
[DEBUG-TRACE] trace_id=ab12cd34 step=4 +3ms event=cache.miss {...}
[DEBUG-TRACE] trace_id=ab12cd34 step=6 +5ms event=upstream.request {"name": "guest_token_grant", "method": "POST", "url": "https://100067.connect.garena.com/oauth/guest/token/grant", ...}
[DEBUG-TRACE] trace_id=ab12cd34 step=7 +212ms event=upstream.response {"name": "guest_token_grant", "status": 200, ...}
[DEBUG-TRACE] trace_id=ab12cd34 step=9 +215ms event=upstream.request {"name": "major_login", ...}
[DEBUG-TRACE] trace_id=ab12cd34 step=12 +430ms event=major_login.parsed {"region": "PK", "location": "https://...", ...}
[DEBUG-TRACE] trace_id=ab12cd34 step=16 +455ms event=request.outgoing {"status": 200, ...}
```

Traced for every call: the incoming request (method, path, query,
headers), API-key / admin validation outcome, cache hit/miss/expired,
**every outbound Garena call** (remote config, guest token grant, token
inspect, MajorLogin, GetLoginData) with URL, headers, payload, status,
response and timing, protobuf build + AES sizes, MajorLogin parse
result, nickname extraction, result normalization, admin DB operations,
and exactly which step failed when something goes wrong. Startup
(config, template, database init) is traced too.

### See the trace inside the response

Add `?debug=1` to any JSON endpoint (or send header `X-Debug-Trace: 1`)
and the same events come back in the response under `_debug`:

```text
GET /v1/auth/{apikey}?uid={uid}&password={password}&debug=1
```

```json
{
  "accountId": "1234567897",
  "token": "eyJ...",
  "_debug": {
    "trace_id": "ab12cd34",
    "events": [
      {"step": 1, "elapsed_ms": 0, "event": "request.incoming", "...": "..."},
      {"step": 2, "elapsed_ms": 1, "event": "auth.validate_start", "...": "..."}
    ]
  }
}
```

Without `?debug=1` the response is exactly like `main` — no `_debug`.

### Turn tracing off

Tracing is **on by default on this branch**. Set `DEBUG_TRACE=0`
(or `false` / `no`) in the environment to switch it off.

### Secrets stay secret

Passwords, API keys, admin keys, access tokens and JWTs are **never**
printed — not in logs, not in `_debug`. They appear only as length +
short SHA-256 fingerprint, e.g.
`{"redacted": true, "present": true, "len": 32, "sha256": "9f2c41ab07e1"}`,
so you can still tell whether two steps used the same value. Binary
protobuf responses are shown as byte length + fingerprint, never as a
raw dump (they contain the JWT in plain text).

> ⚠️ Debug logs still contain UIDs, IP addresses, regions and server
> URLs. Do not share them publicly, and do not run this branch as your
> production deployment — it is for debugging. Use `main` in production.

---

## 🌍 Author

**Developed By:** [༯𝙎ค૯𝙀𝘿✘🫀](https://github.com/saeedx302)

**Team:** [TSun FreeFire](https://github.com/TSun-FreeFire)

---

## 📜 License

This project is licensed under the **MIT License** — feel free to modify and share with credit.

---

<p align="center">
  <img src="https://capsule-render.vercel.app/api?type=waving&color=gradient&height=120&section=footer"/>
</p>

---