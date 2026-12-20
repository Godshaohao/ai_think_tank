// Unified Runtime V2 Provider Retry controller (single retry authority; never replays streams).
// Default candidate: up to 2 extra retries (3 total attempts), initial 5s exponential backoff + jitter, honors 429 Retry-After.
// Auth, policy rejections, protocol errors, and context-limit errors are strictly non-retryable.
import {isDeterministicBufferedTimeout} from './model-profile.mjs';

export const DEFAULT_RETRY_POLICY = Object.freeze({
  max_retries: 2,
  initial_delay_ms: 5000,
  backoff_multiplier: 2,
  max_delay_ms: 60000,
  jitter_ratio: 0.2,
  respect_retry_after: true,
  attempt_base: 2,
});

const MAX_RETRY_AFTER_MS = 300000;

export function normalizeRetryPolicy(raw = {}) {
  const p = {...DEFAULT_RETRY_POLICY, ...(raw ?? {})};
  if (!Number.isSafeInteger(p.max_retries) || p.max_retries < 0 || p.max_retries > 20) {
    throw new Error(`invalid retry.max_retries: ${p.max_retries}`);
  }
  if (!Number.isFinite(p.initial_delay_ms) || p.initial_delay_ms < 0) {
    throw new Error('invalid retry.initial_delay_ms');
  }
  if (!Number.isFinite(p.backoff_multiplier) || p.backoff_multiplier < 1) {
    throw new Error('invalid retry.backoff_multiplier');
  }
  if (!Number.isFinite(p.max_delay_ms) || p.max_delay_ms < p.initial_delay_ms) {
    throw new Error('invalid retry.max_delay_ms');
  }
  if (!Number.isFinite(p.jitter_ratio) || p.jitter_ratio < 0 || p.jitter_ratio > 0.5) {
    throw new Error('invalid retry.jitter_ratio');
  }
  p.respect_retry_after = p.respect_retry_after !== false;
  if (!Number.isSafeInteger(p.attempt_base) || (p.attempt_base !== 1 && p.attempt_base !== 2)) {
    throw new Error(`invalid retry.attempt_base: ${p.attempt_base}`);
  }
  return p;
}

export function parseRetryAfterMs(error, nowMs = Date.now()) {
  if (!error || typeof error !== 'object') return null;
  if (Number.isFinite(error.retryAfterMs) && error.retryAfterMs >= 0) {
    return Math.min(Math.round(error.retryAfterMs), MAX_RETRY_AFTER_MS);
  }
  const sources = [
    error.headers,
    error.responseHeaders,
    error.data?.headers,
    error.response?.headers,
  ];
  let raw = error.retryAfter ?? error.data?.retryAfter ?? null;
  for (const h of sources) {
    if (raw !== null && raw !== undefined) break;
    if (!h) continue;
    if (typeof h.get === 'function') {
      raw = h.get('retry-after') ?? h.get('Retry-After');
    } else if (typeof h === 'object') {
      for (const [k, v] of Object.entries(h)) {
        if (k.toLowerCase() === 'retry-after') {
          raw = v;
          break;
        }
      }
    }
  }
  if (raw === null || raw === undefined || raw === '') return null;
  const text = String(raw).trim();
  if (/^\d+(?:\.\d+)?$/.test(text)) {
    return Math.min(Math.round(Number(text) * 1000), MAX_RETRY_AFTER_MS);
  }
  const parsedDate = Date.parse(text);
  if (Number.isFinite(parsedDate)) {
    return Math.min(Math.max(0, parsedDate - nowMs), MAX_RETRY_AFTER_MS);
  }
  return null;
}

const TRANSIENT_HTTP_STATUSES = new Set([408, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529]);

function parseStatus(error) {
  const raw = error?.status ?? error?.statusCode ?? error?.data?.status ?? null;
  if (raw === null || raw === undefined || raw === '') return null;
  const n = Number(raw);
  return Number.isInteger(n) && n >= 100 && n <= 599 ? n : null;
}

