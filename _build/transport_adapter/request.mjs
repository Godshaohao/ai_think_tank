// Request-side rewrite: dynamically extracts Tool Schemas, preserves tool_choice and
// parallel_tool_calls semantics, converts history consistently, and strips native tool fields.
import {extractToolSchemas} from './validation.mjs';
import {createProtocolCodec} from './codecs/index.mjs';
import {convertMessagesForCodec} from './history.mjs';

export function parseToolChoice(raw) {
  if (raw === undefined || raw === null || raw === 'auto') return {mode: 'auto', name: null};
  if (raw === 'none') return {mode: 'none', name: null};
  if (raw === 'required') return {mode: 'required', name: null};
  if (typeof raw === 'object') {
    const name = raw.function?.name ?? raw.name ?? null;
    if (typeof name === 'string' && name.trim()) return {mode: 'named', name: name.trim()};
  }
  return {mode: 'auto', name: null};
}

export function rewriteChatRequestBody(
  body,
  {
    codecName = 'dsml',
    dsmlBar = 'fullwidth',
    dsmlEnvelope = 'function_calls',
    preserveReasoningContent = true,
  } = {},
) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return null;
  if (!Array.isArray(body.tools) || body.tools.length === 0) return null;

  const toolMap = extractToolSchemas(body.tools);
  if (toolMap.size === 0) return null;

  const toolChoice = parseToolChoice(body.tool_choice);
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
    codec,
    codecName: codec.name,
    token: codec.token,
    toolMap,
    toolChoice,
    parallelToolCalls,
    beforeToolsCount: body.tools.length,
    rewrittenBody: rewritten,
  };
}
