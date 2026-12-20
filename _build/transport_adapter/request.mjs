// Request-side rewrite: dynamically extracts Tool Schemas, creates explicit per-request codec,
// rewrites tool history consistently, and strips native tools/tool_choice fields.
import {extractToolSchemas} from './validation.mjs';
import {createProtocolCodec} from './codecs/index.mjs';
import {convertMessagesForCodec} from './history.mjs';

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

  const codec = createProtocolCodec(codecName, {dsmlBar, dsmlEnvelope});
  const protocolPrompt = codec.buildSystemPrompt(toolMap);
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
    beforeToolsCount: body.tools.length,
    rewrittenBody: rewritten,
  };
}
