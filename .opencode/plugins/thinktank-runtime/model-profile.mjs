// Model capability profile resolver shared between Runtime V2 and tool_stream_proxy.
// Matches provider/model > model > bare model > default; prototype-safe via Object.hasOwn.
import {policy as generationPolicy} from './generation.mjs';

export const DEFAULT_MODEL_PROFILE = Object.freeze({
  execution_mode: 'native',
  tool_argument_streaming: 'unknown',
  observed_gateway_timeout_ms: null,
  long_content_transport: 'native_tool_call',
  dispatch_mode: 'reference',
  retry_buffered_timeout: true,
  preserve_reasoning_content: true,
  generation_override: null,
});

export function normalizeModelProfiles(raw = {}) {
  const out = Object.create(null);
  const src = raw && typeof raw === 'object' && !Array.isArray(raw) ? raw : {};
  const rawDefault = Object.hasOwn(src, 'default') && src.default && typeof src.default === 'object' ? src.default : {};
  out.default = Object.freeze({...DEFAULT_MODEL_PROFILE, ...rawDefault});
  for (const [k, v] of Object.entries(src)) {
    if (k === 'default' || !v || typeof v !== 'object' || Array.isArray(v)) continue;
    const merged = {...out.default, ...v};
    if (merged.generation_override !== null && merged.generation_override !== undefined) {
      // Validate override shape eagerly at load time (fail fast on malformed policy.json).
      generationPolicy(merged.generation_override);
    }
    out[k] = Object.freeze(merged);
  }
  return out;
}

export function extractModelIdentity(event) {
  if (!event || typeof event !== 'object') return null;
  const provider =
    event.providerID ?? event.providerId ?? event.provider
    ?? event.model?.providerID ?? event.model?.providerId ?? event.model?.provider
    ?? null;
  const rawModel =
    event.modelID ?? event.modelId
    ?? (typeof event.model === 'string' ? event.model : event.model?.id ?? event.model?.modelID ?? event.model?.name)
    ?? null;
  if (typeof rawModel !== 'string' || !rawModel.trim()) return null;
  return {
    provider: typeof provider === 'string' && provider.trim() ? provider.trim() : null,
    model: rawModel.trim(),
  };
}

export function resolveModelProfile(identity, profiles) {
  const table = profiles && Object.hasOwn(profiles, 'default') ? profiles : normalizeModelProfiles();
  if (!identity) return {key: 'default', profile: table.default};
  const model = typeof identity === 'string' ? identity.trim() : String(identity.model ?? '').trim();
  const provider = typeof identity === 'object' && typeof identity.provider === 'string' ? identity.provider.trim() : '';
  if (!model) return {key: 'default', profile: table.default};

  const candidates = [];
  if (provider) {
    const bare = model.includes('/') ? model.slice(model.indexOf('/') + 1) : model;
    candidates.push(`${provider}/${bare}`);
  }
  candidates.push(model);
  if (model.includes('/')) {
    candidates.push(model.slice(model.indexOf('/') + 1));
  }
  for (const key of candidates) {
    if (key !== 'default' && Object.hasOwn(table, key)) {
      return {key, profile: table[key]};
    }
  }
  return {key: 'default', profile: table.default};
}

export function effectiveGenerationPolicy(baseGenerationRaw, profile, {proxyActive = false} = {}) {
  const base = generationPolicy(baseGenerationRaw);
  if (!profile || !profile.generation_override) return base;
  // Apply larger byte budgets only when text-stream transport is active (proxy or explicit hybrid override).
  if (profile.long_content_transport === 'text_stream' && (proxyActive || profile.execution_mode === 'hybrid')) {
    return generationPolicy({...(baseGenerationRaw ?? {}), ...profile.generation_override});
  }
  return base;
}

export function isDeterministicBufferedTimeout(error, profile, {elapsedMs = null, proxyActive = false} = {}) {
  if (!profile || proxyActive) return false;
  if (profile.tool_argument_streaming !== 'buffered' || profile.retry_buffered_timeout !== false) {
    return false;
  }
  const rawStatus = error?.status ?? error?.statusCode ?? error?.data?.status ?? null;
  const status = rawStatus === null || rawStatus === undefined || rawStatus === '' ? null : Number(rawStatus);
  const code = String(error?.code ?? error?.data?.code ?? '');
  if (/\bBUFFERED_TOOL_TIMEOUT\b/i.test(code)) return true;
  if (status !== 504) return false;
  const expectedMs = Number(profile.observed_gateway_timeout_ms);
  if (Number.isFinite(expectedMs) && expectedMs > 0) {
    // Only classify as deterministic buffered timeout when elapsed duration matches the observed gateway cutoff (~80%+),
    // preventing fast transient 504s from being denied normal backoff retry.
    return Number.isFinite(elapsedMs) && elapsedMs >= expectedMs * 0.8;
  }
  return false;
}