export function classifyError(error) {
  const status = parseStatus(error);
  const type = String(error?.type ?? error?.name ?? '');
  const code = String(error?.code ?? error?.data?.code ?? '');
  const msg = String(error?.message ?? error?.data?.message ?? '');
  const combined = `${type} ${code} ${msg}`;

  // 1. Policy rejections NEVER enter network retry (strict word boundaries prevent "unbounded" false matches)
  if (/\b(?:POLICY_REJECTION|UNBOUND|SPLIT_REQUIRED|REVIEW_REQUIRED|REPLAN_REQUIRED|PROTECTED_STATE_WRITE|STATE_UNAVAILABLE|TASK_OWNER_[A-Z_]+|DISPATCH_(?:IDENTITY|OWNERSHIP)_[A-Z_]+|DUPLICATE_DISPATCH_BLOCKED)\b/i.test(combined)) {
    return {retryable: false, category: 'NON_RETRYABLE_POLICY', status};
  }
  // 1b. Transport / DSML protocol errors NEVER enter network retry (routed exclusively to Transport protocol recovery)
  if (/\b(?:TOOL_PROTOCOL_MISMATCH|TOOL_SCHEMA_INVALID|BUFFER_LIMIT_EXCEEDED|CORRELATION_UNAVAILABLE|CORRELATION_AMBIGUOUS|CORRELATION_CONFLICT|INVALID_TOOL_CHOICE|UNSUPPORTED_TOOL_SCHEMA)\b|INCOMPLETE_TOOL_ARGUMENT:(?:unclosed_dsml_|truncated_dsml_tag)/i.test(combined)) {
    return {retryable: false, category: 'PROTOCOL_ERROR', status};
  }
  // 2. Auth / permission errors NEVER enter network retry (explicit 401/403 or non-transient auth error text)
  const isTransientHttp = status !== null && (status === 429 || TRANSIENT_HTTP_STATUSES.has(status));
  if (
    status === 401 || status === 403
    || (!isTransientHttp && /\b(?:unauthorized|forbidden|invalid[_ ]api[_ ]key|authentication[_ ]failed|auth[_ ]failed|permission denied)\b/i.test(combined))
  ) {
    return {retryable: false, category: 'NON_RETRYABLE_AUTH', status};
  }
  // 3. Rate limit (429) -> transient, honors Retry-After (MUST precede context-length regex so TPM "token limit" 429s are never misclassified)
  if (status === 429) {
    return {retryable: true, category: 'TRANSIENT_RATE_LIMIT', status};
  }
  // 4. Context / token length overflow NEVER enters network retry
  if (
    status === 413
    || /\b(?:context[_ ]length|maximum context|context window|prompt is too long|input_too_long)\b|(?:exceeds?|exceeded|over|reached)\s+(?:the\s+)?(?:maximum\s+)?(?:context|token)\s+limit|\btoken limit\b|\btoo many tokens\b/i.test(combined)
  ) {
    return {retryable: false, category: 'NON_RETRYABLE_CONTEXT', status};
  }
  // 5. Transient HTTP gateway/server/overload errors (including Anthropic 529 & Cloudflare 520-524)
  if (status !== null && TRANSIENT_HTTP_STATUSES.has(status)) {
    return {retryable: true, category: 'TRANSIENT_HTTP', status};
  }
  // 6. Client 4xx (other than 408/429) are non-retryable
  if (status !== null && status >= 400 && status < 500) {
    return {retryable: false, category: 'NON_RETRYABLE_CLIENT', status};
  }
  // 7. Transport/socket/overload transient failures
  if (
    /^(?:provider\.transport|overloaded_error)$/i.test(type)
    || /\b(?:ECONNRESET|ETIMEDOUT|ECONNREFUSED|EPIPE|EAI_AGAIN|ENOTFOUND|overloaded_error)\b|socket connection was closed|connection lost|premature close|fetch failed|gateway timeout|\btimeout\b/i.test(combined)
  ) {
    return {retryable: true, category: 'TRANSIENT_NETWORK', status};
  }
  return {retryable: false, category: 'NON_RETRYABLE_UNKNOWN', status};
}

export function computeBackoffMs(retryIndex, policy, {random = Math.random} = {}) {
  const exp = policy.initial_delay_ms * (policy.backoff_multiplier ** Math.max(0, retryIndex - 1));
  const capped = Math.min(policy.max_delay_ms, exp);
  const spread = capped * policy.jitter_ratio;
  const r = Math.min(1, Math.max(0, Number(random())));
  return Math.min(policy.max_delay_ms, Math.max(0, Math.round(capped - spread + 2 * spread * r)));
}

