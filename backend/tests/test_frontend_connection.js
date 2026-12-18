/* Unit test of the frontend backend-connection state machine (js/api.js) under node - no browser needed.
 *     node backend/tests/test_frontend_connection.js
 * Simulates /system/health answers and asserts: single-flight checks, "reconnecting" after the first failure
 * while connected (data kept), "disconnected" only after 3 consecutive failures, adaptive check schedule,
 * recovery on the first good answer, and suspect() bringing a check forward only once per 2 s. */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const results = { pass: 0, fail: 0 };
function check(name, fn) { try { fn(); results.pass++; console.log('  ok   ' + name); } catch (e) { results.fail++; console.log('  FAIL ' + name + ': ' + e.message); } }

// --- minimal browser surface for api.js and config.js
let health = { mode: 'ok' };                        // 'ok' | 'timeout' | 'network' | 'http500'
let fetchCalls = 0;
const ctx = {
  console: console,
  setTimeout: setTimeout, clearTimeout: clearTimeout,
  location: { protocol: 'http:' },
  AbortController: class { constructor() { this.signal = { aborted: false }; } abort() { this.signal.aborted = true; } },
  fetch: function (url, opts) {
    fetchCalls++;
    return new Promise(function (resolve, reject) {
      if (health.mode === 'network') return reject(new TypeError('Failed to fetch'));
      if (health.mode === 'timeout') return setTimeout(function () { const e = new Error('aborted'); e.name = 'AbortError'; reject(e); }, 30);
      if (health.mode === 'http500') return resolve({ ok: false, status: 500, text: async function () { return JSON.stringify({ error_code: 'X', message: 'boom' }); } });
      resolve({ ok: true, status: 200, text: async function () { return JSON.stringify({ status: 'ok', version: 't' }); } });
    });
  }
};
ctx.window = ctx;
ctx.window.AIVISION_CONFIG = { requestTimeoutMs: 50, healthPollMs: 30000 };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(__dirname, '..', '..', 'js', 'config.js'), 'utf8'), ctx);
vm.runInContext(fs.readFileSync(path.join(__dirname, '..', '..', 'js', 'api.js'), 'utf8'), ctx);
const api = ctx.window.AV.api;

(async function () {
  console.log('frontend connection state machine');
  const events = [];
  api.onChange(function (st, prev, why) { events.push((why || '') + ':' + prev + '>' + st.state); });

  // single-flight: three concurrent checks are one request
  fetchCalls = 0;
  await Promise.all([api.checkHealth(), api.checkHealth(), api.checkHealth()]);
  check('single-flight: 3 concurrent checkHealth() = 1 request', function () { assert.strictEqual(fetchCalls, 1); });
  check('first good answer -> connected', function () { assert.strictEqual(api.status.state, 'connected'); assert.strictEqual(api.status.connected, true); });
  check('connected: next check in 30 s', function () { assert.strictEqual(api.nextCheckMs(), 30000); });

  // one timeout while connected -> reconnecting, still "connected" for the pages (data kept) - also when the
  // last good check is long ago (steady 30 s polling means it always is): the loss window starts at the
  // first FAILED check, not at the last success
  api.status.lastOkAt = Date.now() - 60000;
  health.mode = 'timeout';
  await api.checkHealth();
  check('1st failure -> reconnecting (data kept, connected flag stays true)', function () {
    assert.strictEqual(api.status.state, 'reconnecting'); assert.strictEqual(api.status.connected, true); assert.strictEqual(api.status.failures, 1);
  });
  check('reconnecting: next check in 3 s', function () { assert.strictEqual(api.nextCheckMs(), 3000); });
  await api.checkHealth();
  check('2nd failure -> still reconnecting, next check in 5 s', function () { assert.strictEqual(api.status.state, 'reconnecting'); assert.strictEqual(api.nextCheckMs(), 5000); });
  await api.checkHealth();
  check('3rd failure -> disconnected (confirmed loss), connected=false', function () {
    assert.strictEqual(api.status.state, 'disconnected'); assert.strictEqual(api.status.connected, false); assert.strictEqual(api.status.failures, 3);
  });
  check('disconnected: next check in 8 s, then 12, 20, 30, 30', function () {
    assert.strictEqual(api.nextCheckMs(), 8000);
    api.status.failures = 4; assert.strictEqual(api.nextCheckMs(), 12000);
    api.status.failures = 5; assert.strictEqual(api.nextCheckMs(), 20000);
    api.status.failures = 6; assert.strictEqual(api.nextCheckMs(), 30000);
    api.status.failures = 60; assert.strictEqual(api.nextCheckMs(), 30000);
  });

  // recovery on the first good answer
  health.mode = 'ok';
  await api.checkHealth();
  check('first good answer after a loss -> connected, failures reset', function () {
    assert.strictEqual(api.status.state, 'connected'); assert.strictEqual(api.status.failures, 0); assert.strictEqual(api.nextCheckMs(), 30000);
  });

  // reconnecting -> connected (short hiccup) never passes through disconnected
  health.mode = 'network'; await api.checkHealth();
  health.mode = 'ok'; await api.checkHealth();
  check('hiccup: connected > reconnecting > connected (no disconnected in between)', function () {
    const tail = events.slice(-2).join(' ');
    assert.strictEqual(tail, ':connected>reconnecting :reconnecting>connected');
  });

  // an HTTP error from the backend is NOT a transport failure for suspect()
  check('suspect(): http error ignored, transport error accepted once per 2 s', function () {
    assert.strictEqual(api.suspect({ kind: 'http' }), false);
    assert.strictEqual(api.suspect({ kind: 'timeout' }), true);
    assert.strictEqual(api.suspect({ kind: 'timeout' }), false);
    assert.ok(events[events.length - 1].startsWith('suspect:'));
  });
  check('suspect() ignored while not connected', function () { api.status.state = 'reconnecting'; assert.strictEqual(api.suspect({ kind: 'network' }), false); api.status.state = 'connected'; });

  // a backend that answers but not OK (proxy says unavailable) counts as a failure
  health.mode = 'http500';
  await api.checkHealth();
  check('HTTP 500 on health counts as a failed check', function () { assert.strictEqual(api.status.state, 'reconnecting'); });

  console.log(results.fail ? `FAILED (${results.fail} failed, ${results.pass} passed)` : `OK (${results.pass} passed)`);
  process.exit(results.fail ? 1 : 0);
})();
