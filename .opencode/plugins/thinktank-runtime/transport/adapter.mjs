// In-process OpenCode V2 HTTP Transport Adapter (P2.3: defect convergence & host error contract).
//
// Key P2.3 guarantees:
// - Host Request ID collision protection (never overwrites active request -> HTTP 422 CORRELATION_CONFLICT).
// - Identity consistency check on ALL correlation paths (sessionID/kind/provider/model conflicts rejected).
// - Ownership-verified index cleanup + stale orphan expiry (no leaked contexts when response hook never fires).
// - Non-network local errors return HTTP 422 (empirically verified non-retryable on real OpenCode 2.6.4,
//   unlike HTTP 502 which triggered unwanted retries!).
// - Targeted session.retry guard prevents host from network-retrying our own non-network SSE codes
//   (TOOL_PROTOCOL_MISMATCH / TOOL_SCHEMA_INVALID / BUFFER_LIMIT_EXCEEDED / CORRELATION_*) while
//   leaving INCOMPLETE_TOOL_CALL and real network errors (502/503/504/ECONNRESET) completely untouched!
import {readFileSync} from 'node:fs';
import {randomUUID} from 'node:crypto';
import {rewriteChatRequestBody} from './request.mjs';
import {createResponseTransform, transformNonStreamingJson, DEFAULT_MAX_BUFFER_BYTES} from './response.mjs';
import {SUPPORTED_CODECS} from './codecs/registry.mjs';
import {getActiveWasmHandles, isWasmLoaded} from './codecs/dsml-transcoder.mjs';
import {createAsyncTelemetry} from './telemetry.mjs';

const DEFAULT_STALE_REQUEST_MS = 10 * 60 * 1000; // 10 min orphan expiry for requests that fail before http.response
const NON_RETRYABLE_ADAPTER_CODE_RE = /\b(?:TOOL_PROTOCOL_MISMATCH|TOOL_SCHEMA_INVALID|BUFFER_LIMIT_EXCEEDED|CORRELATION_UNAVAILABLE|CORRELATION_AMBIGUOUS|CORRELATION_CONFLICT|INVALID_TOOL_CHOICE|UNSUPPORTED_TOOL_SCHEMA|upstream_truncated_length|upstream_content_filter)\b/;
const RECOVERABLE_INCOMPLETE_REASON_RE = /^INCOMPLETE_TOOL_ARGUMENT:(?:unclosed_dsml_|truncated_dsml_tag)/;
const SUPPORTED_MODES = Object.freeze(['text-tool', 'native']);
const SUPPORTED_STREAMING_MODES = Object.freeze(['incremental', 'buffered']);
const SUPPORTED_ENGINES = Object.freeze(['rust', 'js']);
const SUPPORTED_SSE_CONTRACTS = Object.freeze(['stop_and_done', 'done_only']);
const DEFAULT_PROTOCOL_RECOVERY_MAX_ATTEMPTS = 2;
const MAX_PROTOCOL_RECOVERY_ATTEMPTS = 5;
const DEFAULT_PROTOCOL_RECOVERY_DELAY_MS = 100;
const REWRITTEN_REQUESTS_SYM = Symbol.for('thinktank.transport.rewrittenRequests');
const rewrittenRequests =
  globalThis[REWRITTEN_REQUESTS_SYM] instanceof WeakSet
    ? globalThis[REWRITTEN_REQUESTS_SYM]
    : (globalThis[REWRITTEN_REQUESTS_SYM] = new WeakSet());

export function isRecoverableProtocolFailure(outcome, reason = '') {
  const r = String(reason || '');
  if (outcome === 'TOOL_PROTOCOL_MISMATCH' || outcome === 'TOOL_SCHEMA_INVALID') {
    return true;
  }
  if (outcome === 'INCOMPLETE_TOOL_CALL' && RECOVERABLE_INCOMPLETE_REASON_RE.test(r)) {
    return true;
  }
  return false;
}

export function buildProtocolCorrectionFeedback({
  outcome,
  reason,
  toolNames = [],
  attempt = 1,
  maxAttempts = 2,
  dialect = 'v41',
}) {
  const r = String(reason || outcome || 'protocol_error');
  const b = '\uff5c';
  const envTag = dialect === 'v32' ? 'function_calls' : dialect === 'v4' ? 'tool_calls' : ' calls';
  const invTag = dialect === 'v41' ? ' invoke' : 'invoke';
  const paramTag = dialect === 'v41' ? ' parameter' : 'parameter';
  let hint = '';
  if (r.startsWith('MISSING_CALLS_ENVELOPE')) {
    hint = `Wrap every <${b}DSML${b}${invTag} ...> inside <${b}DSML${b}${envTag}>...</${b}DSML${b}${envTag}>.`;
  } else if (r.startsWith('ORPHAN_PARAMETER')) {
    hint = `Emit <${b}DSML${b}${envTag}> and <${b}DSML${b}${invTag} name="..."> around every <${b}DSML${b}${paramTag} ...>.`;
  } else if (r.startsWith('UNKNOWN_TOOL:')) {
    const allowed = Array.isArray(toolNames) && toolNames.length > 0 ? toolNames.join(', ') : '(check Available Tools JSON)';
    hint = `Use ONLY a declared tool name from: ${allowed}.`;
  } else if (r.startsWith('TOOL_SCHEMA_INVALID')) {
    hint = 'Provide all required parameters with valid types matching Available Tools JSON.';
  } else if (r.startsWith('INCOMPLETE_TOOL_ARGUMENT')) {
    hint = `Close every </${b}DSML${b}${paramTag}>, </${b}DSML${b}${invTag}>, and </${b}DSML${b}${envTag}> tag cleanly before ending.`;
  } else {
    hint = `Use exact DSML syntax: <${b}DSML${b}${envTag}><${b}DSML${b}${invTag} name="..."><${b}DSML${b}${paramTag} name="..." string="true">...</${b}DSML${b}${paramTag}></${b}DSML${b}${invTag}></${b}DSML${b}${envTag}>.`;
  }
  return [
    `[ThinkTank Protocol Correction ${attempt}/${maxAttempts}]`,
    'The previous tool call was NOT executed.',
    `Reason: ${outcome} (${r}).`,
    hint,
    'Regenerate the intended tool call using the required DSML protocol. Preserve the original task and arguments.',
  ].join(' ');
}

function parseStrictBool(raw, fallback, name) {
  if (raw === undefined || raw === null || raw === '') return fallback;
  if (typeof raw === 'boolean') return raw;
  const s = String(raw).trim().toLowerCase();
  if (s === '1' || s === 'true' || s === 'yes' || s === 'on') return true;
  if (s === '0' || s === 'false' || s === 'no' || s === 'off') return false;
  throw new Error(`Invalid boolean configuration for ${name}: ${String(raw)}`);
}

function parseCsvList(raw, fallback = []) {
  if (typeof raw !== 'string' || !raw.trim()) return [...fallback];
  return raw.split(',').map(s => s.trim()).filter(Boolean);
}

