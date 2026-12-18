<p align="center">
  <img src="https://capsule-render.vercel.app/api?type=waving&color=gradient&height=180&section=header&text=FreeFire%20JWT%20API&fontSize=45&fontAlignY=35&animation=twinkling&fontColor=fff"/>
</p>

<p align="center">
  <a href="#"><img src="https://img.shields.io/badge/Flask-2.0+-black?style=for-the-badge&logo=flask"></a>
  <a href="#"><img src="https://img.shields.io/badge/Python-3.10+-blue?style=for-the-badge&logo=python"></a>
  <a href="#"><img src="https://img.shields.io/github/license/TSun-FreeFire/TSun-FF-JWT-API?style=for-the-badge&color=purple"></a>
  <a href="#"><img src="https://komarev.com/ghpvc/?username=tsunstudio-bancheck&label=Views&style=for-the-badge&color=brightgreen"></a>
</p>

# Free Fire JWT Token Fetcher — Free Fire JWT Generator API (OB56)

<p align="center">

**Free Fire JWT API** to **fetch / generate a Free Fire JWT token** from a guest account **UID + password** or from a Garena **access token**, using the official **Free Fire MajorLogin** flow. Built with Flask, **Protobuf** and **AES-128-CBC** encryption, with **live version discovery** so it keeps working after game updates (currently **OB56**, client `1.135.4`).

