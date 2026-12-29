// Offline acceptance tests for P4 (CM-01..CM-05): Code Mode readonly guard, fail-closed nested hooks, UTF-8 budget.
import assert from 'node:assert/strict';
import {mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';

async function withRuntime(opts, fn) {
  const ws = mkdtempSync(join(tmpdir(), 'tt-cm-'));
  const hooks = {};
  const events = [];
  const ctx = {
    app: {version: '2.5.0'},
    location: {directory: ws},
    tool: {hook: async (n, cb) => { hooks[n] = cb; return {dispose: async () => {}}; }},
    session: {hook: async (n, cb) => { hooks[n] = cb; return {dispose: async () => {}}; }},
    event: {async *subscribe({signal}) { await new Promise(r => signal?.addEventListener('abort', r, {once: true})); }},
  };
  let cleanup;
  try {
    cleanup = await setupRuntime(ctx, {mode: 'enforce', report: ev => events.push(ev), ...opts});
    await fn(hooks, events);
  } finally {
    await cleanup?.();
    rmSync(ws, {recursive: true, force: true});
  }
}

// CM-05: Unverified nested hooks FAIL CLOSED (prevents silent permission bypass; directs fallback to direct tools)
await withRuntime({codeMode: 'readonly', codeModeNestedHooksVerified: false}, async hooks => {
  await assert.rejects(
    async () => hooks['execute.before']({
      sessionID: 's1', agent: 'chief', tool: 'execute',
      input: {code: 'await read("README.md")', tools: ['read']},
    }),
    /CODE_MODE_NESTED_HOOKS_UNVERIFIED/,
  );
});

// CM-01 & CM-02 & CM-03 & CM-04: Verified nested hooks allow readonly batch, reject writes/shell/subagent/2.7-api/oversize UTF-8
await withRuntime({codeMode: 'readonly', codeModeNestedHooksVerified: true}, async (hooks, events) => {
  // CM-01 + CM-03: Chinese UTF-8 readonly query passes
  await hooks['execute.before']({
    sessionID: 's1', agent: 'chief', tool: 'execute',
    input: {code: '// 中文检索与聚合\nawait Promise.all([read("README.md"), grep("schema")])', tools: ['read', 'grep'], concurrency: 2, timeoutMs: 5000},
  });
  await hooks['execute.before']({sessionID: 's1', agent: 'chief', tool: 'read', codeModeNested: true, input: {path: 'README.md'}});

  // CM-02: Mutating tools inside readonly Code Mode MUST be denied (both declared & nested!)
  for (const badTool of ['write', 'edit', 'shell', 'bash', 'subagent', 'coord_send']) {
    await assert.rejects(
      async () => hooks['execute.before']({sessionID: 's1', agent: 'chief', tool: badTool, codeModeNested: true, input: {}}),
      /CODE_MODE_READONLY_VIOLATION/,
    );
    await assert.rejects(
      async () => hooks['execute.before']({sessionID: 's1', agent: 'chief', tool: 'execute', input: {code: 'x', tools: [badTool]}}),
      /CODE_MODE_READONLY_VIOLATION/,
    );
  }

  // v2.7.0+ opencode:///api refused on target 2.5.0
  await assert.rejects(
    async () => hooks['execute.before']({sessionID: 's1', agent: 'chief', tool: 'execute', input: {code: 'fetch("opencode:///api/v1")', tools: ['read']}}),
    /CODE_MODE_UNSUPPORTED_2_5_0_API/,
  );

  // CM-03/04: Oversize multi-byte Chinese script refused
  await assert.rejects(
    async () => hooks['execute.before']({sessionID: 's1', agent: 'chief', tool: 'execute', input: {code: '中'.repeat(7000), tools: ['read']}}),
    /CODE_MODE_SCRIPT_TOO_LARGE/,
  );

  assert(events.some(e => e.kind === 'code_mode_guard' && e.allowed === true));
});

// CM-02b: Read-only role (challenger) stays readonly even when global codeMode='controlled'
await withRuntime({codeMode: 'controlled', codeModeNestedHooksVerified: true}, async hooks => {
  await assert.rejects(
    async () => hooks['execute.before']({sessionID: 's2', agent: 'challenger', tool: 'write', codeModeNested: true, input: {}}),
    /CODE_MODE_READONLY_VIOLATION/,
  );
});

// CM-05b: codeMode='off' cleanly refuses execute with fallback='direct_tools'
await withRuntime({codeMode: 'off', codeModeNestedHooksVerified: true}, async hooks => {
  await assert.rejects(
    async () => hooks['execute.before']({sessionID: 's3', agent: 'chief', tool: 'execute', input: {code: '1'}}),
    /CODE_MODE_DISABLED/,
  );
});

console.log('PASS: P4 Code Mode guard (CM-01..CM-05: readonly allowlist, fail-closed unverified hooks, UTF-8 budget, v2.5.0 API check, role cap, off fallback)');