function loadRawProfiles(rawSpec) {
  if (!rawSpec) return null;
  if (Array.isArray(rawSpec)) return rawSpec;
  if (typeof rawSpec === 'object' && Array.isArray(rawSpec.profiles)) return rawSpec.profiles;
  if (typeof rawSpec === 'string') {
    const trimmed = rawSpec.trim();
    if (!trimmed) return null;
    const jsonText = trimmed.startsWith('{') || trimmed.startsWith('[')
      ? trimmed
      : readFileSync(trimmed, 'utf8');
    const parsed = JSON.parse(jsonText);
    return Array.isArray(parsed) ? parsed : (Array.isArray(parsed?.profiles) ? parsed.profiles : null);
  }
  return null;
}

function normalizeProfile(entry, defaults) {
  const mode = String(entry.mode ?? 'text-tool').trim().toLowerCase();
  if (!SUPPORTED_MODES.includes(mode)) {
    throw new Error(`Invalid mode in transport profile: ${mode} (expected: ${SUPPORTED_MODES.join(', ')})`);
  }
  const codec = String(entry.codec ?? defaults.codecName).trim().toLowerCase();
  if (mode === 'text-tool' && !SUPPORTED_CODECS.includes(codec)) {
    throw new Error(`Invalid codec in transport profile: ${codec} (expected: ${SUPPORTED_CODECS.join(', ')})`);
  }
  const rawStreaming = String(
    defaults.explicitStreamingMode
    ?? entry.streamingMode
    ?? defaults.streamingMode
    ?? (codec === 'dsml' ? 'incremental' : 'buffered'),
  ).trim().toLowerCase();
  if (!SUPPORTED_STREAMING_MODES.includes(rawStreaming)) {
    throw new Error(`Invalid streamingMode in transport profile: ${rawStreaming} (expected: ${SUPPORTED_STREAMING_MODES.join(', ')})`);
  }
  const streamingMode = codec === 'dsml' ? rawStreaming : 'buffered';
  const rawEngine = String(defaults.explicitEngine ?? entry.engine ?? defaults.engine ?? 'rust').trim().toLowerCase();
  if (!SUPPORTED_ENGINES.includes(rawEngine)) {
    throw new Error(`Invalid engine in transport profile: ${rawEngine} (expected: ${SUPPORTED_ENGINES.join(', ')})`);
  }
  const rawContract = String(defaults.explicitSseEndContract ?? entry.sseEndContract ?? defaults.sseEndContract ?? 'stop_and_done').trim().toLowerCase();
  if (!SUPPORTED_SSE_CONTRACTS.includes(rawContract)) {
    throw new Error(`Invalid sseEndContract in transport profile: ${rawContract} (expected: ${SUPPORTED_SSE_CONTRACTS.join(', ')})`);
  }
  return Object.freeze({
    provider: typeof entry.provider === 'string' && entry.provider.trim() ? entry.provider.trim() : null,
    model: typeof entry.model === 'string' && entry.model.trim() ? entry.model.trim() : null,
    mode,
    codec,
    streamingMode,
    engine: rawEngine,
    sseEndContract: rawContract,
    dsmlDialect: String(entry.dsmlDialect ?? defaults.dsmlDialect ?? 'auto').trim().toLowerCase(),
    dsmlBar: String(entry.dsmlBar ?? defaults.dsmlBar).trim().toLowerCase(),
    dsmlEnvelope: String(entry.dsmlEnvelope ?? defaults.dsmlEnvelope).trim().toLowerCase(),
    allowOmittedOuterClose: entry.allowOmittedOuterClose !== undefined
      ? Boolean(entry.allowOmittedOuterClose)
      : defaults.allowOmittedOuterClose,
    allowBareInvoke: entry.allowBareInvoke !== undefined
      ? Boolean(entry.allowBareInvoke)
      : defaults.allowBareInvoke,
    requestKinds: new Set(
      Array.isArray(entry.requestKinds) && entry.requestKinds.length > 0
        ? entry.requestKinds
        : [...defaults.requestKinds],
    ),
  });
}