export function decide(
  event,
  rawPolicy = DEFAULT_RETRY_POLICY,
  {random = Math.random, now = Date.now, actualAttempts = null, modelProfile = null, elapsedMs = null, proxyActive = false} = {},
) {
  const policy = normalizeRetryPolicy(rawPolicy);
  const {attempt, error, decision} = event ?? {};
  const base = policy.attempt_base;
  if (!Number.isInteger(attempt) || attempt < base || !decision || typeof decision.retry !== 'boolean') {
    return {action: 'UNSUPPORTED', reason: 'invalid_retry_event', retryExhausted: false};
  }
  const cls = classifyError(error);
  // Clamp hostDelay to MAX_RETRY_AFTER_MS so total backoff always has a finite mathematical upper bound.
  const hostDelay = Number.isFinite(decision.delay) && decision.delay >= 0
    ? Math.min(Math.round(decision.delay), MAX_RETRY_AFTER_MS)
    : 0;
  // With attempt_base=2: attempt=2 is retry #1 (initial request was attempt=1).
  // With attempt_base=1: attempt=1 is retry #1 (0-indexed retry host convention).
  const retryIndex = attempt - base + 1;
  const maxTotalAttempts = policy.max_retries + 1;
  const impliedPriorAttempts = retryIndex;
  const observedAttempts = Number.isInteger(actualAttempts) && actualAttempts > 0
    ? Math.max(actualAttempts, impliedPriorAttempts)
    : impliedPriorAttempts;

  if (!decision.retry) {
    return {
      action: 'KEEP',
      reason: 'host_terminal_decision',
      category: cls.category,
      retryIndex,
      maxRetries: policy.max_retries,
      actualAttempts: observedAttempts,
      retryExhausted: cls.retryable,
      nextLayer: cls.retryable ? 'SESSION_RECOVERY' : null,
      decision,
    };
  }

  if (isDeterministicBufferedTimeout(error, modelProfile, {elapsedMs, proxyActive})) {
    return {
      action: 'STOP',
      reason: 'buffered_tool_timeout_non_retryable',
      category: 'DETERMINISTIC_BUFFERED_TIMEOUT',
      retryIndex,
      maxRetries: policy.max_retries,
      actualAttempts: observedAttempts,
      retryExhausted: false,
      nextLayer: 'TEXT_STREAM_PROXY',
      decision: {retry: false},
    };
  }

  if (!cls.retryable) {
    const isProto = cls.category === 'PROTOCOL_ERROR';
    return {
      action: isProto ? 'PROTOCOL_ERROR' : 'STOP',
      reason: isProto ? 'protocol_error_not_network_retry' : 'non_retryable_error',
      category: cls.category,
      retryIndex,
      maxRetries: policy.max_retries,
      actualAttempts: observedAttempts,
      retryExhausted: false,
      nextLayer: isProto ? 'PROTOCOL_RECOVERY' : null,
      decision: {retry: false},
    };
  }

  // Enforce single retry ceiling across both hook retryIndex and actual observed attempts (prevents SDK/host multiplication).
  if (retryIndex > policy.max_retries || observedAttempts >= maxTotalAttempts) {
    return {
      action: 'STOP',
      reason: 'retry_exhausted',
      category: cls.category,
      retryIndex,
      maxRetries: policy.max_retries,
      actualAttempts: observedAttempts,
      retryExhausted: true,
      nextLayer: 'SESSION_RECOVERY',
      decision: {retry: false},
    };
  }

  let delay = computeBackoffMs(retryIndex, policy, {random});
  let retryAfterMs = null;
  if ((cls.category === 'TRANSIENT_RATE_LIMIT' || cls.status === 503) && policy.respect_retry_after) {
    retryAfterMs = parseRetryAfterMs(error, now());
    if (retryAfterMs !== null && retryAfterMs > 0) {
      delay = Math.max(hostDelay, retryAfterMs);
    } else {
      // Retry-After: 0 (or clock skew) falls back to exponential backoff floor to prevent tight-loop hammering.
      delay = Math.max(delay, hostDelay);
    }
  } else {
    delay = Math.max(delay, hostDelay);
  }

  return {
    action: 'BACKOFF',
    reason: retryAfterMs !== null && retryAfterMs > 0 ? 'retry_after_honored' : 'exponential_backoff_jitter',
    category: cls.category,
    retryIndex,
    maxRetries: policy.max_retries,
    actualAttempts: observedAttempts,
    retryAfterMs,
    retryExhausted: false,
    nextLayer: null,
    decision: {retry: true, delay},
  };
}