🌐 Live demo: **https://jwt.tsunstudio.me/** ·
📚 Full documentation: **[Project Wiki](https://github.com/TSun-FreeFire/TSun-FF-JWT-API/wiki)**

> Also known as: Free Fire JWT token fetcher · Free Fire JWT generator · Garena MajorLogin API · access token to JWT · guest UID password to JWT · Free Fire login token API.
</p>

---

<div align="center">

## 🚀 Features
</div>

✅ **Free Fire JWT token fetcher** — guest `uid` + `password` → JWT in one GET request
✅ **Access token to JWT** — convert an existing Garena access token into a Free Fire JWT
✅ **Official MajorLogin flow** — Garena OAuth guest token grant → Protobuf login payload → `MajorLogin`
✅ **Live version lookup** — client version, release version (OB56) and MajorLogin server discovered per request
✅ **Preferred platform first** — tries the account's main platform, then platforms 1–9
✅ **Nickname + region extraction** — `accountId`, `name`, region fields and `serverUrl` via `GetLoginData`
✅ **API key security** — master key + time-limited database keys (1/3/7/30 days) with an admin API
✅ **Secure upstream calls** — TLS verification on, login-host allowlist (SSRF protection), redirects disabled, passwords/API keys redacted from logs
✅ **Token caching**, built-in web dashboard, Docker + Vercel deployment, test suite

---

<div align="center">

## 🧠 How It Works
</div>

This API simulates the Free Fire login handshake by:
1. **Garena OAuth guest token grant** — JSON `POST` to `100067.connect.garena.com/api/v2/oauth/guest/token:grant` returns `access_token` + `open_id`.
2. **Live version lookup** — `version.ggwhitehawk.com/live/ver.php` returns the current client version, release version and MajorLogin `server_url` (validated against a login-domain allowlist).
3. **Protobuf + AES** — the login payload is built in code and encrypted with AES-128-CBC.
4. **MajorLogin** — encrypted payload is posted to `{server_url}/MajorLogin`; the `MajorLoginRes` response contains the account JWT.
5. **GetLoginData** — best-effort nickname lookup, then a clean JSON response.

Full step-by-step: **[Wiki — How It Works](https://github.com/TSun-FreeFire/TSun-FF-JWT-API/wiki/How-It-Works)**

---

<div align="center">

## 📂 Folder Structure
</div>

```
📦 TSun-FF-JWT-API
┣ 📜 app.py
┣ 📜 requirements.txt
┣ 📜 tests/
┣ 📜 templates/ + static/
┗ 📜 README.md
```

---

<div align="center">

## ⚙️ Installation
</div>

### Step 1 — Clone Repository
```bash
git clone https://github.com/TSun-FreeFire/TSun-FF-JWT-API.git
cd TSun-FF-JWT-API
```

### Step 2 — Install Dependencies

```bash
pip install -r requirements.txt
```

### Step 3 — Configure & Run Server

```bash
cp .env.example .env   # set VALID_API_KEY, ADMIN_KEY, DATABASE_URL
python app.py
```

Open http://127.0.0.1:5000/ for the dashboard. Details: **[Wiki — Getting Started](https://github.com/TSun-FreeFire/TSun-FF-JWT-API/wiki/Getting-Started)** · **[Configuration](https://github.com/TSun-FreeFire/TSun-FF-JWT-API/wiki/Configuration)** · **[Deployment (Docker / VPS / Vercel)](https://github.com/TSun-FreeFire/TSun-FF-JWT-API/wiki/Deployment)**

---

<div align="center">

## 🔑 Endpoint
</div>

### Fetch Free Fire JWT with guest UID + password

**GET /v1/auth/{apikey}?uid={uid}&password={password}**

### Convert access token to Free Fire JWT

**GET /v1/auth/{apikey}?access_token={access_token}**

Also available: `GET /token` and `GET /api/get_jwt` (API key via `X-API-Key` header), plus admin key management under `/v1/admin/...`.

**Example Response:**

```json
{
  "accountId": "1234567897",
  "name": "PlayerName",
  "agoraEnvironment": null,
  "ipRegion": "PK",
  "lockRegion": "PK",
  "notiRegion": "PK",
  "serverUrl": "https://clientbp.ggpolarbear.com",
  "accessToken": "f9596a1377d3daf61a",
  "token": "eyJhbGciOiJIUzI1NiIsInN2ciI6IjEiLCJ0eXAiOiJ...",
  "region": "PK",
  "status": "N/A",
  "uid": "12345678"
}
```

Full reference: **[Wiki — API Reference](https://github.com/TSun-FreeFire/TSun-FF-JWT-API/wiki/API-Reference)** · **[Admin API](https://github.com/TSun-FreeFire/TSun-FF-JWT-API/wiki/Admin-API)**

---

<div align="center">

## ❓ FAQ
</div>

**How do I get a Free Fire JWT token?**
Send your guest account UID and password (or a Garena access token) to `/v1/auth/{apikey}` and the API returns the JWT plus account ID, nickname, region and server URL.

**What is Free Fire MajorLogin?**
MajorLogin is Garena's login endpoint that exchanges an OAuth access token for the in-game JWT session token. This project reproduces that handshake exactly.

**Does it work on OB56 / after a game update?**
Yes — the client version, release version and MajorLogin server are fetched live from the game's version endpoint on every request, so updates are picked up automatically in most cases.

**Can I convert an access token to JWT without UID/password?**
Yes, use `?access_token=...` instead of `uid` + `password`.

**Is it free / open source?**
Yes, MIT licensed. Star the repo if it helps you ⭐

More answers: **[Wiki — Troubleshooting & FAQ](https://github.com/TSun-FreeFire/TSun-FF-JWT-API/wiki/Troubleshooting)** · **[Free Fire JWT FAQ](https://github.com/TSun-FreeFire/TSun-FF-JWT-API/wiki/Free-Fire-JWT-FAQ)**

---

<div align="center">

## 🛡️ Security Notes
</div>

* API key check prevents unauthorized access; never expose your `ADMIN_KEY`.
* Login data and tokens are only sent to known Garena login domains over verified HTTPS.
* Use only with accounts you own or are permitted to test. This is an unofficial project, not affiliated with Garena or Free Fire.

---

<div align="center">

## 🌍 Author
</div>

**Developed By:** [༯𝙎ค૯𝙀𝘿✘🫀](https://github.com/saeedx302)

**Team:** [TSun FreeFire](https://github.com/TSun-FreeFire)

---

<div align="center">

## 📜 License
</div>

This project is licensed under the **MIT License** — feel free to modify and share with credit.

---

<p align="center">
  <img src="https://capsule-render.vercel.app/api?type=waving&color=gradient&height=120&section=footer"/>
</p>

---
