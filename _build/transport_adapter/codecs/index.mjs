// Explicit per-request Model Protocol Codec registry.
// Each request selects ONE explicit codec (`dsml` | `sentinel` | `fixed-sentinel`); never parses arbitrary XML.
import {createDsmlCodec} from './dsml.mjs';
import {createSentinelCodec} from './sentinel.mjs';

export const SUPPORTED_CODECS = Object.freeze(['dsml', 'sentinel', 'fixed-sentinel']);

export function createProtocolCodec(codecName = 'dsml', opts = {}) {
  const name = String(codecName || 'dsml').trim().toLowerCase();
  if (name === 'dsml') {
    return createDsmlCodec({
      bar: opts.dsmlBar ?? 'fullwidth',
      envelope: opts.dsmlEnvelope ?? 'function_calls',
    });
  }
  if (name === 'fixed-sentinel') {
    return createSentinelCodec({fixed: true, token: opts.token ?? null});
  }
  if (name === 'sentinel') {
    return createSentinelCodec({fixed: false, token: opts.token ?? null});
  }
  throw new Error(`Unsupported transport codec: ${codecName} (supported: ${SUPPORTED_CODECS.join(', ')})`);
}
