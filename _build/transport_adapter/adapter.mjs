// In-process OpenCode V2 HTTP Transport Adapter (isolated P2/P3 build).
// Reuses verified 2.5.0 http.request / http.response registration and Request/Response replacement.
// Never executes tools, never writes workspace files, never logs API keys or payload contents.
import {appendFileSync, mkdirSync} from 'node:fs';
import {dirname} from 'node:path';
import {randomUUID} from 'node:crypto';
import {rewriteChatRequestBody} from './request.mjs';
import {createResponseTransform, transformNonStreamingJson} from './response.mjs';

const STALE_PENDING_MS = 15 * 60 * 1000;

function parseCsvSet(raw, fallback = []) {
  if (typeof raw !== 'string' || !raw.trim()) return new Set(fallback);
  return new Set(raw.split(',').map(s => s.trim()).filter(Boolean));
}

export function loadAdapterConfig(env = process.env, overrides = {}) {
  const enabled = overrides.enabled !== undefined
    ? Boolean(overrides.enabled)
    : /^(?:1|true|yes)$/i.test(String(env.THINKTANK_TRANSPORT_ENABLED ?? ''));
  const models = overrides.models instanceof Set
    ? overrides.models
    : Array.isArray(overrides.models)
      ? new Set(overrides.models)
      : parseCsvSet(env.THINKTANK_TRANSPORT_MODEL ?? env.HOOK_PROBE_MODEL ?? '');
  const providers = overrides.providers instanceof Set
    ? overrides.providers
    : Array.isArray(overrides.providers)
      ? new Set(overrides.providers)
      : parseCsvSet(env.THINKTANK_TRANSPORT_PROVIDER ?? '');
  const requestKinds = overrides.requestKinds instanceof Set
    ? overrides.requestKinds
    : Array.isArray(overrides.requestKinds)
      ? new Set(overrides.requestKinds)
      : parseCsvSet(env.THINKTANK_TRANSPORT_KINDS ?? 'primary', ['primary']);
  const telemetryPath = overrides.telemetryPath ?? (env.THINKTANK_TRANSPORT_TELEMETRY || null);
  const preserveReasoningContent = overrides.preserveReasoningContent !== undefined
    ? Boolean(overrides.preserveReasoningContent)
    : !/^(?:0|false)$/i.test(String(env.THINKTANK_TRANSPORT_PRESERVE_REASONING ?? '1'));
  return {
    enabled,
    models,
    providers,
    requestKinds,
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

export function matchesTarget({providerID, modelID}, cfg) {
  if (!cfg.models || cfg.models.size === 0) return false;
  if (cfg.providers && cfg.providers.size > 0) {
    if (!providerID || !cfg.providers.has(providerID)) return false;
  }
  if (!modelID) return false;
  if (providerID && cfg.models.has(`${providerID}/${modelID}`)) return true;
  if (cfg.models.has(modelID)) return true;
  if (modelID.includes('/')) {
    const bare = modelID.slice(modelID.indexOf('/') + 1);
    if (cfg.models.has(bare)) return true;
  }
  return false;
}

function makeTelemetryWriter(telemetryPath, report) {
  let ensured = false;
  return entry => {
    const row = {at: new Date().toISOString(), ...entry};
    if (typeof report === 'function') report(row);
    if (telemetryPath) {
      try {
        if (!ensured) {
          mkdirSync(dirname(telemetryPath), {recursive: true, mode: 0o700});
          ensured = true;
        }
        appendFileSync(telemetryPath, JSON.stringify(row) + '\n', {mode: 0o600});
      } catch {
        // Telemetry write failure must never disrupt model traffic.
      }
    }
  };
}

export async function setupTransportAdapter(ctx, opts = {}) {
  const cfg = loadAdapterConfig(opts.env ?? process.env, opts);
  const now = opts.now ?? Date.now;
  const log = makeTelemetryWriter(
    cfg.telemetryPath,
    opts.report ?? (x => console.error('[thinktank-transport]', JSON.stringify(x))),
  );

  if (!cfg.enabled) {
    return async () => {};
  }
  if (cfg.models.size === 0) {
    throw new Error('THINKTANK_TRANSPORT_MODEL is required when THINKTANK_TRANSPORT_ENABLED=1');
  }

  // 3-tier per-request correlation:
  // 1) WeakMap<Request, reqCtx> (verified exact object match on OpenCode 2.6.4)
  // 2) WeakMap<AbortSignal, reqCtx> (survives Request clone if signal preserved)
  // 3) Per-(sessionID:kind) FIFO queue with signal abort + TTL cleanup (fallback)
  const byRequest = new WeakMap();
  const bySignal = new WeakMap();
  const bySessionKind = new Map();
  const toolStartTimes = new Map();
  const registrations = [];

  const removeFromQueue = reqCtx => {
    const q = bySessionKind.get(reqCtx.queueKey);
    if (!q) return;
    const idx = q.indexOf(reqCtx);
    if (idx >= 0) q.splice(idx, 1);
    if (q.length === 0) bySessionKind.delete(reqCtx.queueKey);
  };

  const pruneStale = currentMs => {
    for (const [k, q] of bySessionKind.entries()) {
      const kept = q.filter(item => currentMs - item.startedAtMs < STALE_PENDING_MS);
      if (kept.length === 0) bySessionKind.delete(k);
      else if (kept.length !== q.length) bySessionKind.set(k, kept);
    }
  };

  const registerPending = (reqObj, signal, reqCtx) => {
    byRequest.set(reqObj, reqCtx);
    if (signal && typeof signal === 'object') {
      bySignal.set(signal, reqCtx);
      if (typeof signal.addEventListener === 'function') {
        const onAbort = () => {
          removeFromQueue(reqCtx);
          log({step: 'request-aborted', requestId: reqCtx.requestId, sessionID: reqCtx.sessionID, kind: reqCtx.kind});
        };
        signal.addEventListener('abort', onAbort, {once: true});
        reqCtx._detachAbort = () => signal.removeEventListener('abort', onAbort);
      }
    }
    const q = bySessionKind.get(reqCtx.queueKey) ?? [];
    q.push(reqCtx);
    bySessionKind.set(reqCtx.queueKey, q);
  };

  const consumePending = e => {
    if (e.request && byRequest.has(e.request)) {
      const ctxObj = byRequest.get(e.request);
      byRequest.delete(e.request);
      if (e.request.signal) bySignal.delete(e.request.signal);
      removeFromQueue(ctxObj);
      ctxObj.correlation = 'request_ref';
      ctxObj._detachAbort?.();
      return ctxObj;
    }
    if (e.request?.signal && bySignal.has(e.request.signal)) {
      const ctxObj = bySignal.get(e.request.signal);
      bySignal.delete(e.request.signal);
      removeFromQueue(ctxObj);
      ctxObj.correlation = 'signal_ref';
      ctxObj._detachAbort?.();
      return ctxObj;
    }
    const qKey = `${e.sessionID ?? ''}:${e.kind ?? ''}`;
    const q = bySessionKind.get(qKey);
    if (q && q.length > 0) {
      const ctxObj = q.shift();
      if (q.length === 0) bySessionKind.delete(qKey);
      ctxObj.correlation = 'session_kind_queue';
      ctxObj._detachAbort?.();
      return ctxObj;
    }
    return null;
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

    // Fast-path filter before tee(): non-target providers/models incur zero body cloning.
    const evModel = extractEventModel(e);
    if (cfg.providers.size > 0 && evModel.providerID && !cfg.providers.has(evModel.providerID)) {
      return;
    }
    if (evModel.modelID && !matchesTarget(evModel, cfg)) {
      return;
    }

    // Verified 2.5.0 tee() pattern: always keep branch `b` attached if request is not rewritten.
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
    if (!matchesTarget(effectiveModel, cfg)) {
      return;
    }

    const rw = rewriteChatRequestBody(body, {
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
    // Non-blocking cancel of unused tee branch (never await).
    b.cancel().catch(() => {});

    const currentMs = now();
    pruneStale(currentMs);
    const requestId = `ttreq_${randomUUID().replaceAll('-', '').slice(0, 12)}`;
    const reqCtx = {
      requestId,
      sessionID: e.sessionID ?? null,
      agent: e.agent ?? null,
      kind: e.kind,
      providerID: effectiveModel.providerID,
      model: effectiveModel.modelID,
      stream: rw.rewrittenBody.stream !== false,
      token: rw.token,
      toolMap: rw.toolMap,
      startedAtMs: currentMs,
      queueKey: `${e.sessionID ?? ''}:${e.kind ?? ''}`,
    };
    registerPending(rewrittenReq, rewrittenReq.signal ?? r.signal, reqCtx);
    log({
      step: 'request-rewritten',
      requestId,
      sessionID: reqCtx.sessionID,
      agent: reqCtx.agent,
      kind: reqCtx.kind,
      providerID: reqCtx.providerID,
      model: reqCtx.model,
      beforeTools: rw.beforeToolsCount,
      afterTools: 0,
      stream: reqCtx.stream,
    });
  });

  await hook(ctx.session, 'http.response', async e => {
    if (!e || !cfg.requestKinds.has(e.kind)) return;
    const reqCtx = consumePending(e);
    if (!reqCtx) return;

    const r = e.response;
    if (!r) {
      log({step: 'response-missing', requestId: reqCtx.requestId, sessionID: reqCtx.sessionID});
      return;
    }
    if (!r.ok) {
      // Preserve upstream HTTP error status and body untouched (never mask 4xx/5xx as 200).
      log({
        step: 'response-upstream-error',
        requestId: reqCtx.requestId,
        sessionID: reqCtx.sessionID,
        status: r.status,
        correlation: reqCtx.correlation,
      });
      return;
    }

    const ct = (r.headers.get('content-type') ?? '').toLowerCase();
    if (r.body && ct.includes('text/event-stream')) {
      const transform = createResponseTransform(reqCtx, {
        emitChunkSize: cfg.emitChunkSize,
        now,
        onSummary: summary => log({step: 'response-stream-summary', ...summary}),
      });
      const transformedBody = r.body.pipeThrough(transform);
      const headers = new Headers(r.headers);
      headers.delete('content-length');
      headers.delete('content-encoding');
      headers.set('content-type', 'text/event-stream; charset=utf-8');
      headers.set('cache-control', 'no-cache');
      e.response = new Response(transformedBody, {
        status: r.status,
        statusText: r.statusText,
        headers,
      });
      log({
        step: 'response-stream-attached',
        requestId: reqCtx.requestId,
        sessionID: reqCtx.sessionID,
        correlation: reqCtx.correlation,
        status: r.status,
      });
      return;
    }

    if (ct.includes('application/json')) {
      let data;
      try {
        data = await r.json();
      } catch {
        return;
      }
      const res = transformNonStreamingJson(data, reqCtx, {
        onSummary: summary => log({step: 'response-json-summary', ...summary}),
      });
      const headers = new Headers(r.headers);
      headers.delete('content-length');
      headers.delete('content-encoding');
      headers.set('content-type', 'application/json');
      if (!res.ok) {
        e.response = new Response(JSON.stringify(res.error), {status: 502, headers});
      } else {
        e.response = new Response(JSON.stringify(res.data), {status: r.status, statusText: r.statusText, headers});
      }
    }
  });

  // Observation-only tool execution timing hooks for P2/P3 verification telemetry (never mutates/blocks tools).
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
    models: [...cfg.models],
    providers: [...cfg.providers],
    requestKinds: [...cfg.requestKinds],
    isolatedBuild: true,
  });

  return async () => {
    for (const reg of registrations.reverse()) {
      await reg.dispose();
    }
    bySessionKind.clear();
    toolStartTimes.clear();
  };
}
