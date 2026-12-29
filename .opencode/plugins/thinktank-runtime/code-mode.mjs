// P4: Safe Code Mode policy & fail-closed guard (§7.1-7.4).
// Never assumes JS text inspection alone stops side effects: requires verified host nested hooks
// or an explicit read-only tool allowlist; falls back cleanly to direct native tools when unavailable.

const DEFAULT_READONLY_TOOLS = Object.freeze([
  'read', 'grep', 'glob',
  'coord_inbox', 'coord_decisions', 'coord_objection_list',
  'coord_task_list', 'coord_task_show', 'coord_events_query',
  'coord_review_list', 'coord_dag_status', 'coord_context_pack',
]);

const MUTATING_OR_PRIVILEGED_TOOLS = new Set([
  'write', 'edit', 'apply_patch', 'shell', 'bash', 'subagent', 'task',
  'fetch', 'http', 'web_fetch', 'coord_send', 'coord_claim', 'sql',
]);

const READONLY_ROLES = new Set([
  'decision-expert', 'challenger', 'philosopher', 'system-architect',
  'product-expert', 'math-algorithm', 'data-knowledge',
  'information-architect', 'information-designer', 'communication-expert',
  'knowledge-architect', 'verifier',
]);

export function normalizeCodeModePolicy(raw = {}, envMode = null) {
  const mode = envMode ?? raw.mode ?? 'readonly';
  if (!['off', 'readonly', 'controlled'].includes(mode)) {
    throw new Error(`invalid code_mode: ${mode}`);
  }
  const allowed = new Set(Array.isArray(raw.readonly_allowed_tools) ? raw.readonly_allowed_tools : DEFAULT_READONLY_TOOLS);
  return {
    mode,
    maxScriptBytes: Number.isSafeInteger(raw.max_script_bytes) && raw.max_script_bytes > 0 ? raw.max_script_bytes : 16384,
    maxNestedCalls: Number.isSafeInteger(raw.max_nested_calls) && raw.max_nested_calls > 0 ? raw.max_nested_calls : 16,
    maxConcurrency: Number.isSafeInteger(raw.max_concurrency) && raw.max_concurrency > 0 ? raw.max_concurrency : 4,
    timeoutMs: Number.isSafeInteger(raw.timeout_ms) && raw.timeout_ms > 0 ? raw.timeout_ms : 15000,
    requireVerifiedNestedHooks: raw.require_verified_nested_hooks !== false,
    readonlyAllowedTools: allowed,
  };
}

export function assessCodeModeCall(event, policy, {nestedHooksVerified = false} = {}) {
  const isExecute = event?.tool === 'execute';
  const isNested = Boolean(event?.codeModeNested || event?.parentTool === 'execute');
  if (!isExecute && !isNested) return null;

  const role = typeof event?.agent === 'string' ? event.agent : 'unknown';
  const effMode = READONLY_ROLES.has(role) && policy.mode === 'controlled' ? 'readonly' : policy.mode;

  if (effMode === 'off') {
    return {
      allowed: false,
      code: 'CODE_MODE_DISABLED',
      mode: effMode,
      reason: 'Code Mode is disabled; use direct native tools.',
      fallback: 'direct_tools',
    };
  }

  // Nested tool call enforcement inside Code Mode
  if (isNested) {
    const tool = String(event.tool ?? '');
    if (effMode === 'readonly' && (!policy.readonlyAllowedTools.has(tool) || MUTATING_OR_PRIVILEGED_TOOLS.has(tool))) {
      return {
        allowed: false,
        code: 'CODE_MODE_READONLY_VIOLATION',
        mode: effMode,
        tool,
        reason: `Nested tool '${tool}' is forbidden in Code Mode ${effMode} mode.`,
        fallback: 'direct_tools',
      };
    }
    return {allowed: true, code: 'OK', mode: effMode, tool, nested: true};
  }

  // Top-level `execute` call checks
  const input = event?.input ?? {};
  const script = typeof input.code === 'string' ? input.code
    : typeof input.script === 'string' ? input.script : '';
  const scriptBytes = Buffer.byteLength(script, 'utf8');
  if (scriptBytes > policy.maxScriptBytes) {
    return {
      allowed: false,
      code: 'CODE_MODE_SCRIPT_TOO_LARGE',
      mode: effMode,
      scriptBytes,
      limit: policy.maxScriptBytes,
      reason: `Code Mode script (${scriptBytes}B) exceeds limit (${policy.maxScriptBytes}B).`,
      fallback: 'direct_tools',
    };
  }
  if (script.includes('opencode:///api')) {
    return {
      allowed: false,
      code: 'CODE_MODE_UNSUPPORTED_2_5_0_API',
      mode: effMode,
      reason: 'opencode:///api is v2.7.0+ and unavailable in target OpenCode 2.5.0.',
      fallback: 'direct_tools',
    };
  }

  // Fail closed when host cannot verify nested tool interception!
  if (policy.requireVerifiedNestedHooks && !nestedHooksVerified) {
    return {
      allowed: false,
      code: 'CODE_MODE_NESTED_HOOKS_UNVERIFIED',
      mode: effMode,
      reason: 'Host nested hook interception is not verified; refusing Code Mode execute to prevent permission bypass.',
      fallback: 'direct_tools',
    };
  }

  const declaredTools = Array.isArray(input.tools) ? input.tools.map(String) : [];
  if (declaredTools.length > policy.maxNestedCalls) {
    return {
      allowed: false,
      code: 'CODE_MODE_TOO_MANY_TOOLS',
      mode: effMode,
      count: declaredTools.length,
      limit: policy.maxNestedCalls,
      reason: 'Declared tool count exceeds max_nested_calls.',
      fallback: 'direct_tools',
    };
  }
  if (effMode === 'readonly') {
    for (const t of declaredTools) {
      if (!policy.readonlyAllowedTools.has(t) || MUTATING_OR_PRIVILEGED_TOOLS.has(t)) {
        return {
          allowed: false,
          code: 'CODE_MODE_READONLY_VIOLATION',
          mode: effMode,
          tool: t,
          reason: `Tool '${t}' is not permitted in readonly Code Mode.`,
          fallback: 'direct_tools',
        };
      }
    }
  }
  if (Number.isFinite(input.concurrency) && input.concurrency > policy.maxConcurrency) {
    return {
      allowed: false,
      code: 'CODE_MODE_CONCURRENCY_LIMIT',
      mode: effMode,
      concurrency: input.concurrency,
      limit: policy.maxConcurrency,
      reason: 'Requested concurrency exceeds policy max_concurrency.',
      fallback: 'direct_tools',
    };
  }
  if (Number.isFinite(input.timeoutMs) && input.timeoutMs > policy.timeoutMs) {
    return {
      allowed: false,
      code: 'CODE_MODE_TIMEOUT_LIMIT',
      mode: effMode,
      timeoutMs: input.timeoutMs,
      limit: policy.timeoutMs,
      reason: 'Requested timeoutMs exceeds policy timeout_ms.',
      fallback: 'direct_tools',
    };
  }

  return {
    allowed: true,
    code: 'OK',
    mode: effMode,
    scriptBytes,
    declaredTools,
    nestedHooksVerified,
  };
}
