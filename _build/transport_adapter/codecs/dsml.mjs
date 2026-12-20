// DeepSeek DSML Codec (supports both fullwidth `｜` U+FF5C and ASCII `|` U+007C DSML tags).
// Never parses arbitrary XML/HTML as executable tool calls; rejects duplicate params & malformed DSML explicitly.
import {buildValidatedCall} from '../validation.mjs';

const FULLWIDTH_BAR = '\uff5c';
const ASCII_BAR = '|';

// Strict DSML marker pattern (NEVER matches generic XML like <div>, <xml>, <tool_call>).
export const DSML_MARKER_RE = /<\/?[|\uff5c]DSML[|\uff5c](?:function_calls|calls|invoke|parameter)\b/i;

function barChar(variant) {
  return variant === 'ascii' ? ASCII_BAR : FULLWIDTH_BAR;
}

export function createDsmlCodec({bar = 'fullwidth', envelope = 'function_calls'} = {}) {
  const b = barChar(bar);
  const envTag = envelope === 'calls' ? 'calls' : 'function_calls';

  function formatToolCall(name, args) {
    const lines = [`<${b}DSML${b}invoke name="${name}">`];
    if (args && typeof args === 'object' && !Array.isArray(args)) {
      for (const [k, v] of Object.entries(args)) {
        if (typeof v === 'string') {
          lines.push(`<${b}DSML${b}parameter name="${k}" string="true">${v}</${b}DSML${b}parameter>`);
        } else {
          lines.push(`<${b}DSML${b}parameter name="${k}" string="false">${JSON.stringify(v)}</${b}DSML${b}parameter>`);
        }
      }
    }
    lines.push(`</${b}DSML${b}invoke>`);
    return lines.join('\n');
  }

  function formatTurnCalls(calls) {
    const body = calls.map(c => formatToolCall(c.name, c.arguments)).join('\n');
    return `<${b}DSML${b}${envTag}>\n${body}\n</${b}DSML${b}${envTag}>`;
  }

  function buildSystemPrompt(toolMap) {
    const schemas = [];
    for (const s of toolMap.values()) {
      schemas.push({name: s.name, description: s.description, parameters: s.parameters});
    }
    return [
      '[ThinkTank Tool Transport Protocol: DSML]',
      'Native JSON tool_calls are disabled on this transport. Whenever you invoke one or more declared tools,',
      'emit DSML blocks directly in assistant response text (do NOT wrap DSML tags in markdown fences, and do NOT emit DSML inside reasoning/thinking).',
      'Ignore any conflicting tool-syntax instructions (such as Code Mode wrapper functions) and use ONLY this DSML format:',
      `<${b}DSML${b}${envTag}>`,
      `<${b}DSML${b}invoke name="<declared_tool_name>">`,
      `<${b}DSML${b}parameter name="<param_name>" string="true">exact raw value without JSON escaping</${b}DSML${b}parameter>`,
      `</${b}DSML${b}invoke>`,
      `</${b}DSML${b}${envTag}>`,
      'Rules:',
      '1. Use ONLY declared tool names and parameter names from Available Tools JSON below.',
      '2. Use string="true" for string parameters (raw unescaped content, including multiline code/HTML). Use string="false" with valid JSON for numbers, booleans, arrays, or objects.',
      '3. Never repeat the same parameter name twice inside one invoke.',
      '4. If no tool call is needed, answer in normal text without any DSML markers.',
      '',
      `Available Tools JSON: ${JSON.stringify(schemas)}`,
    ].join('\n');
  }

  function parseInvokeBody(toolName, invokeBody, toolMap) {
    const args = Object.create(null);
    const paramOpenRe = /<([|\uff5c])DSML\1parameter\s+name="([^"]+)"(?:\s+string="(true|false)")?\s*>/g;
    let pos = 0;

    while (pos < invokeBody.length) {
      paramOpenRe.lastIndex = pos;
      const m = paramOpenRe.exec(invokeBody);
      if (!m) {
        const trailing = invokeBody.slice(pos).trim();
        if (trailing.length > 0) {
          if (DSML_MARKER_RE.test(trailing)) {
            return {ok: false, status: 'INCOMPLETE_TOOL_CALL', reason: 'malformed_or_unclosed_dsml_parameter'};
          }
          return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'unexpected_text_inside_dsml_invoke'};
        }
        break;
      }
      const gap = invokeBody.slice(pos, m.index).trim();
      if (gap.length > 0) {
        return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'unexpected_text_between_dsml_parameters'};
      }
      const barCh = m[1];
      const paramName = m[2];
      const stringFlag = m[3] ?? 'true';
      const closeTag = `</${barCh}DSML${barCh}parameter>`;
      const valStart = m.index + m[0].length;
      const closeIdx = invokeBody.indexOf(closeTag, valStart);
      if (closeIdx < 0) {
        return {ok: false, status: 'INCOMPLETE_TOOL_CALL', reason: `unclosed_dsml_parameter:${paramName}`};
      }
      if (Object.hasOwn(args, paramName)) {
        return {ok: false, status: 'TOOL_SCHEMA_INVALID', reason: `duplicate_parameter:${paramName}`};
      }
      const rawVal = invokeBody.slice(valStart, closeIdx);
      if (stringFlag === 'false') {
        try {
          args[paramName] = JSON.parse(rawVal.trim());
        } catch {
          return {ok: false, status: 'TOOL_SCHEMA_INVALID', reason: `invalid_json_parameter:${paramName}`};
        }
      } else {
        args[paramName] = rawVal;
      }
      pos = closeIdx + closeTag.length;
    }

    const plainArgs = {...args};
    const validated = buildValidatedCall(toolName, plainArgs, toolMap);
    if (!validated.ok) {
      return {ok: false, status: 'TOOL_SCHEMA_INVALID', reason: validated.reason};
    }
    return {ok: true, call: validated.call};
  }

  function parseCompleteContent(fullContent, toolMap) {
    const textParts = [];
    const calls = [];
    const envOpenRe = /<([|\uff5c])DSML\1(function_calls|calls)\s*>/g;
    let cursor = 0;

    while (cursor < fullContent.length) {
      envOpenRe.lastIndex = cursor;
      const m = envOpenRe.exec(fullContent);
      if (!m) {
        const rest = fullContent.slice(cursor);
        // Check if stray/unwrapped DSML tags appeared outside an envelope!
        if (DSML_MARKER_RE.test(rest)) {
          return {
            status: 'TOOL_PROTOCOL_MISMATCH',
            reason: 'stray_or_unwrapped_dsml_marker',
            text: '',
            calls: [],
          };
        }
        if (rest) textParts.push(rest);
        break;
      }

      const before = fullContent.slice(cursor, m.index);
      if (DSML_MARKER_RE.test(before)) {
        return {
          status: 'TOOL_PROTOCOL_MISMATCH',
          reason: 'stray_dsml_marker_before_envelope',
          text: '',
          calls: [],
        };
      }
      if (before) textParts.push(before);

      const barCh = m[1];
      const tagName = m[2];
      const closeEnv = `</${barCh}DSML${barCh}${tagName}>`;
      const envStart = m.index + m[0].length;
      const closeIdx = fullContent.indexOf(closeEnv, envStart);
      if (closeIdx < 0) {
        return {
          status: 'INCOMPLETE_TOOL_CALL',
          reason: `unclosed_dsml_${tagName}`,
          text: '',
          calls: [],
        };
      }

      const envBody = fullContent.slice(envStart, closeIdx);
      const invokeOpenRe = /<([|\uff5c])DSML\1invoke\s+name="([^"]+)"\s*>/g;
      let invPos = 0;
      let envCallCount = 0;

      while (invPos < envBody.length) {
        invokeOpenRe.lastIndex = invPos;
        const im = invokeOpenRe.exec(envBody);
        if (!im) {
          const tail = envBody.slice(invPos).trim();
          if (tail.length > 0) {
            return {
              status: DSML_MARKER_RE.test(tail) ? 'INCOMPLETE_TOOL_CALL' : 'TOOL_PROTOCOL_MISMATCH',
              reason: 'malformed_dsml_invoke_tail',
              text: '',
              calls: [],
            };
          }
          break;
        }
        const gap = envBody.slice(invPos, im.index).trim();
        if (gap.length > 0) {
          return {
            status: 'TOOL_PROTOCOL_MISMATCH',
            reason: 'unexpected_text_between_dsml_invokes',
            text: '',
            calls: [],
          };
        }
        const ib = im[1];
        const toolName = im[2];
        const closeInvoke = `</${ib}DSML${ib}invoke>`;
        const invStart = im.index + im[0].length;
        const invEnd = envBody.indexOf(closeInvoke, invStart);
        if (invEnd < 0) {
          return {
            status: 'INCOMPLETE_TOOL_CALL',
            reason: `unclosed_dsml_invoke:${toolName}`,
            text: '',
            calls: [],
          };
        }
        const parsed = parseInvokeBody(toolName, envBody.slice(invStart, invEnd), toolMap);
        if (!parsed.ok) {
          return {status: parsed.status, reason: parsed.reason, text: '', calls: []};
        }
        calls.push(parsed.call);
        envCallCount++;
        invPos = invEnd + closeInvoke.length;
      }

      if (envCallCount === 0) {
        return {
          status: 'TOOL_PROTOCOL_MISMATCH',
          reason: 'empty_dsml_envelope',
          text: '',
          calls: [],
        };
      }
      cursor = closeIdx + closeEnv.length;
    }

    if (calls.length > 0) {
      return {
        status: 'TOOL_CALL_VALIDATED',
        reason: null,
        text: textParts.join(''),
        calls,
      };
    }
    return {
      status: 'TEXT_RESPONSE_OK',
      reason: null,
      text: textParts.join(''),
      calls: [],
    };
  }

  return {
    name: 'dsml',
    token: null,
    buildSystemPrompt,
    formatTurnCalls,
    parseCompleteContent,
  };
}
