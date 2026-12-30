/**
 * Express static-file server for the WaddleBot Hub WebUI.
 *
 * Serves the Vite-built React SPA (./dist) and reverse-proxies /api
 * requests to hub-api. This container exists solely for static serving
 * and API proxying -- no business logic, no database access -- and runs
 * on Express instead of nginx per house convention.
 */
import express from 'express';
import { readFileSync } from 'node:fs';
import https from 'node:https';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createProxy } from './proxy.js';
import { assertUpstreamUrl, resolveInternalTls, resolveServerTls } from './tls.js';

const __dirname = dirname(fileURLToPath(import.meta.url));

/**
 * Load the compiled SPA entrypoint into memory once at startup so the catch-all
 * route never touches the filesystem per request. Fails loudly if missing.
 */
export function loadIndexHtml(distDir) {
  return readFileSync(join(distDir, 'index.html'));
}

/** Parse a strictly positive integer env var, returning `fallback` when unset. */
export function parsePositiveInt(raw, fallback, name) {
  if (raw === undefined || raw === '') {
    return fallback;
  }
  const trimmed = String(raw).trim();
  if (!/^\d+$/.test(trimmed)) {
    throw new Error(`${name} must be a positive integer (got ${JSON.stringify(raw)})`);
  }
  const parsed = Number(trimmed);
  if (!Number.isSafeInteger(parsed) || parsed <= 0) {
    throw new Error(`${name} must be a positive integer (got ${JSON.stringify(raw)})`);
  }
  return parsed;
}

/** Parse a non-negative integer env var, returning `fallback` when unset. */
export function parseNonNegativeInt(raw, fallback, name) {
  if (raw === undefined || raw === '') {
    return fallback;
  }
  const trimmed = String(raw).trim();
  if (!/^\d+$/.test(trimmed)) {
    throw new Error(`${name} must be a non-negative integer (got ${JSON.stringify(raw)})`);
  }
  const parsed = Number(trimmed);
  if (!Number.isSafeInteger(parsed) || parsed < 0) {
    throw new Error(`${name} must be a non-negative integer (got ${JSON.stringify(raw)})`);
  }
  return parsed;
}

/**
 * Resolve the client IP from the rightmost side of `[...X-Forwarded-For, peer]`,
 * matching hub-api's trusted-hop model so spoofed left-side entries are ignored.
 */
export function resolveClientIp(req, trustedProxyHops = 0) {
  const xff = req.headers?.['x-forwarded-for'];
  const xffEntries =
    typeof xff === 'string'
      ? xff
          .split(',')
          .map((entry) => entry.trim())
          .filter(Boolean)
      : [];
  const peer = req.socket?.remoteAddress || 'unknown';
  const chain = [...xffEntries, peer];
  return chain[Math.max(0, chain.length - 1 - trustedProxyHops)];
}

/**
 * Bounded in-memory fixed-window per-IP rate limiter for the SPA fallback route.
 * Keeps no external dependency and evicts expired/oldest keys at `maxTrackedClients`.
 */
export function createSpaRateLimiter({
  windowMs = 60_000,
  maxRequests = 600,
  maxTrackedClients = 10_000,
  trustedProxyHops = 0,
  now = Date.now,
} = {}) {
  if (!Number.isSafeInteger(windowMs) || windowMs <= 0) {
    throw new Error(`windowMs must be a positive integer (got ${windowMs})`);
  }
  if (!Number.isSafeInteger(maxRequests) || maxRequests <= 0) {
    throw new Error(`maxRequests must be a positive integer (got ${maxRequests})`);
  }
  if (!Number.isSafeInteger(maxTrackedClients) || maxTrackedClients <= 0) {
    throw new Error(`maxTrackedClients must be a positive integer (got ${maxTrackedClients})`);
  }
  if (!Number.isSafeInteger(trustedProxyHops) || trustedProxyHops < 0) {
    throw new Error(`trustedProxyHops must be a non-negative integer (got ${trustedProxyHops})`);
  }

  const buckets = new Map();

  return function spaRateLimiter(req, res, next) {
    const currentNow = now();
    const clientIp = resolveClientIp(req, trustedProxyHops);
    const entry = buckets.get(clientIp);

    if (!entry || currentNow >= entry.resetAt) {
      if (buckets.size >= maxTrackedClients) {
        for (const [key, bucket] of buckets) {
          if (currentNow >= bucket.resetAt) {
            buckets.delete(key);
          }
        }
        if (buckets.size >= maxTrackedClients) {
          buckets.delete(buckets.keys().next().value);
        }
      }
      buckets.set(clientIp, { count: 1, resetAt: currentNow + windowMs });
      next();
      return;
    }

    if (entry.count >= maxRequests) {
      const retryAfter = Math.max(1, Math.ceil((entry.resetAt - currentNow) / 1000));
      res.set('Retry-After', String(retryAfter));
      res.status(429).json({ error: 'Too many requests' });
      return;
    }

    entry.count += 1;
    next();
  };
}