export function loadAdapterConfig(env = process.env, overrides = {}) {
  const policyDefaults = overrides.policyDefaults && typeof overrides.policyDefaults === 'object'
    ? overrides.policyDefaults
    : {};

  // Level 1: Global master switch (THINKTANK_TRANSPORT_ENABLED=0 overrides ALL model profiles!).
  const policyEnabled = parseStrictBool(policyDefaults.enabled, false, 'policy.transport_adapter.enabled');
  const envEnabledRaw = env.THINKTANK_TRANSPORT_ENABLED;
  const enabled = overrides.enabled !== undefined
    ? parseStrictBool(overrides.enabled, false, 'overrides.enabled')
    : (envEnabledRaw !== undefined && envEnabledRaw !== ''
      ? parseStrictBool(envEnabledRaw, false, 'THINKTANK_TRANSPORT_ENABLED')
      : policyEnabled);

  const proxyActive = overrides.proxyActive !== undefined
    ? Boolean(overrides.proxyActive)
    : parseStrictBool(env.THINKTANK_TOOL_STREAM_PROXY, false, 'THINKTANK_TOOL_STREAM_PROXY');

  // Prevent double DSML conversion when external local proxy AND in-process adapter are both enabled.
  if (enabled && proxyActive) {
    throw new Error(
      'TRANSPORT_PROXY_CONFLICT: THINKTANK_TRANSPORT_ENABLED=1 cannot be used together with THINKTANK_TOOL_STREAM_PROXY=1 (double DSML conversion prevented; disable one of them)',
    );
  }

  const requestKinds = overrides.requestKinds instanceof Set
    ? overrides.requestKinds
    : new Set(Array.isArray(overrides.requestKinds) ? overrides.requestKinds : parseCsvList(env.THINKTANK_TRANSPORT_KINDS ?? 'primary', ['primary']));
  const codecName = String(overrides.codec ?? env.THINKTANK_TRANSPORT_CODEC ?? policyDefaults.codec ?? 'dsml').trim().toLowerCase();
  if (!SUPPORTED_CODECS.includes(codecName)) {
    throw new Error(`Invalid THINKTANK_TRANSPORT_CODEC: ${codecName} (expected: ${SUPPORTED_CODECS.join(', ')})`);
  }
  const dsmlBar = String(overrides.dsmlBar ?? env.THINKTANK_TRANSPORT_DSML_BAR ?? 'fullwidth').trim().toLowerCase();
  const dsmlEnvelope = String(overrides.dsmlEnvelope ?? env.THINKTANK_TRANSPORT_DSML_ENVELOPE ?? '').trim().toLowerCase();
  const dsmlDialect = String(overrides.dsmlDialect ?? env.THINKTANK_TRANSPORT_DSML_DIALECT ?? 'auto').trim().toLowerCase();

  // Level 2: Explicit env/override streamingMode & engine override profile defaults (e.g. instant JS fallback!).
  const explicitStreamingModeRaw = overrides.streamingMode ?? (env.THINKTANK_TRANSPORT_STREAMING_MODE || null);
  const explicitStreamingMode = explicitStreamingModeRaw ? String(explicitStreamingModeRaw).trim().toLowerCase() : null;
  if (explicitStreamingMode && !SUPPORTED_STREAMING_MODES.includes(explicitStreamingMode)) {
    throw new Error(`Invalid THINKTANK_TRANSPORT_STREAMING_MODE: ${explicitStreamingMode} (expected: ${SUPPORTED_STREAMING_MODES.join(', ')})`);
  }
  const streamingMode = explicitStreamingMode ?? String(policyDefaults.streaming_mode ?? 'incremental').trim().toLowerCase();
  if (!SUPPORTED_STREAMING_MODES.includes(streamingMode)) {
    throw new Error(`Invalid policy streaming_mode: ${streamingMode} (expected: ${SUPPORTED_STREAMING_MODES.join(', ')})`);
  }

  const explicitEngineRaw = overrides.engine ?? (env.THINKTANK_TRANSPORT_ENGINE || null);
  const explicitEngine = explicitEngineRaw ? String(explicitEngineRaw).trim().toLowerCase() : null;
  if (explicitEngine && !SUPPORTED_ENGINES.includes(explicitEngine)) {
    throw new Error(`Invalid THINKTANK_TRANSPORT_ENGINE: ${explicitEngine} (expected: ${SUPPORTED_ENGINES.join(', ')})`);
  }
  const engine = explicitEngine ?? String(policyDefaults.engine ?? 'rust').trim().toLowerCase();
  if (!SUPPORTED_ENGINES.includes(engine)) {
    throw new Error(`Invalid policy engine: ${engine} (expected: ${SUPPORTED_ENGINES.join(', ')})`);
  }

  const explicitContractRaw = overrides.sseEndContract ?? (env.THINKTANK_TRANSPORT_SSE_END_CONTRACT || null);
  const explicitSseEndContract = explicitContractRaw ? String(explicitContractRaw).trim().toLowerCase() : null;
  if (explicitSseEndContract && !SUPPORTED_SSE_CONTRACTS.includes(explicitSseEndContract)) {
    throw new Error(`Invalid THINKTANK_TRANSPORT_SSE_END_CONTRACT: ${explicitSseEndContract} (expected: ${SUPPORTED_SSE_CONTRACTS.join(', ')})`);
  }
  const sseEndContract = explicitSseEndContract ?? String(policyDefaults.sse_end_contract ?? 'stop_and_done').trim().toLowerCase();
  if (!SUPPORTED_SSE_CONTRACTS.includes(sseEndContract)) {
    throw new Error(`Invalid policy sse_end_contract: ${sseEndContract} (expected: ${SUPPORTED_SSE_CONTRACTS.join(', ')})`);
  }

  const allowOmittedOuterClose = overrides.allowOmittedOuterClose !== undefined
    ? parseStrictBool(overrides.allowOmittedOuterClose, true, 'overrides.allowOmittedOuterClose')
    : parseStrictBool(
      env.THINKTANK_TRANSPORT_ALLOW_OMITTED_OUTER_CLOSE,
      parseStrictBool(policyDefaults.allow_omitted_outer_close, true, 'policy.allow_omitted_outer_close'),
      'THINKTANK_TRANSPORT_ALLOW_OMITTED_OUTER_CLOSE',
    );
  const allowBareInvoke = overrides.allowBareInvoke !== undefined
    ? parseStrictBool(overrides.allowBareInvoke, true, 'overrides.allowBareInvoke')
    : parseStrictBool(
      env.THINKTANK_TRANSPORT_ALLOW_BARE_INVOKE,
      parseStrictBool(policyDefaults.allow_bare_invoke, true, 'policy.allow_bare_invoke'),
      'THINKTANK_TRANSPORT_ALLOW_BARE_INVOKE',
    );

  // Protocol Recovery independent switch (automatically OFF whenever Transport global switch is OFF).
  const policyPr = (policyDefaults.protocol_recovery && typeof policyDefaults.protocol_recovery === 'object')
    ? policyDefaults.protocol_recovery
    : ((policyDefaults.protocolRecovery && typeof policyDefaults.protocolRecovery === 'object')
      ? policyDefaults.protocolRecovery
      : {});
  const overridePr = overrides.protocolRecovery && typeof overrides.protocolRecovery === 'object'
    ? overrides.protocolRecovery
    : {};
  const rawPrEnabled = overridePr.enabled !== undefined
    ? parseStrictBool(overridePr.enabled, true, 'overrides.protocolRecovery.enabled')
    : parseStrictBool(
      env.THINKTANK_TRANSPORT_PROTOCOL_RECOVERY,
      parseStrictBool(policyPr.enabled, true, 'policy.protocol_recovery.enabled'),
      'THINKTANK_TRANSPORT_PROTOCOL_RECOVERY',
    );
  const rawPrMax = overridePr.maxAttempts !== undefined
    ? Number(overridePr.maxAttempts)
    : (env.THINKTANK_TRANSPORT_PROTOCOL_RECOVERY_MAX_ATTEMPTS !== undefined && env.THINKTANK_TRANSPORT_PROTOCOL_RECOVERY_MAX_ATTEMPTS !== ''
      ? Number(env.THINKTANK_TRANSPORT_PROTOCOL_RECOVERY_MAX_ATTEMPTS)
      : Number(policyPr.max_attempts ?? policyPr.maxAttempts ?? DEFAULT_PROTOCOL_RECOVERY_MAX_ATTEMPTS));
  if (!Number.isSafeInteger(rawPrMax) || rawPrMax < 0 || rawPrMax > MAX_PROTOCOL_RECOVERY_ATTEMPTS) {
    throw new Error(`Invalid protocolRecovery.maxAttempts: ${rawPrMax} (expected integer 0..${MAX_PROTOCOL_RECOVERY_ATTEMPTS})`);
  }
  const rawPrDelay = Number(overridePr.delayMs ?? policyPr.delay_ms ?? DEFAULT_PROTOCOL_RECOVERY_DELAY_MS);
  const prDelayMs = Number.isFinite(rawPrDelay) && rawPrDelay >= 0 && rawPrDelay <= 10000 ? Math.round(rawPrDelay) : DEFAULT_PROTOCOL_RECOVERY_DELAY_MS;
  const protocolRecovery = Object.freeze({
    enabled: enabled ? Boolean(rawPrEnabled && rawPrMax > 0) : false,
    maxAttempts: enabled ? rawPrMax : 0,
    delayMs: prDelayMs,
  });
  const rawMaxBuf = Number(overrides.maxBufferBytes ?? env.THINKTANK_TRANSPORT_MAX_BUFFER_BYTES ?? DEFAULT_MAX_BUFFER_BYTES);
  const maxBufferBytes = Number.isSafeInteger(rawMaxBuf) && rawMaxBuf >= 4096 ? rawMaxBuf : DEFAULT_MAX_BUFFER_BYTES;
  const rawStaleMs = Number(overrides.staleRequestTimeoutMs ?? env.THINKTANK_TRANSPORT_STALE_MS ?? DEFAULT_STALE_REQUEST_MS);
  const staleRequestTimeoutMs = Number.isFinite(rawStaleMs) && rawStaleMs >= 100 ? rawStaleMs : DEFAULT_STALE_REQUEST_MS;
  const telemetryPath = overrides.telemetryPath ?? (env.THINKTANK_TRANSPORT_TELEMETRY || null);
  const telemetryIsolateByPid = overrides.telemetryIsolateByPid !== undefined
    ? Boolean(overrides.telemetryIsolateByPid)
    : parseStrictBool(env.THINKTANK_TRANSPORT_TELEMETRY_PER_PID, false, 'THINKTANK_TRANSPORT_TELEMETRY_PER_PID');
  const preserveReasoningContent = overrides.preserveReasoningContent !== undefined
    ? Boolean(overrides.preserveReasoningContent)
    : parseStrictBool(env.THINKTANK_TRANSPORT_PRESERVE_REASONING, true, 'THINKTANK_TRANSPORT_PRESERVE_REASONING');

  const defaults = {
    codecName,
    dsmlBar,
    dsmlEnvelope,
    dsmlDialect,
    streamingMode,
    explicitStreamingMode,
    engine,
    explicitEngine,
    sseEndContract,
    explicitSseEndContract,
    allowOmittedOuterClose,
    allowBareInvoke,
    requestKinds,
  };
  const profiles = [];

  // Level 3: Profile precedence: explicit profiles > explicit models > policy.json profiles.
  const explicitProfiles = loadRawProfiles(overrides.profiles ?? env.THINKTANK_TRANSPORT_PROFILES);
  if (explicitProfiles) {
    for (const p of explicitProfiles) {
      if (p && typeof p === 'object') profiles.push(normalizeProfile(p, defaults));
    }
  } else {
    const models = overrides.models instanceof Set
      ? [...overrides.models]
      : Array.isArray(overrides.models)
        ? overrides.models
        : parseCsvList(env.THINKTANK_TRANSPORT_MODEL ?? env.HOOK_PROBE_MODEL ?? '');
    const providers = overrides.providers instanceof Set
      ? [...overrides.providers]
      : Array.isArray(overrides.providers)
        ? overrides.providers
        : parseCsvList(env.THINKTANK_TRANSPORT_PROVIDER ?? '');
    if (models.length > 0) {
      for (const rawModel of models) {
        if (rawModel.includes('/')) {
          const [p, m] = rawModel.split('/', 2);
          profiles.push(normalizeProfile({provider: p, model: m, mode: 'text-tool'}, defaults));
        } else if (providers.length > 0) {
          for (const p of providers) {
            profiles.push(normalizeProfile({provider: p, model: rawModel, mode: 'text-tool'}, defaults));
          }
        } else {
          profiles.push(normalizeProfile({provider: null, model: rawModel, mode: 'text-tool'}, defaults));
        }
      }
    } else if (Array.isArray(policyDefaults.profiles)) {
      for (const p of policyDefaults.profiles) {
        if (p && typeof p === 'object') profiles.push(normalizeProfile(p, defaults));
      }
    }
  }

  return Object.freeze({
    enabled,
    proxyActive,
    defaultMode: 'native',
    engine,
    streamingMode,
    sseEndContract,
    allowBareInvoke,
    protocolRecovery,
    profiles: Object.freeze(profiles),
    requestKinds,
    maxBufferBytes,
    staleRequestTimeoutMs,
    telemetryPath,
    telemetryIsolateByPid,
    preserveReasoningContent,
    emitChunkSize: overrides.emitChunkSize ?? 16384,
  });
}

