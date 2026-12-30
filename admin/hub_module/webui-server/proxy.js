/**
 * Dependency-free reverse proxy for the WaddleBot Hub WebUI server.
 *
 * Forwards requests to a single fixed upstream (hub-api) using only Node's
 * built-in http/https modules, so there is no third-party proxy dependency
 * (http-proxy-middleware -> micromatch -> braces) to go stale or carry
 * advisories.
 */
import http from 'node:http';
import https from 'node:https';
import { isBlockedApiPath } from './internal-guard.js';

/** Hop-by-hop headers (RFC 9110 7.6.1) that must not be forwarded by a proxy. */
const HOP_BY_HOP = new Set([
  'connection',
  'keep-alive',
  'proxy-authenticate',
  'proxy-authorization',
  'proxy-connection',
  'te',
  'trailer',
  'transfer-encoding',
  'upgrade',
]);

/**
 * Copy headers, dropping hop-by-hop ones plus anything named in Connection.
 * Why: these describe a single transport hop and are invalid to relay.
 */
function filterHeaders(headers) {
  const dropped = new Set(HOP_BY_HOP);
  const connection = headers.connection;
  if (typeof connection === 'string') {
    for (const token of connection.split(',')) {
      dropped.add(token.trim().toLowerCase());
    }
  }
  const out = {};
  for (const [name, value] of Object.entries(headers)) {
    if (!dropped.has(name.toLowerCase())) {
      out[name] = value;
    }
  }
  return out;
}

/** Parse a comma-separated hostname list into lowercase, port-free entries. */
export function parseHostnames(list) {
  return (list ?? '')
    .split(',')
    .map((h) => h.trim().toLowerCase())
    .filter(Boolean);
}

/**
 * Build upstream request headers. X-Forwarded-Host is ALWAYS stripped from the
 * client and re-set only when the edge Host (case-insensitive, port stripped)
 * is one of this deployment's configured public hostnames; otherwise none is
 * sent and hub-api falls back to no license bypass.
 */
function buildUpstreamHeaders(req, upstreamHost, allowedHosts) {
  const headers = filterHeaders(req.headers);
  delete headers['x-forwarded-host'];
  headers.host = upstreamHost;
  // Append this proxy's observed peer to X-Forwarded-For (never replace it): hub-api counts
  // trusted hops from the right, so every hop must add its own entry. Client-supplied
  // entries stay on the left, where hub-api never reads them.
  const peer = req.socket?.remoteAddress;
  if (peer) {
    const prior = req.headers['x-forwarded-for'];
    headers['x-forwarded-for'] = prior ? `${prior}, ${peer}` : peer;
  }
  const edgeHost = String(req.headers.host ?? '');
  const bare = edgeHost.replace(/:\d+$/, '').toLowerCase();
  if (bare && allowedHosts.has(bare)) {
    headers['x-forwarded-host'] = edgeHost;
  }
  return headers;
}

/**
 * Build an Express-compatible middleware proxying every request to `target`.
 *
 * Mount with `app.use('/api', createProxy(url))`: the full original URL
 * (including the '/api' prefix Express strips from req.url) is forwarded, the
 * method, headers (incl. Authorization) and body are streamed through
 * unchanged, the Host header is set to the upstream host (the original is preserved in a
 * server-set X-Forwarded-Host, overwriting any client value), and an unreachable
 * upstream yields a 502.
 */
export function createProxy(target, options = {}) {
  const opts = Array.isArray(options) ? { publicHostnames: options } : (options ?? {});
  const {
    ca = null,
    required = false,
    publicHostnames = parseHostnames(process.env.PUBLIC_HOSTNAMES),
  } = opts;
  const allowedHosts = new Set(publicHostnames);
  const upstream = new URL(target);
  if (required && upstream.protocol !== 'https:') {
    throw new Error(`plaintext upstream ${target} refused: INTERNAL_TLS_REQUIRED is set`);
  }
  const transport = upstream.protocol === 'https:' ? https : http;
  const basePath = upstream.pathname.replace(/\/+$/, '');
  // ONE keep-alive agent per proxy: connections (and TLS sessions, which node's https.Agent
  // caches per host for resumption) are reused across requests, so no per-request handshake.
  // With a pinned internal CA the public roots are NOT trusted (`ca` replaces them), and a
  // failed handshake surfaces as a 502 below -- never a plaintext retry.
  const agent =
    upstream.protocol === 'https:'
      ? new https.Agent({ keepAlive: true, minVersion: 'TLSv1.2', ...(ca ? { ca } : {}) })
      : new http.Agent({ keepAlive: true });

  return function proxy(req, res) {
    // Defence in depth: hub-api's /api/v{N}/internal/* is service-to-service only and must never
    // be reachable through this public proxy -- refuse (404) before anything is forwarded.
    if (isBlockedApiPath(req.originalUrl)) {
      res.writeHead(404, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: 'Not Found' }));
      return;
    }
    const upstreamReq = transport.request(
      {
        protocol: upstream.protocol,
        hostname: upstream.hostname,
        port: upstream.port || undefined,
        method: req.method,
        path: basePath + req.originalUrl,
        headers: buildUpstreamHeaders(req, upstream.host, allowedHosts),
        agent,
      },
      (upstreamRes) => {
        res.writeHead(
          upstreamRes.statusCode ?? 502,
          upstreamRes.statusMessage,
          filterHeaders(upstreamRes.headers),
        );
        upstreamRes.pipe(res);
        upstreamRes.on('error', () => res.destroy());
      },
    );

    upstreamReq.on('error', (err) => {
      console.error(`[hub-webui] Proxy error { code: "${err.code ?? 'UNKNOWN'}" }`);
      if (res.headersSent) {
        res.destroy();
        return;
      }
      res.writeHead(502, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ error: 'Bad Gateway', message: 'hub-api is unreachable' }));
    });

    // Client went away mid-request: stop the upstream call too.
    res.on('close', () => {
      if (!res.writableFinished) {
        upstreamReq.destroy();
      }
    });

    req.pipe(upstreamReq);
  };
}
