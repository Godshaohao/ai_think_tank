// Request-side rewrite (P2.3): strict tool schema extraction (Boolean schemas, duplicate/unsupported
// tool rejection), strict tool_choice validation, codec-consistent history, and rewrite timing.
import {extractToolSchemasStrict} from './validation.mjs';
import {createProtocolCodec} from './codecs/index.mjs';
import {convertMessagesForCodec} from './history.mjs';

export function parseToolChoiceStrict(raw, toolMap) {
  if (raw === undefined || raw === null || raw === 'auto') {
    return {ok: true, value: {mode: 'auto', name: null}, reason: null};
  }
  if (raw === 'none') {
    return {ok: true, value: {mode: 'none', name: null}, reason: null};
  }
  if (raw === 'required') {
    return {ok: true, value: {mode: 'required', name: null}, reason: null};
  }
  if (typeof raw === 'object' && !Array.isArray(raw)) {
    if (raw.type !== undefined && raw.type !== 'function') {
      return {ok: false, value: null, reason: `unsupported_tool_choice_type:${String(raw.type)}`};
    }
    const name = raw.function?.name ?? raw.name ?? null;
    if (typeof name !== 'string' || !name.trim()) {
      return {ok: false, value: null, reason: 'missing_tool_choice_function_name'};
    }
    const trimmed = name.trim();
    if (!toolMap.has(trimmed)) {
      return {ok: false, value: null, reason: `undeclared_tool_choice:${trimmed}`};
    }
    return {ok: true, value: {mode: 'named', name: trimmed}, reason: null};
  }
  return {ok: false, value: null, reason: `invalid_tool_choice:${String(raw)}`};
}

export function rewriteChatRequestBody(
  body,
  {
    codecName = 'dsml',
    dsmlBar = 'fullwidth',
    dsmlEnvelope = 'function_calls',
    preserveReasoningContent = true,
    now = Date.now,
  } = {},
) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return null;
  if (!Array.isArray(body.tools) || body.tools.length === 0) return null;

  const t0 = now();
  const extracted = extractToolSchemasStrict(body.tools);
  if (!extracted.ok) {
    return {
      ok: false,
      errorCode: 'UNSUPPORTED_TOOL_SCHEMA',
      errorReason: extracted.reason,
    };
  }
  const toolMap = extracted.map;
  if (toolMap.size === 0) return null;

  const tcRes = parseToolChoiceStrict(body.tool_choice, toolMap);
  if (!tcRes.ok) {
    return {
      ok: false,
      errorCode: 'INVALID_TOOL_CHOICE',
      errorReason: tcRes.reason,
    };
  }
  const toolChoice = tcRes.value;
  const parallelToolCalls = body.parallel_tool_calls !== false;

  const codec = createProtocolCodec(codecName, {dsmlBar, dsmlEnvelope});
  const protocolPrompt = codec.buildSystemPrompt(toolMap, {toolChoice, parallelToolCalls});
  const rewritten = {...body};
  delete rewritten.tools;
  delete rewritten.tool_choice;
  delete rewritten.parallel_tool_calls;
  delete rewritten.functions;
  delete rewritten.function_call;

  rewritten.messages = convertMessagesForCodec(
    body.messages,
    protocolPrompt,
    codec,
    {preserveReasoningContent},
  );

  return {
    ok: true,
    codec,
    codecName: codec.name,
    token: codec.token,
    toolMap,
    toolChoice,
    parallelToolCalls,
    beforeToolsCount: body.tools.length,
    rewriteMs: Math.max(0, now() - t0),
    rewrittenBody: rewritten,
  };
}
