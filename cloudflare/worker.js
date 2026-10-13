/**
 * Cloudflare Containers front end for the TSun FF JWT API.
 *
 * This Worker does no FreeFire work of its own. A Cloudflare Container can only
 * be reached through a Durable Object, so every request is forwarded unchanged
 * to the Flask app running inside the image built from ./Dockerfile.
 *
 * Deploy with `npx wrangler deploy`. See CLOUDFLARE.md for the full walkthrough.
 */

import { DurableObject } from "cloudflare:workers";

/** Port gunicorn listens on inside the container (Dockerfile / gunicorn.conf.py). */
const CONTAINER_PORT = 8077;

/** Cheap endpoint the Flask app exposes for readiness checks. */
const HEALTH_PATH = "/healthz";

const DEFAULT_POOL_SIZE = 1;
const DEFAULT_IDLE_TIMEOUT_MS = 30 * 60 * 1000;

/** How long to wait for the container to answer /healthz before giving up. */
const READY_ATTEMPTS = 300;
const READY_INTERVAL_MS = 200;

function positiveInt(value, fallback) {
	const parsed = Number.parseInt(value ?? "", 10);
	return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

export class Backend extends DurableObject {
	constructor(ctx, env) {
		super(ctx, env);
		this.starting = undefined;

		// A Durable Object can be evicted while its container keeps running, so
		// re-arm the idle timer whenever we are revived next to a live container.
		if (ctx.container?.running) {
			void ctx.blockConcurrencyWhile(() =>
				ctx.container.setInactivityTimeout(this.idleTimeoutMs),
			);
		}
	}

	get idleTimeoutMs() {
		return positiveInt(
			this.env.CONTAINER_IDLE_TIMEOUT_MS,
			DEFAULT_IDLE_TIMEOUT_MS,
		);
	}

	async fetch(request) {
		// Overlapping requests must share a single startup + readiness check,
		// otherwise each one races to start the same container.
		this.starting ??= this.ensureRunning().finally(() => {
			this.starting = undefined;
		});
		await this.starting;

		const url = new URL(request.url);
		url.protocol = "http:";
		url.host = "container";
		const forwarded = new Request(url, request);
		forwarded.headers.delete("host");

		return this.ctx.container.getTcpPort(CONTAINER_PORT).fetch(forwarded);
	}

	async ensureRunning() {
		const container = this.ctx.container;
		if (!container) {
			throw new Error(
				"No container is bound to this Durable Object. Check the `containers` entry in wrangler.jsonc.",
			);
		}

		if (!container.running) {
			container.start({
				// enableInternet must stay true: the container has to reach the
				// Garena login endpoints and the Neon Postgres instance.
				enableInternet: true,
				env: this.containerEnv(),
			});
		}

		await container.setInactivityTimeout(this.idleTimeoutMs);
		await this.waitUntilHealthy(container);
	}

	/**
	 * Hand every string-valued Worker variable/secret to the container process.
	 * Bindings (Durable Objects, Fetchers, ...) are objects, so they are skipped
	 * automatically and no allow-list has to be kept in sync.
	 */
	containerEnv() {
		const env = { PORT: String(CONTAINER_PORT) };
		for (const [key, value] of Object.entries(this.env)) {
			if (typeof value === "string" && value !== "") {
				env[key] = value;
			}
		}
		return env;
	}

	async waitUntilHealthy(container) {
		const port = container.getTcpPort(CONTAINER_PORT);
		let lastError;

		for (let attempt = 0; attempt < READY_ATTEMPTS; attempt++) {
			try {
				const response = await port.fetch(`http://container${HEALTH_PATH}`, {
					signal: AbortSignal.timeout(2000),
				});
				await response.body?.cancel();
				if (response.ok) {
					return;
				}
				lastError = new Error(`Health check returned ${response.status}`);
			} catch (error) {
				lastError = error;
			}
			await scheduler.wait(READY_INTERVAL_MS);
		}

		throw new Error("Container did not become ready in time", {
			cause: lastError,
		});
	}
}

export default {
	async fetch(request, env) {
		const poolSize = positiveInt(env.CONTAINER_POOL_SIZE, DEFAULT_POOL_SIZE);
		const index = Math.floor(Math.random() * poolSize);
		return env.BACKEND.getByName(`instance-${index}`).fetch(request);
	},
};
