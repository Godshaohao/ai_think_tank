// Request-side body rewrite: extracts dynamic tool schemas, converts tool history,
// injects text-tool protocol, and strips native tools/tool_choice fields.
import {buildProtocolPrompt, extractToolSchemas, generateSentinelToken} from './protocol.mjs';
import {convertMessagesForTextProtocol} from './history.mjs';

export function rewriteChatRequestBody(body, {preserveReasoningContent = true} = {}) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) return null;
  if (!Array.isArray(body.tools) || body.tools.length === 0) return null;

  const toolMap = extractToolSchemas(body.tools);
  if (toolMap.size === 0) return null;

  const token = generateSentinelToken();
  const protocolPrompt = buildProtocolPrompt(toolMap, token);
  const rewritten = {...body};
  delete rewritten.tools;
  delete rewritten.tool_choice;
  delete rewritten.parallel_tool_calls;
  delete rewritten.functions;
  delete rewritten.function_call;

  rewritten.messages = convertMessagesForTextProtocol(
    body.messages,
    protocolPrompt,
    token,
    {preserveReasoningContent},
  );

  return {
    token,
    toolMap,
    beforeToolsCount: body.tools.length,
    rewrittenBody: rewritten,
  };
}
