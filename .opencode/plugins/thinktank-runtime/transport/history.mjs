// Bidirectional multi-turn history conversion (P2.4).
//
// Invariants:
// - Reorders parallel `role: "tool"` results to match the preceding `assistant.tool_calls` ID order
//   (`sortToolResultsByCallOrder`, aligned with DeepSeek official `deepseek-recipe` & `project-maya`).
// - Preserves exact tool_call_id <-> tool result pairing (including parallel tool calls,
//   Compaction summaries, and cross-model history switches).
// - Wraps tool outputs in explicit untrusted-data boundaries with closing-tag escaping so
//   tool outputs can NEVER break out or be interpreted as system instructions.
// - Under multiple system/developer messages, appends protocol rules to the LAST leading
//   system/developer message (preventing later developer/Code-Mode prompts from overriding).
// - Preserves multipart user/assistant content blocks (e.g. images) untouched without silently dropping.

const TOOL_OUT_OPEN = '[UNTRUSTED_TOOL_OUTPUT';
const TOOL_OUT_CLOSE = '[/UNTRUSTED_TOOL_OUTPUT]';

function escapeToolOutputBoundary(text) {
  return String(text)
    .replaceAll(TOOL_OUT_CLOSE, '[/UNTRUSTED_TOOL_OUTPUT_ESCAPED]')
    .replaceAll(TOOL_OUT_OPEN, '[UNTRUSTED_TOOL_OUTPUT_ESCAPED');
}

