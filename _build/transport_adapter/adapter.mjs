// In-process OpenCode V2 HTTP Transport Adapter (P2.2: multi-Agent concurrency & compatibility).
//
// Core P0/P1 guarantees:
// - Per-(provider, model) profile configuration (supports multi-model/multi-provider workspaces).
// - Request correlation priority: stable host requestID > Request object ref > 1-to-Many AbortSignal
//   (fails closed with CORRELATION_AMBIGUOUS if multiple active requests share an AbortSignal!).
//   FIFO session guessing is strictly prohibited.
// - Explicit per-request lifecycle state machine (REGISTERED -> ATTACHED -> STREAMING -> VALIDATED
//   -> COMPLETED | FAILED | CANCELLED) with idempotent single-execution cleanup ONLY on terminal state.
// - Duplicate http.response hook calls are ignored idempotently (never double-transformed or mis-counted).
// - Non-blocking bounded async telemetry with log rotation & resource metrics (active_requests, rss_mb).
// - Zero task scheduling / ownership / Goal state inside Transport Adapter.
import {readFileSync} from 'node:fs';
import {randomUUID} from 'node:crypto';
import {rewriteChatRequestBody} from './request.mjs';
import {createResponseTransform, transformNonStreamingJson, DEFAULT_MAX_BUFFER_BYTES} from './response.mjs';
import {SUPPORTED_CODECS} from './codecs/index.mjs';
import {createAsyncTelemetry} from './telemetry.mjs';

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
  const codec = String(entry.codec ?? defaults.codecName).trim().toLowerCase();
  if (mode === 'text-tool' && !SUPPORTED_CODECS.includes(codec)) {
    throw new Error(`Invalid codec in transport profile: ${codec}`);
  }
  return {
    provider: typeof entry.provider === 'string' && entry.provider.trim() ? entry.provider.trim() : null,
    model: typeof entry.model === 'string' && entry.model.trim() ? entry.model.trim() : null,
    mode,
    codec,
    dsmlBar: String(entry.dsmlBar ?? defaults.dsmlBar).trim().toLowerCase(),
    dsmlEnvelope: String(entry.dsmlEnvelope ?? defaults.dsmlEnvelope).trim().toLowerCase(),
    requestKinds: new Set(
      Array.isArray(entry.requestKinds) && entry.requestKinds.length > 0
        ? entry.requestKinds
        : [...defaults.requestKinds],
    ),
  };
}

export function loadAdapterConfig(env = process.env, overrides = {}) {
  const enabled = overrides.enabled !== undefined
    ? Boolean(overrides.enabled)
    : /^(?:1|true|yes)$/i.test(String(env.THINKTANK_TRANSPORT_ENABLED ?? ''));
  const requestKinds = overrides.requestKinds instanceof Set
    ? overrides.requestKinds
    : new Set(Array.isArray(overrides.requestKinds) ? overrides.requestKinds : parseCsvList(env.THINKTANK_TRANSPORT_KINDS ?? 'primary', ['primary']));
  const codecName = String(overrides.codec ?? env.THINKTANK_TRANSPORT_CODEC ?? 'dsml').trim().toLowerCase();
  if (!SUPPORTED_CODECS.includes(codecName)) {
    throw new Error(`Invalid THINKTANK_TRANSPORT_CODEC: ${codecName} (expected: ${SUPPORTED_CODECS.join(', ')})`);
  }
  const dsmlBar = String(overrides.dsmlBar ?? env.THINKTANK_TRANSPORT_DSML_BAR ?? 'fullwidth').trim().toLowerCase();
  const dsmlEnvelope = String(overrides.dsmlEnvelope ?? env.THINKTANK_TRANSPORT_DSML_ENVELOPE ?? 'function_calls').trim().toLowerCase();
  const rawMaxBuf = Number(overrides.maxBufferBytes ?? env.THINKTANK_TRANSPORT_MAX_BUFFER_BYTES ?? DEFAULT_MAX_BUFFER_BYTES);
  const maxBufferBytes = Number.isSafeInteger(rawMaxBuf) && rawMaxBuf >= 4096 ? rawMaxBuf : DEFAULT_MAX_BUFFER_BYTES;
  const telemetryPath = overrides.telemetryPath ?? (env.THINKTANK_TRANSPORT_TELEMETRY || null);
  const preserveReasoningContent = overrides.preserveReasoningContent !== undefined
    ? Boolean(overrides.preserveReasoningContent)
    : !/^(?:0|false)$/i.test(String(env.THINKTANK_TRANSPORT_PRESERVE_REASONING ?? '1'));

  const defaults = {codecName, dsmlBar, dsmlEnvelope, requestKinds};
  const profiles = [];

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
  }

  return {
    enabled,
    profiles,
    requestKinds,
    maxBufferBytes,
    telemetryPath,
    preserveReasoningContent,
    emitChunkSize: overrides.emitChunkSize ?? 16384,
  };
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

  // Priority 1: exact (provider + model) match
  for (const p of cfg.profiles) {
    if (p.provider && p.model && effectiveProvider === p.provider && (p.model === modelID || p.model === bareModel)) {
      return p;
    }
  }
  // Priority 2: provider-wildcard model match
  for (const p of cfg.profiles) {
    if (!p.provider && p.model && (p.model === modelID || p.model === bareModel)) {
      return p;
    }
  }
  return null;
}

