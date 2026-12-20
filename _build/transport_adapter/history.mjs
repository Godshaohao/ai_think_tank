// Codec-consistent bidirectional history conversion for assistant.tool_calls and role:tool.
// Preserves host system prompts, Agent knowledge, Compaction summaries, and reasoning_content.

function contentToText(content) {
  if (content === null || content === undefined) return '';
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) {
    return content
      .map(item => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object' && item.type === 'text' && typeof item.text === 'string') {
          return item.text;
        }
        return JSON.stringify(item);
      })
      .join('\n');
  }
  return JSON.stringify(content);
}

export function convertMessagesForCodec(
  rawMessages,
  protocolPrompt,
  codec,
  {preserveReasoningContent = true} = {},
) {
  const out = [];
  const toolIdToName = new Map();

  for (const msg of Array.isArray(rawMessages) ? rawMessages : []) {
    if (!msg || typeof msg !== 'object') continue;
    if (msg.role === 'assistant' && Array.isArray(msg.tool_calls) && msg.tool_calls.length > 0) {
      const parts = [];
      const existing = contentToText(msg.content);
      if (existing) parts.push(existing);
      const normalizedCalls = [];
      for (const tc of msg.tool_calls) {
        if (!tc || typeof tc !== 'object') continue;
        const fn = tc.function && typeof tc.function === 'object' ? tc.function : {};
        const name = typeof fn.name === 'string' ? fn.name : '';
        const id = typeof tc.id === 'string' ? tc.id : '';
        if (id && name) toolIdToName.set(id, name);
        let parsedArgs = {};
        if (typeof fn.arguments === 'string') {
          try {
            parsedArgs = fn.arguments.trim() ? JSON.parse(fn.arguments) : {};
          } catch {
            parsedArgs = {_raw_arguments: fn.arguments};
          }
        } else if (fn.arguments && typeof fn.arguments === 'object') {
          parsedArgs = fn.arguments;
        }
        if (name) normalizedCalls.push({name, arguments: parsedArgs});
      }
      if (normalizedCalls.length > 0) {
        parts.push(codec.formatTurnCalls(normalizedCalls));
      }
      const nextMsg = {role: 'assistant', content: parts.join('\n')};
      if (preserveReasoningContent) {
        if (msg.reasoning_content !== undefined && msg.reasoning_content !== null) {
          nextMsg.reasoning_content = msg.reasoning_content;
        }
        if (msg.reasoning !== undefined && msg.reasoning !== null) {
          nextMsg.reasoning = msg.reasoning;
        }
      }
      out.push(nextMsg);
      continue;
    }

    if (msg.role === 'tool') {
      const id = typeof msg.tool_call_id === 'string' ? msg.tool_call_id : '';
      const name = typeof msg.name === 'string' && msg.name ? msg.name : (toolIdToName.get(id) ?? 'unknown');
      const resultText = contentToText(msg.content);
      const wrapped = `[Tool Result id=${id} name=${name}]\n${resultText}\n[/Tool Result]`;
      const prev = out[out.length - 1];
      if (prev && prev.role === 'user' && typeof prev.content === 'string' && prev.content.startsWith('[Tool Result ')) {
        prev.content += `\n\n${wrapped}`;
      } else {
        out.push({role: 'user', content: wrapped});
      }
      continue;
    }

    const cloned = {...msg};
    if (!preserveReasoningContent) {
      delete cloned.reasoning_content;
      delete cloned.reasoning;
    }
    out.push(cloned);
  }

  // Append protocol specification to the first system message (preserving host/agent system context).
  if (out.length > 0 && out[0].role === 'system') {
    if (typeof out[0].content === 'string') {
      out[0] = {...out[0], content: `${out[0].content.trimEnd()}\n\n${protocolPrompt}`};
    } else if (Array.isArray(out[0].content)) {
      out[0] = {...out[0], content: [...out[0].content, {type: 'text', text: `\n\n${protocolPrompt}`}]};
    } else {
      out.unshift({role: 'system', content: protocolPrompt});
    }
  } else {
    out.unshift({role: 'system', content: protocolPrompt});
  }

  return out;
}
