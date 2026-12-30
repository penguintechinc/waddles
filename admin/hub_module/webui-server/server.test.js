/**
 * Tests for the Hub WebUI Express server: startup index.html preloading,
 * bounded per-IP SPA fallback rate limiting, env config parsing, HTTP routing,
 * and subprocess boot behavior. Run with `npm test` (node:test).
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  createApp,
  createSpaRateLimiter,
  loadIndexHtml,
  parseNonNegativeInt,
  parsePositiveInt,
  resolveClientIp,
  startServer,
} from './server.js';

const SERVER_PATH = join(dirname(fileURLToPath(import.meta.url)), 'server.js');

/** Create a temporary dist directory with index.html and a static asset. */
function makeDistFixture() {
  const dir = mkdtempSync(join(tmpdir(), 'webui-server-test-'));
  mkdirSync(join(dir, 'assets'), { recursive: true });
  writeFileSync(join(dir, 'index.html'), '<!doctype html><html><body>SPA</body></html>');
  writeFileSync(join(dir, 'assets', 'app.js'), 'console.log("asset");');
  return dir;
}

/** Issue a request to a local HTTP server and return status, headers, and body. */
function httpGet(port, path, headers = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request(
      {
        host: '127.0.0.1',
        port,
        path,
        method: 'GET',
        headers: { connection: 'close', ...headers },
      },
      (res) => {
        let body = '';
        res.setEncoding('utf8');
        res.on('data', (chunk) => {
          body += chunk;
        });
        res.on('end', () => resolve({ status: res.statusCode, headers: res.headers, body }));
      },
    );
    req.on('error', reject);
    req.end();
  });
}

/** Invoke the rate-limiter middleware with a minimal req/res stub. */
function invokeLimiter(limiter, req) {
  let nextCalled = false;
  let statusCode = null;
  let payload = null;
  const headers = {};
  const res = {
    set(name, value) {
      headers[name.toLowerCase()] = value;
      return this;
    },
    status(code) {
      statusCode = code;
      return this;
    },
    json(body) {
      payload = body;
      return this;
    },
  };
  limiter(req, res, () => {
    nextCalled = true;
  });
  return { nextCalled, statusCode, payload, headers };
}

