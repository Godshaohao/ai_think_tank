// Explicit per-request protocol codec factory (P2.4).
import {createDsmlCodec} from './dsml.mjs';
import {createSentinelCodec} from './sentinel.mjs';

export const SUPPORTED_CODECS = Object.freeze(['dsml', 'sentinel', 'fixed-sentinel']);

export function createProtocolCodec(
  codecName,
  {
    dsmlBar = 'fullwidth',
    dsmlEnvelope = '',
    dsmlDialect = 'auto',
    model = '',
    engine = 'rust',
    allowOmittedOuterClose = true,
    allowBareInvoke = true,
  } = {},
) {
  const mode = String(codecName || 'dsml').trim().toLowerCase();
  if (mode === 'dsml') {
    return createDsmlCodec({
      bar: dsmlBar,
      envelope: dsmlEnvelope,
      dialect: dsmlDialect,
      model,
      engine,
      allowOmittedOuterClose,
      allowBareInvoke,
    });
  }
  if (mode === 'sentinel') {
    return createSentinelCodec({fixed: false});
  }
  if (mode === 'fixed-sentinel') {
    return createSentinelCodec({fixed: true});
  }
  throw new Error(`Unsupported transport codec: ${codecName}`);
}