/**
 * Construct the Express application with local /health, /api reverse proxy,
 * static assets, and a rate-limited in-memory SPA fallback.
 */
export function createApp({ distDir, hubApiUrl, internalTls, spaRateLimit } = {}) {
  // In-cluster HTTPS policy (INTERNAL_CA_FILE / INTERNAL_TLS_REQUIRED): throws at startup on any
  // misconfiguration -- an unreadable CA, REQUIRED without a CA, or a plaintext HUB_API_URL.
  assertUpstreamUrl(hubApiUrl, internalTls);
  const indexHtml = loadIndexHtml(distDir);

  const app = express();
  app.disable('x-powered-by');

  // Health check -- LOCAL only (process-up check). Must never call out to
  // hub-api: liveness uses this same endpoint, and a slow/down upstream must
  // not cause kubelet to kill this pod. Registered before the SPA catch-all.
  app.get('/health', (_req, res) => {
    res.json({ status: 'ok' });
  });

  // Reverse proxy /api/* to hub-api (dependency-free, see proxy.js). Express
  // strips the '/api' mount prefix from req.url, so the proxy forwards
  // req.originalUrl -- hub-api routes are mounted at /api/v1, so the prefix
  // must be kept (e.g. /api/v1/auth/login stays /api/v1/auth/login).
  app.use('/api', createProxy(hubApiUrl, internalTls));

  app.use(express.static(distDir));

  // SPA fallback -- client-side routing (react-router) owns everything else.
  // Served from the preloaded startup buffer behind a per-IP rate limiter so
  // arbitrary route probes trigger zero per-request disk I/O.
  const spaRateLimiter = createSpaRateLimiter(spaRateLimit);
  app.get('*', spaRateLimiter, (_req, res) => {
    res.set('Cache-Control', 'no-cache');
    res.type('html').send(indexHtml);
  });

  return app;
}

/** Start the HTTP/HTTPS listener from environment configuration. */
export function startServer() {
  const PORT = Number(process.env.PORT ?? 8080);
  const NODE_ENV = process.env.NODE_ENV ?? 'development';

  // In-cluster deployments (Helm) always set HUB_API_URL explicitly to the
  // hub-api Service DNS name -- localhost is never correct once this runs in
  // a pod. Fail fast in production rather than silently proxying to nothing.
  if (!process.env.HUB_API_URL && NODE_ENV === 'production') {
    console.error(
      '[hub-webui] FATAL: HUB_API_URL is required when NODE_ENV=production ' +
        '-- refusing to start with the localhost:8204 dev default',
    );
    process.exit(1);
  }
  const HUB_API_URL = process.env.HUB_API_URL ?? 'http://localhost:8204';
  const DIST_DIR = process.env.DIST_DIR ?? join(__dirname, 'dist');
  const spaRateLimit = {
    windowMs: parsePositiveInt(
      process.env.SPA_RATE_LIMIT_WINDOW_MS,
      60_000,
      'SPA_RATE_LIMIT_WINDOW_MS',
    ),
    maxRequests: parsePositiveInt(process.env.SPA_RATE_LIMIT_MAX, 600, 'SPA_RATE_LIMIT_MAX'),
    trustedProxyHops: parseNonNegativeInt(
      process.env.TRUSTED_PROXY_HOPS,
      0,
      'TRUSTED_PROXY_HOPS',
    ),
  };

  const internalTls = resolveInternalTls();
  const app = createApp({ distDir: DIST_DIR, hubApiUrl: HUB_API_URL, internalTls, spaRateLimit });

  // Gateway -> webui hop: serve HTTPS when TLS_CERT_FILE/TLS_KEY_FILE are provided (the chart
  // sets them whenever global.internalTransitTls is on); otherwise plain HTTP for local dev.
  const serverTls = resolveServerTls();
  const server = serverTls ? https.createServer(serverTls, app) : app;
  const listener = server.listen(PORT, () => {
    const addr = listener.address();
    const listeningPort = typeof addr === 'object' && addr ? addr.port : PORT;
    console.log(
      `[hub-webui] Listening { port: ${listeningPort}, tls: ${Boolean(serverTls)}, hubApiUrl: "${HUB_API_URL}" }`,
    );
  });
  return listener;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  startServer();
}