test('loadIndexHtml reads index.html into a Buffer and throws when missing', () => {
  const dir = makeDistFixture();
  try {
    const buf = loadIndexHtml(dir);
    assert.ok(Buffer.isBuffer(buf));
    assert.equal(buf.toString('utf8'), '<!doctype html><html><body>SPA</body></html>');
    unlinkSync(join(dir, 'index.html'));
    assert.throws(() => loadIndexHtml(dir));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('parsePositiveInt and parseNonNegativeInt handle defaults, valid values, and reject invalid input', () => {
  assert.equal(parsePositiveInt(undefined, 60, 'TEST_POS'), 60);
  assert.equal(parsePositiveInt('', 60, 'TEST_POS'), 60);
  assert.equal(parsePositiveInt('42', 60, 'TEST_POS'), 42);
  assert.equal(parsePositiveInt(' 7 ', 60, 'TEST_POS'), 7);
  assert.throws(() => parsePositiveInt('0', 60, 'TEST_POS'), /positive integer/);
  assert.throws(() => parsePositiveInt('-1', 60, 'TEST_POS'), /positive integer/);
  assert.throws(() => parsePositiveInt('abc', 60, 'TEST_POS'), /positive integer/);
  assert.throws(
    () => parsePositiveInt('99999999999999999999', 60, 'TEST_POS'),
    /positive integer/,
  );

  assert.equal(parseNonNegativeInt(undefined, 0, 'TEST_NONNEG'), 0);
  assert.equal(parseNonNegativeInt('', 2, 'TEST_NONNEG'), 2);
  assert.equal(parseNonNegativeInt('0', 5, 'TEST_NONNEG'), 0);
  assert.equal(parseNonNegativeInt('3', 0, 'TEST_NONNEG'), 3);
  assert.throws(() => parseNonNegativeInt('-1', 0, 'TEST_NONNEG'), /non-negative integer/);
  assert.throws(() => parseNonNegativeInt('1.5', 0, 'TEST_NONNEG'), /non-negative integer/);
  assert.throws(
    () => parseNonNegativeInt('99999999999999999999', 0, 'TEST_NONNEG'),
    /non-negative integer/,
  );
});

test('resolveClientIp respects trustedProxyHops from the right and ignores spoofed prefixes', () => {
  const req = {
    headers: { 'x-forwarded-for': 'spoofed, 203.0.113.10, 10.0.0.2' },
    socket: { remoteAddress: '10.0.0.1' },
  };
  assert.equal(resolveClientIp(req, 0), '10.0.0.1');
  assert.equal(resolveClientIp(req, 1), '10.0.0.2');
  assert.equal(resolveClientIp(req, 2), '203.0.113.10');
  assert.equal(resolveClientIp(req, 10), 'spoofed');
  assert.equal(resolveClientIp({ headers: {}, socket: { remoteAddress: '127.0.0.1' } }), '127.0.0.1');
  assert.equal(resolveClientIp({ headers: {}, socket: {} }), 'unknown');
});

test('createSpaRateLimiter validates options loudly', () => {
  assert.throws(() => createSpaRateLimiter({ windowMs: 0 }), /windowMs/);
  assert.throws(() => createSpaRateLimiter({ maxRequests: 0 }), /maxRequests/);
  assert.throws(() => createSpaRateLimiter({ maxTrackedClients: 0 }), /maxTrackedClients/);
  assert.throws(() => createSpaRateLimiter({ trustedProxyHops: -1 }), /trustedProxyHops/);
});

test('createSpaRateLimiter enforces per-IP limits, resets after window, sweeps expired and evicts oldest', () => {
  let clock = 1_000;
  const limiter = createSpaRateLimiter({
    windowMs: 10_000,
    maxRequests: 2,
    maxTrackedClients: 2,
    trustedProxyHops: 0,
    now: () => clock,
  });

  const clientA = { headers: {}, socket: { remoteAddress: '198.51.100.1' } };
  const clientB = { headers: {}, socket: { remoteAddress: '198.51.100.2' } };
  const clientC = { headers: {}, socket: { remoteAddress: '198.51.100.3' } };

  assert.equal(invokeLimiter(limiter, clientA).nextCalled, true);
  assert.equal(invokeLimiter(limiter, clientA).nextCalled, true);
  const blocked = invokeLimiter(limiter, clientA);
  assert.equal(blocked.nextCalled, false);
  assert.equal(blocked.statusCode, 429);
  assert.equal(blocked.headers['retry-after'], '10');
  assert.deepEqual(blocked.payload, { error: 'Too many requests' });

  // Client B is independent of client A.
  assert.equal(invokeLimiter(limiter, clientB).nextCalled, true);

  // At capacity (2 clients, neither expired): client C evicts oldest (client A).
  assert.equal(invokeLimiter(limiter, clientC).nextCalled, true);
  assert.equal(invokeLimiter(limiter, clientA).nextCalled, true);

  // After window expires, sweep removes expired entries and resets limits cleanly.
  clock += 10_000;
  assert.equal(invokeLimiter(limiter, clientA).nextCalled, true);
  assert.equal(invokeLimiter(limiter, clientB).nextCalled, true);
});

test('createApp serves health, proxies /api, blocks /api/v1/internal, serves static, and serves cached SPA behind rate limit', async () => {
  const dir = makeDistFixture();
  const seen = [];
  const upstream = http.createServer((req, res) => {
    seen.push(req.url);
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ proxied: req.url }));
  });
  let server = null;
  try {
    await new Promise((r) => upstream.listen(0, '127.0.0.1', r));
    const app = createApp({
      distDir: dir,
      hubApiUrl: `http://127.0.0.1:${upstream.address().port}`,
      internalTls: { ca: null, required: false },
      spaRateLimit: { windowMs: 60_000, maxRequests: 2, trustedProxyHops: 0 },
    });
    server = http.createServer(app);
    await new Promise((r) => server.listen(0, '127.0.0.1', r));
    const port = server.address().port;
    // Delete index.html after startup to prove zero per-request filesystem reads.
    unlinkSync(join(dir, 'index.html'));

    const staticRes = await httpGet(port, '/assets/app.js');
    assert.equal(staticRes.status, 200);
    assert.match(staticRes.body, /console\.log\("asset"\)/);

    const apiRes = await httpGet(port, '/api/v1/ping');
    assert.equal(apiRes.status, 200);
    assert.deepEqual(JSON.parse(apiRes.body), { proxied: '/api/v1/ping' });
    assert.deepEqual(seen, ['/api/v1/ping']);

    const internalRes = await httpGet(port, '/api/v1/internal/secret');
    assert.equal(internalRes.status, 404);
    assert.deepEqual(seen, ['/api/v1/ping']);

    const spa1 = await httpGet(port, '/communities/abc');
    assert.equal(spa1.status, 200);
    assert.match(spa1.headers['content-type'], /^text\/html/);
    assert.equal(spa1.headers['cache-control'], 'no-cache');
    assert.equal(spa1.headers['x-powered-by'], undefined);
    assert.equal(spa1.body, '<!doctype html><html><body>SPA</body></html>');

    const spa2 = await httpGet(port, '/settings');
    assert.equal(spa2.status, 200);

    const spa3 = await httpGet(port, '/exhausted');
    assert.equal(spa3.status, 429);
    assert.ok(Number(spa3.headers['retry-after']) >= 1);
    assert.deepEqual(JSON.parse(spa3.body), { error: 'Too many requests' });

    // /health remains unthrottled even after the SPA fallback bucket is exhausted.
    const healthRes = await httpGet(port, '/health');
    assert.equal(healthRes.status, 200);
    assert.equal(healthRes.headers['x-powered-by'], undefined);
    assert.deepEqual(JSON.parse(healthRes.body), { status: 'ok' });
  } finally {
    server?.closeAllConnections?.();
    upstream.closeAllConnections?.();
    server?.close();
    upstream.close();
    rmSync(dir, { recursive: true, force: true });
  }
});