export function extractEventModel(event) {
  const m = event?.model;
  const providerID =
    event?.providerID
    ?? event?.providerId
    ?? (m && typeof m === 'object' ? (m.providerID ?? m.providerId ?? m.provider) : null)
    ?? null;
  const modelID =
    event?.modelID
    ?? event?.modelId
    ?? (typeof m === 'string' ? m : (m && typeof m === 'object' ? (m.id ?? m.modelID ?? m.name) : null))
    ?? null;
  return {
    providerID: typeof providerID === 'string' && providerID.trim() ? providerID.trim() : null,
    modelID: typeof modelID === 'string' && modelID.trim() ? modelID.trim() : null,
  };
}

export function extractHostRequestId(event) {
  const raw = event?.requestID ?? event?.requestId ?? event?.id ?? null;
  return typeof raw === 'string' && raw.trim() ? raw.trim() : null;
}

export function resolveTransportProfile({providerID, modelID}, cfg) {
  if (!modelID || !Array.isArray(cfg.profiles) || cfg.profiles.length === 0) return null;
  const bareModel = modelID.includes('/') ? modelID.slice(modelID.indexOf('/') + 1) : modelID;
  const effectiveProvider = providerID ?? (modelID.includes('/') ? modelID.slice(0, modelID.indexOf('/')) : null);

  for (const p of cfg.profiles) {
    if (p.provider && p.model && effectiveProvider === p.provider && (p.model === modelID || p.model === bareModel)) {
      return p;
    }
  }
  for (const p of cfg.profiles) {
    if (!p.provider && p.model && (p.model === modelID || p.model === bareModel)) {
      return p;
    }
  }
  return null;
}

function hasIdentityConflict(reqCtx, e) {
  if (e.sessionID && reqCtx.sessionID && e.sessionID !== reqCtx.sessionID) {
    return `session_mismatch:${reqCtx.sessionID}!=${e.sessionID}`;
  }
  if (e.kind && reqCtx.kind && e.kind !== reqCtx.kind) {
    return `kind_mismatch:${reqCtx.kind}!=${e.kind}`;
  }
  const evModel = extractEventModel(e);
  if (evModel.providerID && reqCtx.providerID && evModel.providerID !== reqCtx.providerID) {
    return `provider_mismatch:${reqCtx.providerID}!=${evModel.providerID}`;
  }
  if (evModel.modelID && reqCtx.model) {
    const bareEv = evModel.modelID.includes('/') ? evModel.modelID.slice(evModel.modelID.indexOf('/') + 1) : evModel.modelID;
    const bareCtx = reqCtx.model.includes('/') ? reqCtx.model.slice(reqCtx.model.indexOf('/') + 1) : reqCtx.model;
    if (evModel.modelID !== reqCtx.model && bareEv !== bareCtx) {
      return `model_mismatch:${reqCtx.model}!=${evModel.modelID}`;
    }
  }
  return null;
}

function makeNonRetryableJsonResponse(code, type, message, status = 422) {
  return new Response(
    JSON.stringify({error: {message: `${code}: ${message}`, type, code}}),
    {status, headers: {'content-type': 'application/json'}},
  );
}

