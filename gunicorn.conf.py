"""Gunicorn configuration.

Worker count and worker class both matter a lot when this image runs inside a
container (Docker, docker-compose or Cloudflare Containers), so both are
derived from the resources actually granted to the container instead of the
host's core count.
"""

import os


def _cgroup_cpu_quota() -> float | None:
    """Return the CPU budget enforced by cgroup v2/v1, if one is set."""
    # cgroup v2
    try:
        with open("/sys/fs/cgroup/cpu.max", encoding="utf-8") as handle:
            quota, period = handle.read().split()
        if quota != "max" and int(period) > 0:
            return max(1.0, int(quota) / int(period))
    except (OSError, ValueError):
        pass

    # cgroup v1
    try:
        with open(
            "/sys/fs/cgroup/cpu/cpu.cfs_quota_us", encoding="utf-8"
        ) as handle:
            quota = int(handle.read().strip())
        with open(
            "/sys/fs/cgroup/cpu/cpu.cfs_period_us", encoding="utf-8"
        ) as handle:
            period = int(handle.read().strip())
        if quota > 0 and period > 0:
            return max(1.0, quota / period)
    except (OSError, ValueError):
        pass

    return None


def _available_cpus() -> float:
    """CPUs this process may actually use, not the host's core count."""
    quota = _cgroup_cpu_quota()
    if quota is not None:
        return quota
    try:
        return float(len(os.sched_getaffinity(0)))
    except AttributeError:
        return float(os.cpu_count() or 1)


def _worker_count() -> int:
    """Size the pool from the container's CPU budget, with a hard ceiling.

    ``multiprocessing.cpu_count()`` reports the *host* cores. Inside a 1/4 vCPU
    container on a big host that is easily 100+, which would fork hundreds of
    workers and OOM the instance. Cap it and let WEB_CONCURRENCY override.
    """
    explicit = os.environ.get("WEB_CONCURRENCY", "").strip()
    if explicit.isdigit() and int(explicit) > 0:
        return int(explicit)
    return max(1, min(int(_available_cpus() * 2 + 1), 8))


bind = f"0.0.0.0:{os.environ.get('PORT', '8077')}"
workers = _worker_count()
threads = int(os.environ.get("WEB_THREADS", "8"))

# Keep "gthread" as the default.
#
# app.py calls ``asyncio.run()`` once per request. Gunicorn's gevent worker
# monkey-patches the standard library and runs a gevent hub, so as soon as two
# requests overlap it raises "RuntimeError: asyncio.run() cannot be called from
# a running event loop". Measured with 20-way concurrency: gevent answered
# 6/60 requests, gthread answered 60/60. Override with WORKER_CLASS only if you
# also remove the per-request asyncio.run().
worker_class = os.environ.get("WORKER_CLASS", "gthread")

# Only used by the gevent/eventlet workers.
worker_connections = 500

timeout = 120
graceful_timeout = 30
keepalive = 5
accesslog = "-"
errorlog = "-"
loglevel = os.environ.get("LOG_LEVEL", "info").lower()
proc_name = "tsun-ff-jwt-api"
limit_request_line = 8190
limit_request_fields = 100
limit_request_field_size = 8190
preload_app = True
max_requests = 5000
max_requests_jitter = 500