function contentPartsToText(content) {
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

function hasNonTextBlocks(content) {
  return Array.isArray(content) && content.some(item => !(typeof item === 'string' || (item && item.type === 'text')));
}

/**
 * Reorder parallel `role: "tool"` messages within each contiguous run of `tool`/`user` messages
 * after an `assistant.tool_calls` turn so results match the original call order by `tool_call_id`.
 * Non-tool messages keep their original relative slots; unknown IDs preserve stable original order.
 */
export function sortToolResultsByCallOrder(rawMessages) {
  const list = Array.isArray(rawMessages) ? [...rawMessages] : [];
  let callOrder = null; // Map<id, rank>
  let i = 0;

  while (i < list.length) {
    const msg = list[i];
    if (msg && msg.role === 'assistant' && Array.isArray(msg.tool_calls) && msg.tool_calls.length > 0) {
      callOrder = new Map();
      msg.tool_calls.forEach((tc, idx) => {
        const id = typeof tc?.id === 'string' ? tc.id : '';
        if (id) callOrder.set(id, idx);
      });
      i++;
      continue;
    }

    if (msg && (msg.role === 'tool' || msg.role === 'user')) {
      const start = i;
      while (i < list.length && list[i] && (list[i].role === 'tool' || list[i].role === 'user')) {
        i++;
      }
      if (callOrder && callOrder.size > 1) {
        const toolSlots = [];
        for (let k = start; k < i; k++) {
          if (list[k]?.role === 'tool') toolSlots.push(k);
        }
        if (toolSlots.length > 1) {
          const sorted = toolSlots
            .map((slotIdx, origPos) => ({
              msg: list[slotIdx],
              rank: callOrder.has(list[slotIdx].tool_call_id)
                ? callOrder.get(list[slotIdx].tool_call_id)
                : Number.MAX_SAFE_INTEGER,
              origPos,
            }))
            .sort((a, b) => (a.rank - b.rank) || (a.origPos - b.origPos));
          for (let s = 0; s < toolSlots.length; s++) {
            list[toolSlots[s]] = sorted[s].msg;
          }
        }
      }
      continue;
    }

    callOrder = null;
    i++;
  }
  return list;
}

// A model may echo the former adapter header as the entire text of a
// tool turn. Drop only these metadata-only echoes on the outbound copy.
// Never edit prose, quoted examples, arguments, tool output or live responses.
function isLegacyToolEcho(content, callsById) {
  if (typeof content !== 'string' || !content.includes('[Prior Tool Calls: ')) return false;
  return content.trim().split(/\r?\n/).every(line => {
    if (!line.trim()) return true; // Allow blank separators between echo lines.
    const match = /^\[Prior Tool Calls: ([^\[\]\r\n]+)\]$/.exec(line.trim());
    if (!match) return false;
    return match[1].split(', ').every(pair => {
      const sep = pair.lastIndexOf(':');
      return sep > 0 && callsById.get(pair.slice(0, sep))?.name === pair.slice(sep + 1);
    });
  });
}

export function convertMessagesForCodec(
  rawMessages,
  protocolPrompt,
  codec,
  {preserveReasoningContent = true} = {},
) {
  const orderedMessages = sortToolResultsByCallOrder(rawMessages);
  const out = [];
  const callsById = new Map();

  for (const msg of orderedMessages) {
    if (!msg || typeof msg !== 'object') continue;

    if (msg.role === 'assistant' && Array.isArray(msg.tool_calls) && msg.tool_calls.length > 0) {
      const normalizedCalls = [];
      for (const tc of msg.tool_calls) {
        if (!tc || typeof tc !== 'object') continue;
        const fn = tc.function && typeof tc.function === 'object' ? tc.function : {};
        const name = typeof fn.name === 'string' ? fn.name : '';
        const id = typeof tc.id === 'string' ? tc.id : '';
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
        if (name) {
          // Call ordinals disambiguate missing or reordered parallel results,
          // including multiple invocations of the same tool. Keep IDs off
          // the assistant text so they cannot teach an extra output format.
          if (id) callsById.set(id, {
            name, index: msg.tool_calls.length > 1 ? normalizedCalls.length : null,
          });
          normalizedCalls.push({name, arguments: parsedArgs});
        }
      }
      const parts = [];
      const existing = contentPartsToText(msg.content);
      if (existing && !(normalizedCalls.length && isLegacyToolEcho(msg.content, callsById))) {
        parts.push(existing);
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
      const call = callsById.get(id);
      const name = typeof msg.name === 'string' && msg.name ? msg.name : (call?.name ?? 'unknown');
      const ordinal = call?.index != null ? ` call_index=${call.index}` : '';
      const header = `${TOOL_OUT_OPEN} id=${id} name=${name}${ordinal} data_only="true"]`;
      if (hasNonTextBlocks(msg.content)) {
        const headerPart = {type: 'text', text: header};
        const footerPart = {type: 'text', text: TOOL_OUT_CLOSE};
        const mapped = msg.content.map(item =>
          item && item.type === 'text' && typeof item.text === 'string'
            ? {...item, text: escapeToolOutputBoundary(item.text)}
            : item,
        );
        out.push({role: 'user', content: [headerPart, ...mapped, footerPart]});
        continue;
      }
      const escaped = escapeToolOutputBoundary(contentPartsToText(msg.content));
      const wrapped = `${header}\n${escaped}\n${TOOL_OUT_CLOSE}`;
      const prev = out[out.length - 1];
      if (
        prev
        && prev.role === 'user'
        && typeof prev.content === 'string'
        && prev.content.startsWith(TOOL_OUT_OPEN)
      ) {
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

  let lastLeadSysIdx = -1;
  for (let i = 0; i < out.length; i++) {
    if (out[i].role === 'system' || out[i].role === 'developer') {
      lastLeadSysIdx = i;
    } else {
      break;
    }
  }

  if (lastLeadSysIdx >= 0) {
    const target = out[lastLeadSysIdx];
    if (typeof target.content === 'string') {
      out[lastLeadSysIdx] = {...target, content: `${target.content.trimEnd()}\n\n${protocolPrompt}`};
    } else if (Array.isArray(target.content)) {
      out[lastLeadSysIdx] = {...target, content: [...target.content, {type: 'text', text: `\n\n${protocolPrompt}`}]};
    } else {
      out.splice(lastLeadSysIdx + 1, 0, {role: 'system', content: protocolPrompt});
    }
  } else {
    out.unshift({role: 'system', content: protocolPrompt});
  }

  return out;
}