export async function setupTransportAdapter(ctx, opts = {}) {
  const cfg = loadAdapterConfig(opts.env ?? process.env, opts);
  const now = opts.now ?? Date.now;
  const telemetry = createAsyncTelemetry({
    filePath: cfg.telemetryPath,
    isolateByPid: cfg.telemetryIsolateByPid,
    report: opts.report ?? (x => console.error('[thinktank-transport]', JSON.stringify(x))),
  });
  const log = telemetry.log;
  const emitAudit = payload => {
    log({step: payload.kind ?? 'audit', ...payload});
    if (typeof opts.onAuditEvent === 'function') {
      try { opts.onAuditEvent(payload); } catch {}
    }
  };

  if (!cfg.enabled) {
    log({
      step: 'transport-disabled',
      enabled: false,
      default_mode: cfg.defaultMode,
      protocol_recovery_enabled: false,
      wasm_loaded: isWasmLoaded(),
      proxy_active: cfg.proxyActive,
    });
    const noop = async () => { await telemetry.flush(); };
    noop.diagnostics = () => ({
      enabled: false,
      protocolRecoveryEnabled: false,
      activeCount: 0,
      registeredSlots: 0,
      hostReqIds: 0,
      wasmHandles: getActiveWasmHandles(),
      wasmLoaded: isWasmLoaded(),
      telemetry: telemetry.stats(),
    });
    noop.onSessionReset = () => {};
    noop.onSessionDeleted = () => {};
    return noop;
  }
  if (cfg.profiles.length === 0) {
    throw new Error('THINKTANK_TRANSPORT_MODEL, THINKTANK_TRANSPORT_PROFILES, or policy.transport_adapter.profiles is required when THINKTANK_TRANSPORT_ENABLED=1');
  }

  const byHostReqId = new Map();
  const byRequest = new WeakMap();
  const bySignal = new WeakMap();
  const registeredBySessionKind = new Map();
  const activeContexts = new Set();
  const consumedRequests = new WeakSet();
  const consumedResponses = new WeakSet();
  const toolStartTimes = new Map();
  const registrations = [];
  // Per-session protocol recovery state (strictly isolated by sessionID; separate from network retries!)
  const pendingFailureBySession = new Map();
  const protocolAttemptsBySession = new Map();
  const activeCorrectionTicketBySession = new Map();
  let totalProtocolCorrections = 0;
  let totalProtocolExhausted = 0;
  let totalProtocolBlockedUnknown = 0;

  const addSignalEntry = (sig, reqCtx) => {
    if (!sig || typeof sig !== 'object') return;
    let set = bySignal.get(sig);
    if (!set) {
      set = new Set();
      bySignal.set(sig, set);
    }
    set.add(reqCtx);
  };

  const removeSignalEntry = (sig, reqCtx) => {
    if (!sig || typeof sig !== 'object') return;
    const set = bySignal.get(sig);
    if (!set) return;
    set.delete(reqCtx);
    if (set.size === 0) bySignal.delete(sig);
  };

  const addRegisteredSlot = reqCtx => {
    let set = registeredBySessionKind.get(reqCtx.sessionKindKey);
    if (!set) {
      set = new Set();
      registeredBySessionKind.set(reqCtx.sessionKindKey, set);
    }
    set.add(reqCtx);
  };

  const removeRegisteredSlot = reqCtx => {
    const set = registeredBySessionKind.get(reqCtx.sessionKindKey);
    if (!set) return;
    set.delete(reqCtx);
    if (set.size === 0) registeredBySessionKind.delete(reqCtx.sessionKindKey);
  };

  const sweepStaleOrphans = currentMs => {
    for (const reqCtx of [...activeContexts]) {
      if (reqCtx.state === 'REGISTERED' && currentMs - reqCtx.startedAtMs >= cfg.staleRequestTimeoutMs) {
        if (reqCtx.cleanup('FAILED')) {
          log({
            step: 'request-orphan-expired',
            requestId: reqCtx.requestId,
            sessionID: reqCtx.sessionID,
            kind: reqCtx.kind,
            age_ms: currentMs - reqCtx.startedAtMs,
            active_requests: activeContexts.size,
          });
        }
      }
    }
  };

  const createLifecycleContext = (base, {hostRequestId, reqObj, signals}) => {
    const sigList = [...new Set((signals ?? []).filter(s => s && typeof s === 'object'))];
    const detachFns = [];
    const reqCtx = {
      ...base,
      hostRequestId,
      requestObj: reqObj,
      signals: sigList,
      state: 'REGISTERED',
      cleaned: false,
      aborted: sigList.some(s => s.aborted === true),
      isAborted() {
        return this.aborted || this.signals.some(s => s.aborted === true);
      },
      registerDisposer(fn) {
        if (typeof fn !== 'function') return;
        if (this.cleaned) {
          try { fn(); } catch {}
          return;
        }
        detachFns.push(fn);
      },
      transition(nextState) {
        if (this.cleaned) return false;
        this.state = nextState;
        return true;
      },
      // Ownership-checked detach from pending correlation maps when response attaches.
      markAttached(correlation) {
        this.correlation = correlation;
        this.state = 'ATTACHED';
        if (this.hostRequestId && byHostReqId.get(this.hostRequestId) === this) {
          byHostReqId.delete(this.hostRequestId);
        }
        if (this.requestObj) {
          if (byRequest.get(this.requestObj) === this) byRequest.delete(this.requestObj);
          consumedRequests.add(this.requestObj);
        }
        for (const s of this.signals) removeSignalEntry(s, this);
        removeRegisteredSlot(this);
      },
      // Ownership-checked idempotent terminal cleanup.
      cleanup(terminalState) {
        if (this.cleaned) return false;
        this.cleaned = true;
        this.state = terminalState;
        if (this.hostRequestId && byHostReqId.get(this.hostRequestId) === this) {
          byHostReqId.delete(this.hostRequestId);
        }
        if (this.requestObj && byRequest.get(this.requestObj) === this) {
          byRequest.delete(this.requestObj);
        }
        for (const s of this.signals) removeSignalEntry(s, this);
        removeRegisteredSlot(this);
        activeContexts.delete(this);
        for (const fn of detachFns) {
          try { fn(); } catch {}
        }
        detachFns.length = 0;
        return true;
      },
    };

    activeContexts.add(reqCtx);
    addRegisteredSlot(reqCtx);
    if (hostRequestId) byHostReqId.set(hostRequestId, reqCtx);
    if (reqObj) byRequest.set(reqObj, reqCtx);
    for (const sig of sigList) {
      addSignalEntry(sig, reqCtx);
      if (typeof sig.addEventListener === 'function') {
        const onAbort = () => {
          reqCtx.aborted = true;
          if (reqCtx.cleaned) return;
          const prevState = reqCtx.state;
          if (reqCtx.cleanup('CANCELLED')) {
            log({
              step: 'request-aborted',
              requestId: reqCtx.requestId,
              sessionID: reqCtx.sessionID,
              kind: reqCtx.kind,
              prev_state: prevState,
              lifecycle_state: 'CANCELLED',
              active_requests: activeContexts.size,
              wasm_handles_active: getActiveWasmHandles(),
            });
          }
        };
        if (sig.aborted) {
          onAbort();
        } else {
          sig.addEventListener('abort', onAbort, {once: true});
          detachFns.push(() => sig.removeEventListener('abort', onAbort));
        }
      }
    }
    return reqCtx;
  };

  const matchPendingStrict = e => {
    const hostReqId = extractHostRequestId(e);
    if (hostReqId && byHostReqId.has(hostReqId)) {
      const ctxObj = byHostReqId.get(hostReqId);
      if (ctxObj.state === 'REGISTERED') {
        const conflict = hasIdentityConflict(ctxObj, e);
        if (conflict) return {status: 'CONFLICT', reason: conflict};
        return {status: 'MATCHED', correlation: 'request_id', reqCtx: ctxObj};
      }
    }
    if (e.request && byRequest.has(e.request)) {
      const ctxObj = byRequest.get(e.request);
      if (ctxObj.state === 'REGISTERED') {
        const conflict = hasIdentityConflict(ctxObj, e);
        if (conflict) return {status: 'CONFLICT', reason: conflict};
        return {status: 'MATCHED', correlation: 'request_ref', reqCtx: ctxObj};
      }
    }
    const sig = e.request?.signal;
    if (sig && bySignal.has(sig)) {
      const candidates = [...bySignal.get(sig)].filter(c => c.state === 'REGISTERED' && !hasIdentityConflict(c, e));
      if (candidates.length === 1) {
        return {status: 'MATCHED', correlation: 'signal_ref', reqCtx: candidates[0]};
      }
      if (candidates.length > 1) {
        return {status: 'AMBIGUOUS', candidateCount: candidates.length};
      }
    }
    return {status: 'NONE'};
  };

  const hook = async (domain, name, fn) => {
    const reg = await domain.hook(name, fn);
    if (reg && typeof reg.dispose === 'function') registrations.push(reg);
  };

  await hook(ctx.session, 'http.request', async e => {
    if (!e || !cfg.requestKinds.has(e.kind)) return;
    sweepStaleOrphans(now());
    const r = e.request;
    if (!r || r.method !== 'POST' || !r.body) return;
    if (rewrittenRequests.has(r)) return;
    let pathname = '';
    try {
      pathname = new URL(r.url).pathname;
    } catch {
      return;
    }
    if (!pathname.endsWith('/chat/completions')) return;

    const evModel = extractEventModel(e);
    if (evModel.modelID) {
      const fastProf = resolveTransportProfile(evModel, cfg);
      if (!fastProf || fastProf.mode !== 'text-tool' || !fastProf.requestKinds.has(e.kind)) {
        return;
      }
    }

    const hostReqId = extractHostRequestId(e);
    if (hostReqId && byHostReqId.has(hostReqId)) {
      // NEVER overwrite an active request with a colliding requestID!
      log({
        step: 'request-id-conflict',
        code: 'CORRELATION_CONFLICT',
        error_type: 'adapter.infrastructure',
        hostRequestId: hostReqId,
        sessionID: e.sessionID ?? null,
      });
      throw new Error(`CORRELATION_CONFLICT: duplicate active host requestID ${hostReqId}`);
    }

    const [a, b] = r.body.tee();
    const baseInit = {
      method: r.method,
      headers: new Headers(r.headers),
      duplex: 'half',
      signal: r.signal,
    };
    e.request = new Request(r.url, {...baseInit, body: b});

    let body;
    try {
      body = JSON.parse(await new Response(a).text());
    } catch {
      log({step: 'request-parse-failed', sessionID: e.sessionID ?? null, kind: e.kind});
      return;
    }

    const effectiveModel = {
      providerID: evModel.providerID,
      modelID: typeof body?.model === 'string' && body.model.trim() ? body.model.trim() : evModel.modelID,
    };
    const profile = resolveTransportProfile(effectiveModel, cfg);
    if (!profile || profile.mode !== 'text-tool' || !profile.requestKinds.has(e.kind)) {
      return;
    }

    const rw = rewriteChatRequestBody(body, {
      codecName: profile.codec,
      dsmlBar: profile.dsmlBar,
      dsmlEnvelope: profile.dsmlEnvelope,
      dsmlDialect: profile.dsmlDialect,
      engine: profile.engine,
      allowOmittedOuterClose: profile.allowOmittedOuterClose,
      allowBareInvoke: profile.allowBareInvoke,
      preserveReasoningContent: cfg.preserveReasoningContent,
      now,
    });
    if (!rw) {
      return;
    }
    if (!rw.ok) {
      b.cancel().catch(() => {});
      log({
        step: 'request-rejected',
        code: rw.errorCode,
        error_type: 'protocol.schema_invalid',
        reason: rw.errorReason,
        sessionID: e.sessionID ?? null,
      });
      throw new Error(`${rw.errorCode}: ${rw.errorReason}`);
    }

    // Consume single-use protocol correction ticket if scheduled for this session
    let correctionTicket = null;
    if (e.sessionID && activeCorrectionTicketBySession.has(e.sessionID)) {
      correctionTicket = activeCorrectionTicketBySession.get(e.sessionID);
      activeCorrectionTicketBySession.delete(e.sessionID);
      rw.rewrittenBody.messages = [
        ...(Array.isArray(rw.rewrittenBody.messages) ? rw.rewrittenBody.messages : []),
        {role: 'user', content: correctionTicket.feedbackText},
      ];
      emitAudit({
        kind: 'protocol_recovery',
        action: 'INJECTED',
        session: e.sessionID,
        attempt: correctionTicket.attempt,
        maxAttempts: correctionTicket.maxAttempts,
        outcome: correctionTicket.outcome,
        reason: correctionTicket.reason,
      });
    }

    const headers = new Headers(r.headers);
    headers.delete('content-length');
    headers.delete('content-encoding');
    headers.set('accept-encoding', 'identity');

    const rewrittenReq = new Request(r.url, {
      ...baseInit,
      headers,
      body: JSON.stringify(rw.rewrittenBody),
    });
    rewrittenRequests.add(rewrittenReq);
    e.request = rewrittenReq;
    b.cancel().catch(() => {});

    const requestId = `ttreq_${randomUUID().replaceAll('-', '').slice(0, 12)}`;
    const reqCtx = createLifecycleContext(
      {
        requestId,
        sessionID: e.sessionID ?? null,
        agent: e.agent ?? null,
        kind: e.kind,
        providerID: effectiveModel.providerID,
        model: effectiveModel.modelID,
        codec: rw.codec,
        codecName: rw.codecName,
        dialect: rw.dialect,
        engine: profile.engine,
        streamingMode: profile.streamingMode,
        sseEndContract: profile.sseEndContract,
        allowOmittedOuterClose: profile.allowOmittedOuterClose,
        allowBareInvoke: profile.allowBareInvoke,
        isProtocolCorrection: Boolean(correctionTicket),
        protocolCorrectionAttempt: correctionTicket?.attempt ?? 0,
        toolsExecuted: 0,
        token: rw.token,
        toolMap: rw.toolMap,
        toolChoice: rw.toolChoice,
        parallelToolCalls: rw.parallelToolCalls,
        rewriteMs: rw.rewriteMs,
        startedAtMs: now(),
        sessionKindKey: `${e.sessionID ?? ''}:${e.kind ?? ''}`,
      },
      {
        hostRequestId: hostReqId,
        reqObj: rewrittenReq,
        signals: [r.signal, rewrittenReq.signal],
      },
    );

    log({
      step: 'request-rewritten',
      requestId,
      sessionID: reqCtx.sessionID,
      agent: reqCtx.agent,
      kind: reqCtx.kind,
      providerID: reqCtx.providerID,
      model: reqCtx.model,
      codec: reqCtx.codecName,
      toolChoice: reqCtx.toolChoice.mode,
      parallelToolCalls: reqCtx.parallelToolCalls,
      beforeTools: rw.beforeToolsCount,
      afterTools: 0,
      rewrite_ms: rw.rewriteMs,
      stream: rw.rewrittenBody.stream !== false,
      active_requests: activeContexts.size,
    });
  });

  await hook(ctx.session, 'http.response', async e => {
    if (!e || !cfg.requestKinds.has(e.kind)) return;
    sweepStaleOrphans(now());

    if ((e.response && consumedResponses.has(e.response)) || (e.request && consumedRequests.has(e.request))) {
      log({step: 'response-duplicate-ignored', sessionID: e.sessionID ?? null, kind: e.kind});
      return;
    }

    const match = matchPendingStrict(e);
    if (match.status === 'CONFLICT') {
      log({
        step: 'correlation-conflict',
        outcome: 'CORRELATION_CONFLICT',
        error_type: 'adapter.infrastructure',
        reason: match.reason,
        sessionID: e.sessionID ?? null,
        kind: e.kind,
      });
      e.response = makeNonRetryableJsonResponse('CORRELATION_CONFLICT', 'adapter.infrastructure', match.reason, 422);
      consumedResponses.add(e.response);
      return;
    }

    if (match.status === 'AMBIGUOUS') {
      log({
        step: 'correlation-ambiguous',
        outcome: 'CORRELATION_AMBIGUOUS',
        error_type: 'adapter.infrastructure',
        sessionID: e.sessionID ?? null,
        kind: e.kind,
        candidate_count: match.candidateCount,
      });
      e.response = makeNonRetryableJsonResponse(
        'CORRELATION_AMBIGUOUS',
        'adapter.infrastructure',
        `${match.candidateCount} active requests share the same AbortSignal without unique Request identity`,
        422,
      );
      consumedResponses.add(e.response);
      return;
    }

    if (match.status === 'NONE') {
      const skKey = `${e.sessionID ?? ''}:${e.kind ?? ''}`;
      const unattached = registeredBySessionKind.get(skKey);
      const evModel = extractEventModel(e);
      const prof = evModel.modelID ? resolveTransportProfile(evModel, cfg) : null;
      if (unattached && unattached.size > 0 && (!evModel.modelID || (prof && prof.mode === 'text-tool'))) {
        log({
          step: 'correlation-miss',
          outcome: 'CORRELATION_UNAVAILABLE',
          error_type: 'adapter.infrastructure',
          sessionID: e.sessionID ?? null,
          kind: e.kind,
          unattached_count: unattached.size,
          hasRequest: Boolean(e.request),
          hasSignal: Boolean(e.request?.signal),
        });
        e.response = makeNonRetryableJsonResponse(
          'CORRELATION_UNAVAILABLE',
          'adapter.infrastructure',
          'host http.response did not preserve Request ID, Request ref, or unique AbortSignal',
          422,
        );
        consumedResponses.add(e.response);
      }
      return;
    }

    const reqCtx = match.reqCtx;
    reqCtx.markAttached(match.correlation);

    const r = e.response;
    if (!r) {
      reqCtx.cleanup('FAILED');
      log({step: 'response-missing', requestId: reqCtx.requestId, sessionID: reqCtx.sessionID});
      return;
    }
    if (!r.ok) {
      reqCtx.cleanup('FAILED');
      log({
        step: 'response-upstream-error',
        outcome: 'UPSTREAM_TRANSPORT_ERROR',
        error_type: 'provider.transport',
        requestId: reqCtx.requestId,
        sessionID: reqCtx.sessionID,
        status: r.status,
        correlation: reqCtx.correlation,
        active_requests: activeContexts.size,
      });
      return;
    }

    const ct = (r.headers.get('content-type') ?? '').toLowerCase();
    if (r.body && ct.includes('text/event-stream')) {
      const transform = createResponseTransform(reqCtx, {
        emitChunkSize: cfg.emitChunkSize,
        maxBufferBytes: cfg.maxBufferBytes,
        now,
        getActiveCount: () => activeContexts.size,
        onLifecycleEnd: terminalState => reqCtx.cleanup(terminalState),
        onProtocolFailure: info => {
          if (info?.sessionID) {
            pendingFailureBySession.set(info.sessionID, {...info, recordedAtMs: now()});
          }
        },
        onProtocolSuccess: info => {
          if (info?.sessionID) {
            pendingFailureBySession.delete(info.sessionID);
            activeCorrectionTicketBySession.delete(info.sessionID);
            protocolAttemptsBySession.set(info.sessionID, 0);
          }
        },
        onSummary: summary => log({step: 'response-stream-summary', ...summary}),
      });
      const transformedBody = r.body.pipeThrough(transform);
      const headers = new Headers(r.headers);
      headers.delete('content-length');
      headers.delete('content-encoding');
      headers.set('content-type', 'text/event-stream; charset=utf-8');
      headers.set('cache-control', 'no-cache');
      const nextResp = new Response(transformedBody, {
        status: r.status,
        statusText: r.statusText,
        headers,
      });
      consumedResponses.add(nextResp);
      e.response = nextResp;
      log({
        step: 'response-stream-attached',
        requestId: reqCtx.requestId,
        sessionID: reqCtx.sessionID,
        codec: reqCtx.codecName,
        correlation: reqCtx.correlation,
        status: r.status,
        active_requests: activeContexts.size,
      });
      return;
    }

    if (ct.includes('application/json')) {
      let data;
      try {
        data = await r.json();
      } catch {
        reqCtx.cleanup('FAILED');
        return;
      }
      const res = transformNonStreamingJson(data, reqCtx, {
        onLifecycleEnd: terminalState => reqCtx.cleanup(terminalState),
        onSummary: summary => log({step: 'response-json-summary', ...summary}),
      });
      const headers = new Headers(r.headers);
      headers.delete('content-length');
      headers.delete('content-encoding');
      headers.set('content-type', 'application/json');
      const nextResp = !res.ok
        ? new Response(JSON.stringify(res.error), {status: res.status ?? 422, headers})
        : new Response(JSON.stringify(res.data), {status: r.status, statusText: r.statusText, headers});
      consumedResponses.add(nextResp);
      e.response = nextResp;
      return;
    }

    reqCtx.cleanup('COMPLETED');
  });

  // Single authority for protocol error retry / semantic correction on session.retry:
  // - Strictly separates PROTOCOL_CORRECTION from network retries (never falls through to network backoff).
  // - Verifies zeroExecutionConfirmed (deferredClosesEmitted === 0 && toolsExecuted === 0) before
  //   authorizing a bounded corrective generation (<= protocolRecovery.maxAttempts).
  // - Non-recoverable adapter errors (CORRELATION_*, BUFFER_LIMIT_EXCEEDED, upstream_content_filter,
  //   upstream_truncated_length) and exhausted/disabled/unknown-execution cases force retry: false.
  await hook(ctx.session, 'retry', e => {
    const err = e?.error;
    const text = `${err?.code ?? ''} ${err?.type ?? ''} ${err?.message ?? ''} ${err?.data?.code ?? ''} ${err?.data?.message ?? ''}`;
    const sid = typeof e?.sessionID === 'string' && e.sessionID ? e.sessionID : null;
    const pending = sid ? pendingFailureBySession.get(sid) : null;
    const isAdapterCode = NON_RETRYABLE_ADAPTER_CODE_RE.test(text);
    const matchesPendingIncomplete = Boolean(
      pending && isRecoverableProtocolFailure(pending.outcome, pending.reason) && text.includes(pending.outcome),
    );

    if (pending && (isAdapterCode || matchesPendingIncomplete)) {
      pendingFailureBySession.delete(sid);
      if (isRecoverableProtocolFailure(pending.outcome, pending.reason)) {
        if (!cfg.protocolRecovery.enabled || cfg.protocolRecovery.maxAttempts <= 0) {
          e.decision = {retry: false};
          emitAudit({
            kind: 'protocol_recovery',
            action: 'DISABLED',
            session: sid,
            outcome: pending.outcome,
            reason: pending.reason,
          });
          return;
        }
        if (!pending.zeroExecutionConfirmed) {
          totalProtocolBlockedUnknown++;
          e.decision = {retry: false};
          emitAudit({
            kind: 'protocol_recovery',
            action: 'BLOCKED_EXECUTION_UNKNOWN',
            session: sid,
            outcome: pending.outcome,
            reason: pending.reason,
            deferredClosesEmitted: pending.deferredClosesEmitted,
            toolsExecuted: pending.toolsExecuted,
          });
          return;
        }
        const used = protocolAttemptsBySession.get(sid) ?? 0;
        if (used >= cfg.protocolRecovery.maxAttempts) {
          totalProtocolExhausted++;
          e.decision = {retry: false};
          emitAudit({
            kind: 'protocol_recovery',
            action: 'EXHAUSTED',
            session: sid,
            attempts: used,
            maxAttempts: cfg.protocolRecovery.maxAttempts,
            outcome: pending.outcome,
            reason: pending.reason,
          });
          return;
        }
        const nextAttempt = used + 1;
        protocolAttemptsBySession.set(sid, nextAttempt);
        totalProtocolCorrections++;
        const feedbackText = buildProtocolCorrectionFeedback({
          outcome: pending.outcome,
          reason: pending.reason,
          toolNames: pending.toolNames,
          attempt: nextAttempt,
          maxAttempts: cfg.protocolRecovery.maxAttempts,
          dialect: pending.dialect,
        });
        activeCorrectionTicketBySession.set(sid, {
          attempt: nextAttempt,
          maxAttempts: cfg.protocolRecovery.maxAttempts,
          outcome: pending.outcome,
          reason: pending.reason,
          feedbackText,
        });
        e.decision = {retry: true, delay: cfg.protocolRecovery.delayMs};
        emitAudit({
          kind: 'protocol_recovery',
          action: 'CORRECT',
          session: sid,
          attempt: nextAttempt,
          maxAttempts: cfg.protocolRecovery.maxAttempts,
          delayMs: cfg.protocolRecovery.delayMs,
          outcome: pending.outcome,
          reason: pending.reason,
          zeroExecutionConfirmed: true,
        });
        return;
      }
    }

    if (isAdapterCode && e?.decision?.retry === true) {
      e.decision = {retry: false};
      log({
        step: 'retry-blocked-non-network',
        sessionID: sid,
        attempt: e.attempt ?? null,
        error_snippet: text.trim().slice(0, 140),
      });
    }
  });

  if (ctx.tool && typeof ctx.tool.hook === 'function') {
    await hook(ctx.tool, 'execute.before', e => {
      const key = e.callID ?? e.callId ?? e.toolCallID ?? `${e.sessionID ?? ''}:${e.tool ?? ''}`;
      toolStartTimes.set(key, now());
      if (e.sessionID) {
        for (const reqCtx of activeContexts) {
          if (reqCtx.sessionID === e.sessionID) {
            reqCtx.toolsExecuted = (reqCtx.toolsExecuted ?? 0) + 1;
          }
        }
      }
    });
    await hook(ctx.tool, 'execute.after', e => {
      const key = e.callID ?? e.callId ?? e.toolCallID ?? `${e.sessionID ?? ''}:${e.tool ?? ''}`;
      const started = toolStartTimes.get(key);
      if (started !== undefined) toolStartTimes.delete(key);
      log({
        step: 'tool-executed',
        sessionID: e.sessionID ?? null,
        tool: e.tool ?? null,
        status: e.status ?? null,
        tool_exec_ms: started !== undefined ? Math.max(0, now() - started) : null,
      });
    });
  }

  log({
    step: 'registered',
    enabled: true,
    default_mode: cfg.defaultMode,
    engine: cfg.engine,
    streaming_mode: cfg.streamingMode,
    sse_end_contract: cfg.sseEndContract,
    allow_bare_invoke: cfg.allowBareInvoke,
    protocol_recovery: cfg.protocolRecovery,
    wasm_loaded: isWasmLoaded(),
    proxy_active: cfg.proxyActive,
    profiles: cfg.profiles.map(p => ({
      provider: p.provider,
      model: p.model,
      mode: p.mode,
      codec: p.codec,
      dialect: p.dsmlDialect,
      streamingMode: p.streamingMode,
      engine: p.engine,
      allowBareInvoke: p.allowBareInvoke,
    })),
    maxBufferBytes: cfg.maxBufferBytes,
    staleRequestTimeoutMs: cfg.staleRequestTimeoutMs,
    telemetry: telemetry.stats(),
  });

  const getRuntimeDiagnostics = () => ({
    enabled: true,
    protocolRecoveryEnabled: cfg.protocolRecovery.enabled,
    protocolRecoveryMaxAttempts: cfg.protocolRecovery.maxAttempts,
    protocolCorrections: totalProtocolCorrections,
    protocolExhausted: totalProtocolExhausted,
    protocolBlockedUnknown: totalProtocolBlockedUnknown,
    activeCount: activeContexts.size,
    registeredSlots: registeredBySessionKind.size,
    hostReqIds: byHostReqId.size,
    wasmHandles: getActiveWasmHandles(),
    wasmLoaded: isWasmLoaded(),
    telemetry: telemetry.stats(),
  });

  const onSessionReset = sessionID => {
    if (!sessionID) return;
    pendingFailureBySession.delete(sessionID);
    activeCorrectionTicketBySession.delete(sessionID);
    protocolAttemptsBySession.set(sessionID, 0);
  };

  const onSessionDeleted = sessionID => {
    if (!sessionID) return;
    pendingFailureBySession.delete(sessionID);
    activeCorrectionTicketBySession.delete(sessionID);
    protocolAttemptsBySession.delete(sessionID);
  };

  const cleanup = async () => {
    for (const reg of registrations.reverse()) {
      await reg.dispose();
    }
    for (const reqCtx of [...activeContexts]) {
      reqCtx.cleanup('CANCELLED');
    }
    byHostReqId.clear();
    registeredBySessionKind.clear();
    toolStartTimes.clear();
    pendingFailureBySession.clear();
    activeCorrectionTicketBySession.clear();
    protocolAttemptsBySession.clear();
    await telemetry.flush();
  };
  cleanup.diagnostics = getRuntimeDiagnostics;
  cleanup.onSessionReset = onSessionReset;
  cleanup.onSessionDeleted = onSessionDeleted;
  return cleanup;
}