test('server.js fails fast in production without HUB_API_URL and boots cleanly on PORT=0 in dev', async () => {
  const dir = makeDistFixture();
  try {
    const prodExit = await new Promise((resolve, reject) => {
      const child = spawn(process.execPath, [SERVER_PATH], {
        env: { ...process.env, NODE_ENV: 'production', HUB_API_URL: '', DIST_DIR: dir, PORT: '0' },
        stdio: ['ignore', 'pipe', 'pipe'],
      });
      let stderr = '';
      child.stderr.on('data', (chunk) => {
        stderr += chunk;
      });
      child.on('error', reject);
      child.on('exit', (code) => resolve({ code, stderr }));
    });
    assert.equal(prodExit.code, 1);
    assert.match(prodExit.stderr, /HUB_API_URL is required/);

    const child = spawn(process.execPath, [SERVER_PATH], {
      env: {
        ...process.env,
        NODE_ENV: 'development',
        HUB_API_URL: 'http://127.0.0.1:1',
        DIST_DIR: dir,
        PORT: '0',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    try {
      const port = await new Promise((resolve, reject) => {
        let out = '';
        let err = '';
        child.stdout.setEncoding('utf8');
        child.stderr.setEncoding('utf8');
        child.stderr.on('data', (chunk) => {
          err += chunk;
        });
        child.stdout.on('data', (chunk) => {
          out += chunk;
          const m = /port:\s*(\d+)/.exec(out);
          if (m) {
            resolve(Number(m[1]));
          }
        });
        child.on('error', reject);
        child.on('exit', (code) => {
          if (!/port:\s*\d+/.test(out)) {
            reject(new Error(`server exited early with code ${code}: stdout=${out} stderr=${err}`));
          }
        });
      });
      const res = await httpGet(port, '/health');
      assert.equal(res.status, 200);
      assert.deepEqual(JSON.parse(res.body), { status: 'ok' });
    } finally {
      if (child.exitCode === null && child.signalCode === null) {
        child.kill('SIGTERM');
        await new Promise((resolve) => child.once('exit', resolve));
      }
    }

    // Exercise startServer() in-process on PORT=0 to verify listener return value and clean shutdown.
    const saved = {
      PORT: process.env.PORT,
      NODE_ENV: process.env.NODE_ENV,
      HUB_API_URL: process.env.HUB_API_URL,
      DIST_DIR: process.env.DIST_DIR,
    };
    process.env.PORT = '0';
    process.env.NODE_ENV = 'development';
    process.env.HUB_API_URL = 'http://127.0.0.1:1';
    process.env.DIST_DIR = dir;
    let listener = null;
    try {
      listener = startServer();
      await new Promise((resolve) => listener.once('listening', resolve));
      const inProcRes = await httpGet(listener.address().port, '/health');
      assert.equal(inProcRes.status, 200);
      assert.deepEqual(JSON.parse(inProcRes.body), { status: 'ok' });
    } finally {
      listener?.closeAllConnections?.();
      listener?.close();
      for (const [k, v] of Object.entries(saved)) {
        if (v === undefined) delete process.env[k];
        else process.env[k] = v;
      }
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
