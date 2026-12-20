// In-process OpenCode V2 HTTP Transport Adapter (P2.1 codec-decoupled isolated build).
//
// Reliability guarantees:
// - Explicit per-request codec selection (`dsml` | `sentinel` | `fixed-sentinel`), never arbitrary XML.
// - Strict per-request correlation via WeakMap<Request> and WeakMap<AbortSignal> ONLY;
//   unreliable session FIFO guessing is REMOVED (fail-closed CORRELATION_UNAVAILABLE on mismatch).
// - Never executes tools, never writes workspace files, never logs API keys or business content.
import {appendFileSync, mkdirSync} from 'node:fs';
import {dirname} from 'node:path';
import {randomUUID} from 'node:crypto';
import {rewriteChatRequestBody} from './request.mjs';
import {createResponseTransform, transformNonStreamingJson, DEFAULT_MAX_BUFFER_BYTES} from './response.mjs';
import {SUPPORTED_CODECS} from './codecs/index.mjs';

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
  return {
    enabled,
    models,
    providers,
    requestKinds,
    codecName,
    dsmlBar,
    dsmlEnvelope,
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
        // Telemetry write failure must never break model traffic.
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

  // Strict per-request correlation ONLY (NO session FIFO guessing):
  // 1) WeakMap<Request, reqCtx>
  // 2) WeakMap<AbortSignal, reqCtx>
  const byRequest = new WeakMap();
  const bySignal = new WeakMap();
  // Active rewritten request count per (sessionID:kind) purely to detect fail-closed correlation misses.
  const activeCountBySessionKind = new Map();
  const toolStartTimes = new Map();
  const registrations = [];

  const incActive = key => activeCountBySessionKind.set(key, (activeCountBySessionKind.get(key) ?? 0) + 1);
  const decActive = key => {
    const cur = activeCountBySessionKind.get(key) ?? 0;
    if (cur <= 1) activeCountBySessionKind.delete(key);
    else activeCountBySessionKind.set(key, cur - 1);
  };

  const registerPending = (reqObj, signals, reqCtx) => {
    byRequest.set(reqObj, reqCtx);
    incActive(reqCtx.sessionKindKey);
    const sigList = (Array.isArray(signals) ? signals : [signals]).filter(s => s && typeof s === 'object');
    let released = false;
    const detachFns = [];
    reqCtx._release = () => {
      if (released) return;
      released = true;
      decActive(reqCtx.sessionKindKey);
      for (const s of sigList) bySignal.delete(s);
      for (const fn of detachFns) fn();
    };
    for (const signal of sigList) {
      bySignal.set(signal, reqCtx);
      if (typeof signal.addEventListener === 'function') {
        const onAbort = () => {
          byRequest.delete(reqObj);
          reqCtx._release();
          log({step: 'request-aborted', requestId: reqCtx.requestId, sessionID: reqCtx.sessionID, kind: reqCtx.kind});
        };
        signal.addEventListener('abort', onAbort, {once: true});
        detachFns.push(() => signal.removeEventListener('abort', onAbort));
      }
    }
  };

  const consumePendingStrict = e => {
    if (e.request && byRequest.has(e.request)) {
      const reqCtx = byRequest.get(e.request);
      byRequest.delete(e.request);
      if (e.request.signal) bySignal.delete(e.request.signal);
      reqCtx._release();
      reqCtx.correlation = 'request_ref';
      return reqCtx;
    }
    if (e.request?.signal && bySignal.has(e.request.signal)) {
      const reqCtx = bySignal.get(e.request.signal);
      bySignal.delete(e.request.signal);
      reqCtx._release();
      reqCtx.correlation = 'signal_ref';
      return reqCtx;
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

    const evModel = extractEventModel(e);
    if (cfg.providers.size > 0 && evModel.providerID && !cfg.providers.has(evModel.providerID)) {
      return;
    }
    if (evModel.modelID && !matchesTarget(evModel, cfg)) {
      return;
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
    if (!matchesTarget(effectiveModel, cfg)) {
      return;
    }

    const rw = rewriteChatRequestBody(body, {
      codecName: cfg.codecName,
      dsmlBar: cfg.dsmlBar,
      dsmlEnvelope: cfg.dsmlEnvelope,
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
    const reqCtx = {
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
      startedAtMs: now(),
      sessionKindKey: `${e.sessionID ?? ''}:${e.kind ?? ''}`,
    };
    registerPending(rewrittenReq, [r.signal, rewrittenReq.signal], reqCtx);
    log({
      step: 'request-rewritten',
      requestId,
      sessionID: reqCtx.sessionID,
      agent: reqCtx.agent,
      kind: reqCtx.kind,
      providerID: reqCtx.providerID,
      model: reqCtx.model,
      codec: reqCtx.codecName,
      beforeTools: rw.beforeToolsCount,
      afterTools: 0,
      stream: rw.rewrittenBody.stream !== false,
    });
  });

  await hook(ctx.session, 'http.response', async e => {
    if (!e || !cfg.requestKinds.has(e.kind)) return;
    const reqCtx = consumePendingStrict(e);
    if (!reqCtx) {
      const skKey = `${e.sessionID ?? ''}:${e.kind ?? ''}`;
      const evModel = extractEventModel(e);
      if ((activeCountBySessionKind.get(skKey) ?? 0) > 0 && (!evModel.modelID || matchesTarget(evModel, cfg))) {
        // Fail closed: NEVER guess via FIFO across concurrent requests!
        decActive(skKey);
        log({
          step: 'correlation-miss',
          outcome: 'UPSTREAM_TRANSPORT_ERROR',
          code: 'CORRELATION_UNAVAILABLE',
          sessionID: e.sessionID ?? null,
          kind: e.kind,
          hasRequest: Boolean(e.request),
          hasSignal: Boolean(e.request?.signal),
        });
        e.response = new Response(
          JSON.stringify({
            error: {
              message: 'CORRELATION_UNAVAILABLE: host http.response did not preserve Request or AbortSignal reference; refusing unsafe FIFO guess',
              type: 'provider.transport',
              code: 'CORRELATION_UNAVAILABLE',
            },
          }),
          {status: 502, headers: {'content-type': 'application/json'}},
        );
      }
      return;
    }

    const r = e.response;
    if (!r) {
      log({step: 'response-missing', requestId: reqCtx.requestId, sessionID: reqCtx.sessionID});
      return;
    }
    if (!r.ok) {
      log({
        step: 'response-upstream-error',
        outcome: 'UPSTREAM_TRANSPORT_ERROR',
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
        maxBufferBytes: cfg.maxBufferBytes,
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
        codec: reqCtx.codecName,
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
    codec: cfg.codecName,
    dsmlBar: cfg.dsmlBar,
    maxBufferBytes: cfg.maxBufferBytes,
    models: [...cfg.models],
    providers: [...cfg.providers],
    requestKinds: [...cfg.requestKinds],
    isolatedBuild: true,
  });

  return async () => {
    for (const reg of registrations.reverse()) {
      await reg.dispose();
    }
    activeCountBySessionKind.clear();
    toolStartTimes.clear();
  };
}
