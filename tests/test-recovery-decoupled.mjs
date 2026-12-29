// Offline acceptance tests for P3 (REC-01..04): decoupled Ownership / Dispatch / Recovery modes.
import assert from 'node:assert/strict';
import {mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

async function runRetryExhaustion(opts) {
  const ws = mkdtempSync(join(tmpdir(), 'tt-p3-rec-'));
  const hooks = {};
  const events = [];
  const ctx = {
    app: {version: '2.5.0'},
    location: {directory: ws},
    tool: {hook: async (n, fn) => { hooks[n] = fn; return {dispose: async () => {}}; }},
    session: {hook: async (n, fn) => { hooks[n] = fn; return {dispose: async () => {}}; }},
    event: {async *subscribe({signal}) { await new Promise(r => signal?.addEventListener('abort', r, {once: true})); }},
  };
  let cleanup;
  try {
    cleanup = await setupRuntime(ctx, {mode: 'enforce', report: ev => events.push(ev), ...opts});
    // Exhaust retry budget (max_retries=2 -> attempts 2..3 retry; attempt 4 exhausts)
    for (let attempt = 2; attempt <= 4; attempt++) {
      await hooks['model.request']({sessionID: 's1', kind: 'chat'});
      await hooks.retry({sessionID: 's1', attempt, error: {code: 'ECONNRESET'}, decision: {retry: true, delay: 0}});
    }
    return events;
  } finally {
    await cleanup?.();
    rmSync(ws, {recursive: true, force: true});
  }
}

// 1. recoveryMode='observe' -> OBSERVE_ONLY, zero recovery_evidence submission
const evObs = await runRetryExhaustion({recoveryMode: 'observe', ownershipMode: 'observe'});
assert(evObs.some(e => e.kind === 'recovery_decision' && e.action === 'OBSERVE_ONLY'));
assert(!evObs.some(e => e.kind === 'recovery_evidence'));

// 2. recoveryMode='manual' -> WAIT_APPROVAL, never auto-creates a new session
const evMan = await runRetryExhaustion({recoveryMode: 'manual', ownershipMode: 'observe'});
assert(evMan.some(e => e.kind === 'recovery_decision' && e.action === 'WAIT_APPROVAL'));
assert(!evMan.some(e => e.kind === 'recovery_evidence'));

// 3. recoveryMode='auto' WITHOUT ownership fencing -> BLOCKED with MISSING_OWNERSHIP_FENCING
const evNoFence = await runRetryExhaustion({recoveryMode: 'auto', ownershipMode: 'disabled'});
assert(evNoFence.some(e => e.kind === 'recovery_decision' && e.action === 'BLOCKED' && e.reason === 'MISSING_OWNERSHIP_FENCING'));

// 4. recoveryMode='auto' WITH ownership fencing but WITHOUT verified bridge -> BLOCKED with MISSING_VERIFIED_RECOVERY_BRIDGE
const evNoBridge = await runRetryExhaustion({recoveryMode: 'auto', ownershipMode: 'enforce'});
assert(evNoBridge.some(e => e.kind === 'recovery_decision' && e.action === 'BLOCKED' && e.reason === 'MISSING_VERIFIED_RECOVERY_BRIDGE'));
assert(evNoBridge.some(e => e.kind === 'loaded' && e.recoveryMode === 'auto' && e.ownershipMode === 'enforce'));

console.log('PASS: P3 decoupled recovery modes (observe, manual WAIT_APPROVAL, auto missing-fencing/missing-bridge BLOCKED)');
