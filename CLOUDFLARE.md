# Can this project be deployed on Cloudflare "as is" like Vercel?

**Short answer:**

| Target | Works as-is? | Why |
| --- | --- | --- |
| Cloudflare **Workers / Pages Functions** (the direct Vercel equivalent) | ❌ **No** | Your app imports C extensions that cannot run in the Workers Python runtime |
| Cloudflare **Containers** | ✅ **Yes, essentially** | It runs your existing `Dockerfile`. Requires the Workers **Paid** plan ($5/month) |

If "as is" matters most, use **Cloudflare Containers** — see
[Deploy it](#deploy-it-cloudflare-containers-step-by-step). The rest of this
file explains why Workers/Pages cannot take this app, what it costs, and what
the alternative (a full rewrite) would involve.

---

## 1. Why Workers / Pages cannot run this app as-is

Cloudflare Workers do not run CPython. Python Workers run **Pyodide** (CPython
compiled to WebAssembly), and per Cloudflare's own docs they support only
*"pure and PyEmscripten Python packages"*. Anything with a native C extension
that has no WebAssembly build simply cannot be imported.

Your `app.py` needs:

| Import | Kind of package | Runs on Workers? |
| --- | --- | --- |
| `psycopg2` (`psycopg2-binary`) | C extension linking `libpq` | ❌ No WASM build |
| `Crypto.Cipher.AES` (`pycryptodome`) | C extension | ❌ No WASM build |
| `httpx` | Pure Python, but opens real TCP sockets | ❌ Workers only expose the JS `fetch` API, not raw sockets |
| `flask` | Pure Python WSGI | ⚠️ Imports, but needs rewriting around `WorkerEntrypoint` |
| `google.protobuf` | Has a pure-Python fallback | ⚠️ Partially |

So the deploy fails on the first line that matters — not on a config tweak.
On top of that, the **Workers Free** plan allows only **10 ms of CPU time per
request** and **128 MB** of memory, while a token request does AES-CBC
encryption, protobuf serialisation, JSON parsing and a Postgres round trip.

**Cloudflare Pages is not an escape hatch either:** Pages Functions *are*
Workers and inherit the same runtime. Pages could host your `templates/` and
`static/` folder for free, but not `app.py`.

---

## 2. What *is* near drop-in: Cloudflare Containers

Cloudflare Containers run your Docker image on Cloudflare's edge with a full
Linux userland, so `psycopg2`, `pycryptodome` and `httpx` all work exactly as
they do today. Your `Dockerfile` becomes the deployment artifact — the
application code is not rewritten.

The trade-offs you must accept:

* **Paid plan required.** Containers are "Available on Workers Paid plan" only
  ($5 USD/month minimum). There is no free tier.
* **Docker must be running locally** when you deploy; `wrangler deploy` builds
  and pushes the image for you.
* **A container is only reachable through a Durable Object.** That is why this
  repo now ships `cloudflare/worker.js` — a thin proxy, not a rewrite.
* **Disk is ephemeral** and instances scale to zero. This is fine here: the
  OB55 template is baked into the image and the database is external (Neon).
* **Cold starts exist.** A sleeping container has to boot before the first
  request after idle is answered.

---

## 3. Files added for this deployment

```
wrangler.jsonc          # Container + Durable Object + Worker config
cloudflare/worker.js    # Durable Object that starts the container and proxies to it
CLOUDFLARE.md           # this file
```

`cloudflare/worker.js` does four things:

1. Starts the container with `enableInternet: true` so it can reach the Garena
   login endpoints and your Neon Postgres instance.
2. Passes every string-valued Worker variable/secret into the container process
   as environment variables (so `VALID_API_KEY`, `ADMIN_KEY`, `DATABASE_URL`
   keep working unchanged).
3. Polls `/healthz` until Flask is actually serving, so no request is forwarded
   into a half-started process.
4. Forwards the original request, headers and body, and returns the response
   untouched.

---

## 4. Deploy it (Cloudflare Containers), step by step

### 4.1 Prerequisites

* A Cloudflare account upgraded to the **Workers Paid** plan ($5/month).
* **Docker running locally** — verify with `docker info`.
* Node.js installed.

### 4.2 Install Wrangler and log in

```bash
npm install --save-dev wrangler   # use 4.136.0 or later
npx wrangler login
```

### 4.3 Set the secrets

These are the same three values your `.env` already uses. They are read by the
Worker and forwarded into the container by `cloudflare/worker.js`:

```bash
npx wrangler secret put VALID_API_KEY
npx wrangler secret put ADMIN_KEY
npx wrangler secret put DATABASE_URL
```

> Use the **Neon pooled** connection string (the one with `-pooler` in the
> hostname) and keep `?sslmode=require` on the end.

### 4.4 Deploy

```bash
npx wrangler deploy
```

Wrangler builds `./Dockerfile`, pushes the image to the Cloudflare Registry,
uploads the Worker and updates the container instances.

> **Wait a few minutes after the very first deploy.** Cloudflare's docs are
explicit: the Worker URL can start responding while containers are still being
provisioned, and calls into the container will error until that finishes.

### 4.5 Verify

```bash
curl https://tsun-ff-jwt-api.<your-subdomain>.workers.dev/healthz
# {"status":"ok"}

curl "https://tsun-ff-jwt-api.<your-subdomain>.workers.dev/v1/auth/YOUR_API_KEY?uid=12345678&password=XXXX"
```

Useful commands:

```bash
npx wrangler containers list          # instance status
npx wrangler containers images list   # pushed images
npx wrangler tail                     # live logs (Worker + container)
```

### 4.6 If a dashboard asks for a "Build command"

**There isn't one — leave it empty.**

This project has no build step: there is no `package.json`, no bundler and no
compile stage. The only "build" is installing `requirements.txt`, and `pip` does
that **inside the Docker image**, which `wrangler deploy` builds for you. Adding
a build command would only add a step that can fail.

If you connect the repo through **Workers Builds** (Cloudflare's Git CI), the
settings are:

| Field | Value |
| --- | --- |
| Root directory | `/` — the repo root, where `wrangler.jsonc` and `Dockerfile` live |
| **Build command** | *(leave empty)* |
| **Deploy command** | `npx wrangler deploy` |

Two warnings from Cloudflare's own docs:

* The **non-production branch** deploy command defaults to
  `npx wrangler versions upload`, which uploads Worker code only — it does *not*
  publish a new container image or roll out instances. Do not use it to test a
  container change from a feature branch against your production Worker.
* Keep `wrangler.jsonc` and `Dockerfile` inside the Workers Builds root
  directory, or the deploy cannot find them.

### 4.7 ``Update your Wrangler configuration to keep deployments in sync``

Cloudflare shows this notice when the Worker's settings in the **dashboard**
differ from `wrangler.jsonc` in the **repo**. It means the two sides disagree,
not that anything is broken yet.

**Resolve it in the direction of the repo, not the dashboard.** `wrangler deploy`
applies what is written in `wrangler.jsonc`, so anything you set only in the
dashboard is overwritten on the next deploy. Once the file in the repo is
correct, stop editing bindings, vars and the compatibility date in the UI and
the notice stops appearing.

> **If the notice offers you `"vars": {}`, do not paste that in.** An empty
> object would drop `CONTAINER_POOL_SIZE`, `CONTAINER_IDLE_TIMEOUT_MS`,
> `WEB_CONCURRENCY` and `WEB_THREADS`. The code has safe fallbacks for all four,
> so nothing would crash - you would just silently lose control of container
> warm-up and pool size. An empty `vars` means the dashboard sees no variables,
> which is expected while the deployed Worker is still the static-only build
> from before the config landed on `main`.

The vars this project declares, all non-secret:

| Var | Default | Read by |
| --- | --- | --- |
| `CONTAINER_POOL_SIZE` | `1` | the Worker, to pick an instance |
| `CONTAINER_IDLE_TIMEOUT_MS` | `1800000` | the Durable Object, to keep the container warm |
| `WEB_CONCURRENCY` | `2` | gunicorn inside the container |
| `WEB_THREADS` | `8` | gunicorn inside the container |

#### Secrets are the one exception

Secrets are **not** stored in `wrangler.jsonc`, and they survive deploys. Set
them once:

```bash
npx wrangler secret put VALID_API_KEY
npx wrangler secret put ADMIN_KEY
npx wrangler secret put DATABASE_URL
```

> ⚠️ **Never put these three in `vars`.** `wrangler.jsonc` is committed to git,
> so doing that publishes your Neon connection string and API keys in the
> repository, and they would also appear in plain text in the Cloudflare
> dashboard.

`cloudflare/worker.js` forwards **both** vars and secrets into the container as
environment variables, so Flask reads them exactly as it reads your `.env` and
no application code has to change.

---

## 5. What it costs

The $5/month Workers Paid plan includes, per month:

| Resource | Included | Overage |
| --- | --- | --- |
| Worker requests | 10 million | +$0.30 per million |
| Worker CPU time | 30 million ms | +$0.02 per million ms |
| Container memory | 25 GiB-hours | +$0.0000025 per GiB-second |
| Container CPU | 375 vCPU-minutes | +$0.000020 per vCPU-second |
| Container disk | 200 GB-hours | +$0.00000007 per GB-second |
| Egress (NA/EU) | 1 TB | +$0.025/GB |
| Egress (Oceania/Korea/Taiwan) | 500 GB | +$0.05/GB |
| Egress (elsewhere) | 500 GB | +$0.04/GB |

Container usage is billed **for every 10 ms the instance is actively running**.
Billing starts when a request reaches the container and stops when it goes to
sleep, so idle time is free but a permanently warm container is not.

### Instance types

| Type | vCPU | Memory | Disk |
| --- | --- | --- | --- |
| `lite` | 1/16 | 256 MiB | 2 GB |
| `basic` *(set in `wrangler.jsonc`)* | 1/4 | 1 GiB | 4 GB |
| `standard-1` | 1/2 | 4 GiB | 8 GB |
| `standard-2` | 1 | 6 GiB | 12 GB |
| `standard-3` | 2 | 8 GiB | 16 GB |
| `standard-4` | 4 | 12 GiB | 20 GB |

**The cost driver is container uptime, not request count.** With
`CONTAINER_IDLE_TIMEOUT_MS` at 30 minutes, a `basic` instance that stays warm
through a busy day is the thing to watch. If you want the cheapest possible
setup, lower it (e.g. `600000` = 10 minutes) and accept more cold starts.

---

## 6. Tuning knobs (all in `wrangler.jsonc` → `vars`)

| Variable | Default | Meaning |
| --- | --- | --- |
| `CONTAINER_POOL_SIZE` | `1` | Instances to spread requests over. `1` keeps your in-process token cache and one warm container working in your favour. |
| `CONTAINER_IDLE_TIMEOUT_MS` | `1800000` | How long a container stays warm after its last request (30 min). |
| `WEB_CONCURRENCY` | `2` | gunicorn worker processes inside the container. |
| `WEB_THREADS` | `8` | Threads per gunicorn worker. |

---

## 7. Gotchas specific to this app

* **Outbound internet is mandatory.** The container must reach
  `100067.connect.garena.com`, `loginbp.ppmainecoonghj.com` and Neon.
  `cloudflare/worker.js` sets `enableInternet: true`; do not turn it off.
* **`psycopg2.connect()` opens a new connection per API-key check.** That was
  already true on Vercel, but on a long-lived container it means a full
  TCP + TLS handshake to Neon on every request. If latency matters, add a
  connection pool (`psycopg2.pool.SimpleConnectionPool`) or route Postgres
  through Cloudflare Hyperdrive.
* **Don't poll `/healthz` aggressively** from an uptime monitor. It is
  forwarded to the container, so frequent probes keep the container awake and
  billable. Probe every 5+ minutes, or not at all.
* **`max_instances` defaults to 20.** It is pinned to `3` in `wrangler.jsonc` to
  act as a spend guard.
* **The frontend still runs through Flask.** `templates/index.html` and
  `static/` are served by the container. If you want them free and unlimited,
  move them to Workers Static Assets and let only `/v1/*`, `/token` and
  `/api/*` hit the container.

---

## 8. The alternative: a native Worker (no container)

If paying $5/month or running a container is unattractive, the app can be
ported to a pure JavaScript/TypeScript Worker. That is a **rewrite of the whole
request path**, not a config change, but the mapping is clean:

| Today (Python) | Native Worker equivalent |
| --- | --- |
| `httpx.AsyncClient` | the built-in `fetch()` |
| `AES.new(MAIN_KEY, AES.MODE_CBC, MAIN_IV)` + manual PKCS#7 padding | `crypto.subtle.encrypt({ name: "AES-CBC", iv }, key, data)` — WebCrypto applies PKCS#7 padding itself, so `pad()` disappears |
| `my_pb2` / `output_pb2` | `protobufjs` or `ts-proto` generated from the same `.proto` files |
| `psycopg2` | Cloudflare **Hyperdrive** + a Postgres driver (`pg` or `postgres`) |
| Flask routes | a `fetch` handler with a small router |

Notes if you attempt it:

* The repo currently ships only the **generated** `my_pb2.py` / `output_pb2.py`,
  not the source `.proto` files. You will need those to generate the JS/TS
  bindings (the README's folder structure mentions `FreeFire.proto`).
* The Workers **Free** plan's 10 ms CPU limit is probably too tight for
  AES + protobuf + JSON per request, so you would likely still want the Paid
  plan — you would just be paying for Workers instead of a container.
* In exchange you get near-instant cold starts, no container bill, and the
  ability to serve the static frontend for free and unlimited.

---

## 9. Two real bugs this change also fixed

Both of these only appear when the app runs behind **gunicorn inside a
container** (your Docker/VPS path), not on Vercel, which is why they went
unnoticed. Both would have broken the Cloudflare Containers deployment.

### 9.1 `worker_class = "gevent"` broke every concurrent request

`app.py` calls `asyncio.run()` once per request (`_run()`). Gunicorn's gevent
worker monkey-patches the standard library and runs a gevent hub, so as soon as
**two requests overlap** the call raises:

```
RuntimeError: asyncio.run() cannot be called from a running event loop
```

Measured with a 20-way concurrent load against a gunicorn worker running this
same `asyncio.run()` + `httpx` pattern:

| `worker_class` | Requests answered |
| --- | --- |
| `gevent` | **6 / 60** ❌ |
| `gthread` | **60 / 60** ✅ |

The default is now `gthread`. `WORKER_CLASS=gevent` still works as an override
if you ever remove the per-request `asyncio.run()`.

### 9.2 Worker count was sized from the *host's* core count

The old `gunicorn.conf.py` used:

```python
workers = multiprocessing.cpu_count() * 2 + 1
```

Inside a container that reports the **host** CPU count, not the CPU the
container is allowed to use. On the machine this was tested on,
`multiprocessing.cpu_count()` returns **180**, so gunicorn would try to fork
**361 workers** — instant OOM on a 1 GiB container instance.

`gunicorn.conf.py` now reads the cgroup v2/v1 CPU quota (falling back to
`sched_getaffinity`), caps the pool at 8, and honours `WEB_CONCURRENCY`:

```
effective_cpus=4.0  →  workers=8    (auto, capped)
WEB_CONCURRENCY=2   →  workers=2    (explicit wins)
```

### 9.3 Smaller fixes

* `gunicorn.conf.py` binds `0.0.0.0:$PORT` (default `8077`) instead of a
  hard-coded port.
* `app.py` gained `GET /healthz`, used by the container readiness check and by
  `docker-compose.yml`.
* `requirements.txt` gained `packaging`, which gunicorn's gevent worker imports
  but does not declare. It was only present by accident, as a dependency of
  `pytest`.

---

## 10. Vercel vs Cloudflare: what will actually limit you

Nothing on Cloudflare is capped by "function invocations" the way a Vercel
Hobby plan is. The limits that will bite are different:

| | Cloudflare Workers Free | Cloudflare Workers Paid ($5/mo) |
| --- | --- | --- |
| Requests | 100,000 / day | 10 million / month included, then $0.30/million |
| CPU time per request | **10 ms** | 30 s default, up to 5 min |
| Memory | 128 MB | 128 MB |
| Containers | ❌ not available | ✅ included, metered per 10 ms |
| Static assets | free and unlimited | free and unlimited |

For this app, the realistic ceiling is **container uptime and egress**, not
requests: a warm `basic` container costs roughly 1 GiB of billed memory while it
is running, and every login flow makes several outbound calls to Garena.

---

## 11. Recommendation

1. **If you want it working this week with no rewrite:** upgrade to Workers Paid
   and run `npx wrangler deploy`. Sections 4–7 are the whole procedure.
2. **If you want to avoid the $5/month and the container bill:** port the request
   path to a native Worker (section 8). Budget real time for it — the AES and
   protobuf pieces are mechanical, but the Postgres layer and routing are not.
3. **If you just need headroom today:** the two gunicorn fixes in section 9 make
   the existing Docker/VPS deployment correct under load, which may be enough on
   its own.

---

## 12. Troubleshooting: the deploy fails on the last step

### `A request to the Cloudflare API (/accounts/<id>/containers/me) failed`

This is the **final** call of `wrangler deploy`, after the image is built, the
Worker is uploaded and the bindings are printed. Wrangler uses it to read your
account's container entitlement (the per-deployment vCPU / memory / disk
limits) before it will create the container application.

If the log looks like this, then **everything this repo controls worked**:

```
Total Upload: 3.51 KiB / gzip: 1.51 KiB
Durable Object exports reconciliation:
  Created: Backend
Your Worker has access to the following bindings:
  env.BACKEND (Backend)                          Durable Object
  env.CONTAINER_POOL_SIZE ("1")                  Environment Variable
  env.CONTAINER_IDLE_TIMEOUT_MS ("1800000")      Environment Variable
  env.WEB_CONCURRENCY ("2")                      Environment Variable
  env.WEB_THREADS ("8")                          Environment Variable
The following containers are available:
- tsun-ff-jwt-api-backend (/opt/buildhome/repo/Dockerfile)
Uploaded tsun-ff-jwt-api (0.99 sec)
✘ [ERROR] A request to the Cloudflare API (/accounts/.../containers/me) failed.
```

The image built, the Worker deployed, the Durable Object was created and all
four vars arrived. The only thing that failed is the **account entitlement
check**, which means the account is not allowed to run Containers.

**Check these two things, in order:**

1. **The account must be on the Workers Paid plan ($5/month).** Containers are
   not available on the Workers Free plan. Check under **Workers & Pages →
   Plans** in the dashboard.
2. **Containers must be enabled for the account.** In the dashboard, **Workers
   & Pages → Containers** should exist in the sidebar. If it does not, the
   feature has not been enabled for the account yet.

You can also confirm the entitlement directly, with an API token that has
account read access:

```bash
curl -s -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" \
  "https://api.cloudflare.com/client/v4/accounts/$CLOUDFLARE_ACCOUNT_ID/containers/me"
```

A healthy response returns your account limits. A 403 or 404 here is the same
failure the build hit. Retry the deploy once the plan is correct; a single
transient API failure is also possible, so re-running the build once costs
nothing.

### The container starts but every request 502s

Almost always a missing secret. `app.py` raises at import time when
`VALID_API_KEY`, `ADMIN_KEY` or `DATABASE_URL` is absent, so the container
crashes before it can answer `/healthz` and the Worker's readiness check times
out.

```bash
npx wrangler secret put VALID_API_KEY
npx wrangler secret put ADMIN_KEY
npx wrangler secret put DATABASE_URL
npx wrangler deploy
```