export async function setupTransportAdapter(ctx, opts = {}) {
  const cfg = loadAdapterConfig(opts.env ?? process.env, opts);
  const now = opts.now ?? Date.now;
  const telemetry = createAsyncTelemetry({
    filePath: cfg.telemetryPath,
    report: opts.report ?? (x => console.error('[thinktank-transport]', JSON.stringify(x))),
  });
  const log = telemetry.log;

  if (!cfg.enabled) {
    return async () => {};
  }
  if (cfg.profiles.length === 0) {
    throw new Error('THINKTANK_TRANSPORT_MODEL or THINKTANK_TRANSPORT_PROFILES is required when THINKTANK_TRANSPORT_ENABLED=1');
  }

  // Strictly deterministic correlation indexes (ZERO FIFO guessing):
  // 1) hostRequestId -> RequestContext
  // 2) Request object -> RequestContext
  // 3) AbortSignal -> Set<RequestContext> (1-to-Many safe for shared session AbortSignals!)
  const byHostReqId = new Map();
  const byRequest = new WeakMap();
  const bySignal = new WeakMap();
  const registeredBySessionKind = new Map(); // Only unattached REGISTERED contexts (Set-based: never double-decremented!)
  const activeContexts = new Set(); // Live contexts from REGISTERED until COMPLETED/FAILED/CANCELLED
  const consumedRequests = new WeakSet();
  const consumedResponses = new WeakSet();
  const toolStartTimes = new Map();
  const registrations = [];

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
      transition(nextState) {
        if (this.cleaned) return false;
        this.state = nextState;
        return true;
      },
      // Detach from pending correlation tables when response binds (still active until terminal state!).
      markAttached(correlation) {
        this.correlation = correlation;
        this.state = 'ATTACHED';
        if (this.hostRequestId) byHostReqId.delete(this.hostRequestId);
        if (this.requestObj) {
          byRequest.delete(this.requestObj);
          consumedRequests.add(this.requestObj);
        }
        for (const s of this.signals) removeSignalEntry(s, this);
        removeRegisteredSlot(this);
      },
      // Idempotent terminal cleanup — guaranteed to run at most once!
      cleanup(terminalState) {
        if (this.cleaned) return false;
        this.cleaned = true;
        this.state = terminalState;
        if (this.hostRequestId) byHostReqId.delete(this.hostRequestId);
        if (this.requestObj) byRequest.delete(this.requestObj);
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
            });
          }
        };
        sig.addEventListener('abort', onAbort, {once: true});
        detachFns.push(() => sig.removeEventListener('abort', onAbort));
      }
    }
    return reqCtx;
  };

  const matchPendingStrict = e => {
    const hostReqId = extractHostRequestId(e);
    if (hostReqId && byHostReqId.has(hostReqId)) {
      const ctxObj = byHostReqId.get(hostReqId);
      if (ctxObj.state === 'REGISTERED') return {status: 'MATCHED', correlation: 'request_id', reqCtx: ctxObj};
    }
    if (e.request && byRequest.has(e.request)) {
      const ctxObj = byRequest.get(e.request);
      if (ctxObj.state === 'REGISTERED') return {status: 'MATCHED', correlation: 'request_ref', reqCtx: ctxObj};
    }
    const sig = e.request?.signal;
    if (sig && bySignal.has(sig)) {
      const evModel = extractEventModel(e);
      const candidates = [...bySignal.get(sig)].filter(c => {
        if (c.state !== 'REGISTERED') return false;
        if (e.sessionID && c.sessionID && c.sessionID !== e.sessionID) return false;
        if (e.kind && c.kind && c.kind !== e.kind) return false;
        if (evModel.modelID && c.model && c.model !== evModel.modelID) return false;
        return true;
      });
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
    const r = e.request;
    if (!r || r.method !== 'POST' || !r.body) return;
    let pathname = '';
    try {
      pathname = new URL(r.url).pathname;
    } catch {
      return;
    }
    if (!pathname.endsWith('/chat/completions')) return;

    // Fast-path filter BEFORE tee(): non-target or native-mode profiles incur ZERO body cloning.
    const evModel = extractEventModel(e);
    if (evModel.modelID) {
      const fastProf = resolveTransportProfile(evModel, cfg);
      if (!fastProf || fastProf.mode !== 'text-tool' || !fastProf.requestKinds.has(e.kind)) {
        return;
      }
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
      preserveReasoningContent: cfg.preserveReasoningContent,
    });
    if (!rw) {
      return;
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
        token: rw.token,
        toolMap: rw.toolMap,
        toolChoice: rw.toolChoice,
        parallelToolCalls: rw.parallelToolCalls,
        startedAtMs: now(),
        sessionKindKey: `${e.sessionID ?? ''}:${e.kind ?? ''}`,
      },
      {
        hostRequestId: extractHostRequestId(e),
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
      stream: rw.rewrittenBody.stream !== false,
      active_requests: activeContexts.size,
    });
  });

  await hook(ctx.session, 'http.response', async e => {
    if (!e || !cfg.requestKinds.has(e.kind)) return;

    // Duplicate response hook guard (idempotent: never double-transforms or false-errors!).
    if ((e.response && consumedResponses.has(e.response)) || (e.request && consumedRequests.has(e.request))) {
      log({step: 'response-duplicate-ignored', sessionID: e.sessionID ?? null, kind: e.kind});
      return;
    }

    const match = matchPendingStrict(e);
    if (match.status === 'AMBIGUOUS') {
      log({
        step: 'correlation-ambiguous',
        outcome: 'CORRELATION_AMBIGUOUS',
        error_type: 'adapter.infrastructure',
        sessionID: e.sessionID ?? null,
        kind: e.kind,
        candidate_count: match.candidateCount,
      });
      e.response = new Response(
        JSON.stringify({
          error: {
            message: `CORRELATION_AMBIGUOUS: ${match.candidateCount} active requests share the same AbortSignal without unique Request identity; refusing unsafe correlation`,
            type: 'adapter.infrastructure',
            code: 'CORRELATION_AMBIGUOUS',
          },
        }),
        {status: 502, headers: {'content-type': 'application/json'}},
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
        // Fail closed WITHOUT mutating unrelated in-flight RequestContexts (zero double-decrement risk!).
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
        e.response = new Response(
          JSON.stringify({
            error: {
              message: 'CORRELATION_UNAVAILABLE: host http.response did not preserve Request ID, Request ref, or unique AbortSignal; refusing unsafe FIFO guess',
              type: 'adapter.infrastructure',
              code: 'CORRELATION_UNAVAILABLE',
            },
          }),
          {status: 502, headers: {'content-type': 'application/json'}},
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
        ? new Response(JSON.stringify(res.error), {status: 502, headers})
        : new Response(JSON.stringify(res.data), {status: r.status, statusText: r.statusText, headers});
      consumedResponses.add(nextResp);
      e.response = nextResp;
      return;
    }

    reqCtx.cleanup('COMPLETED');
  });

  if (ctx.tool && typeof ctx.tool.hook === 'function') {
    await hook(ctx.tool, 'execute.before', e => {
      const key = e.callID ?? e.callId ?? e.toolCallID ?? `${e.sessionID ?? ''}:${e.tool ?? ''}`;
      toolStartTimes.set(key, now());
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
    profiles: cfg.profiles.map(p => ({provider: p.provider, model: p.model, mode: p.mode, codec: p.codec})),
    maxBufferBytes: cfg.maxBufferBytes,
    isolatedBuild: true,
  });

  return async () => {
    for (const reg of registrations.reverse()) {
      await reg.dispose();
    }
    for (const reqCtx of [...activeContexts]) {
      reqCtx.cleanup('CANCELLED');
    }
    byHostReqId.clear();
    registeredBySessionKind.clear();
    toolStartTimes.clear();
    await telemetry.flush();
  };
}
