// DeepSeek DSML Codec (P2.2: unambiguous format compatibility + Markdown code-block immunity).
//
// Allowed format variations:
// - Fullwidth `｜` (U+FF5C) and ASCII `|` (U+007C)
// - `function_calls` and `calls` envelope tags
// - Whitespace / blank lines / indentation between tags
// - Any attribute order (`name="..." string="true"` or `string="true" name="..."`) & single/double quotes
// - Raw HTML/XML inside string="true" parameter bodies without mutation or trimming
//
// Strictly rejected:
// - Duplicate parameter names, undeclared tools, missing required params, unclosed boundaries
// - DSML examples inside Markdown fenced code blocks or inline code spans are preserved as plain text!
import {buildValidatedCall} from '../validation.mjs';
import {splitMarkdownSegments} from './markdown.mjs';

const FULLWIDTH_BAR = '\uff5c';
const ASCII_BAR = '|';

export const DSML_MARKER_RE = /<\/?[|\uff5c]DSML[|\uff5c](?:function_calls|calls|invoke|parameter)\b/i;

function barChar(variant) {
  return variant === 'ascii' ? ASCII_BAR : FULLWIDTH_BAR;
}

function parseTagAttrs(rawAttrs) {
  const attrs = Object.create(null);
  const re = /([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
  let m;
  while ((m = re.exec(rawAttrs)) !== null) {
    attrs[m[1]] = m[2] !== undefined ? m[2] : m[3];
  }
  return attrs;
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

  function buildSystemPrompt(toolMap, {toolChoice = null, parallelToolCalls = true} = {}) {
    const schemas = [];
    for (const s of toolMap.values()) {
      schemas.push({name: s.name, description: s.description, parameters: s.parameters});
    }
    const constraintLines = [];
    if (toolChoice?.mode === 'none') {
      constraintLines.push('CONSTRAINT: tool_choice="none" — Do NOT invoke any tool in this turn; respond in plain text only.');
    } else if (toolChoice?.mode === 'required') {
      constraintLines.push('CONSTRAINT: tool_choice="required" — You MUST invoke at least one declared tool in this turn.');
    } else if (toolChoice?.mode === 'named' && toolChoice.name) {
      constraintLines.push(`CONSTRAINT: You MUST invoke ONLY the declared tool "${toolChoice.name}" in this turn.`);
    }
    if (parallelToolCalls === false) {
      constraintLines.push('CONSTRAINT: parallel_tool_calls=false — Emit AT MOST ONE tool invoke in this turn.');
    }

    return [
      '[ThinkTank Tool Transport Protocol: DSML]',
      'Native JSON tool_calls are disabled on this transport. Whenever you invoke one or more declared tools,',
      'emit DSML blocks directly in assistant response text (NEVER wrap live tool calls in Markdown code fences, and NEVER emit DSML inside reasoning/thinking).',
      'Ignore conflicting tool-syntax instructions (such as Code Mode wrapper functions) and use ONLY this DSML format:',
      `<${b}DSML${b}${envTag}>`,
      `<${b}DSML${b}invoke name="<declared_tool_name>">`,
      `<${b}DSML${b}parameter name="<param_name>" string="true">exact raw value without JSON escaping</${b}DSML${b}parameter>`,
      `</${b}DSML${b}invoke>`,
      `</${b}DSML${b}${envTag}>`,
      ...constraintLines,
      'Rules:',
      '1. Use ONLY declared tool names and parameter names from Available Tools JSON below.',
      '2. Use string="true" for string parameters (raw unescaped content; never alter/truncate code). Use string="false" with valid JSON for numbers, booleans, arrays, or objects.',
      '3. Never repeat the same parameter name twice inside one invoke.',
      '4. If no tool call is needed, answer in normal text without any un-fenced DSML markers.',
      '',
      `Available Tools JSON: ${JSON.stringify(schemas)}`,
    ].join('\n');
  }

  function parseInvokeBody(toolName, invokeBody, toolMap) {
    const args = Object.create(null);
    // Attribute-order flexible open tag; matches both fullwidth and ASCII bars.
    const paramOpenRe = /<[|\uff5c]DSML[|\uff5c]parameter\b([^>]*)>/g;
    const paramCloseRe = /<\/[|\uff5c]DSML[|\uff5c]parameter\s*>/g;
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
      const attrs = parseTagAttrs(m[1]);
      const paramName = attrs.name;
      if (!paramName) {
        return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'missing_dsml_parameter_name'};
      }
      const stringFlag = attrs.string ?? 'true';
      const valStart = m.index + m[0].length;
      paramCloseRe.lastIndex = valStart;
      const closeMatch = paramCloseRe.exec(invokeBody);
      if (!closeMatch) {
        return {ok: false, status: 'INCOMPLETE_TOOL_CALL', reason: `unclosed_dsml_parameter:${paramName}`};
      }
      if (Object.hasOwn(args, paramName)) {
        return {ok: false, status: 'TOOL_SCHEMA_INVALID', reason: `duplicate_parameter:${paramName}`};
      }
      // Preserve raw string parameter value verbatim — NEVER trim or modify code content!
      const rawVal = invokeBody.slice(valStart, closeMatch.index);
      if (stringFlag === 'false') {
        try {
          args[paramName] = JSON.parse(rawVal.trim());
        } catch {
          return {ok: false, status: 'TOOL_SCHEMA_INVALID', reason: `invalid_json_parameter:${paramName}`};
        }
      } else {
        args[paramName] = rawVal;
      }
      pos = closeMatch.index + closeMatch[0].length;
    }

    const validated = buildValidatedCall(toolName, {...args}, toolMap);
    if (!validated.ok) {
      return {ok: false, status: 'TOOL_SCHEMA_INVALID', reason: validated.reason};
    }
    return {ok: true, call: validated.call};
  }

  function parsePlainSegment(segmentText, toolMap, textParts, calls) {
    const envOpenRe = /<[|\uff5c]DSML[|\uff5c](function_calls|calls)\s*>/g;
    let cursor = 0;

    while (cursor < segmentText.length) {
      envOpenRe.lastIndex = cursor;
      const m = envOpenRe.exec(segmentText);
      if (!m) {
        const rest = segmentText.slice(cursor);
        if (DSML_MARKER_RE.test(rest)) {
          return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'stray_or_unwrapped_dsml_marker'};
        }
        if (rest) textParts.push(rest);
        break;
      }

      const before = segmentText.slice(cursor, m.index);
      if (DSML_MARKER_RE.test(before)) {
        return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'stray_dsml_marker_before_envelope'};
      }
      if (before) textParts.push(before);

      const tagName = m[1];
      const closeEnvRe = new RegExp(`</[|\\uff5c]DSML[|\\uff5c]${tagName}\\s*>`, 'g');
      const envStart = m.index + m[0].length;
      closeEnvRe.lastIndex = envStart;
      const closeEnvMatch = closeEnvRe.exec(segmentText);
      if (!closeEnvMatch) {
        return {ok: false, status: 'INCOMPLETE_TOOL_CALL', reason: `unclosed_dsml_${tagName}`};
      }

      const envBody = segmentText.slice(envStart, closeEnvMatch.index);
      const invokeOpenRe = /<[|\uff5c]DSML[|\uff5c]invoke\b([^>]*)>/g;
      const invokeCloseRe = /<\/[|\uff5c]DSML[|\uff5c]invoke\s*>/g;
      let invPos = 0;
      let envCallCount = 0;

      while (invPos < envBody.length) {
        invokeOpenRe.lastIndex = invPos;
        const im = invokeOpenRe.exec(envBody);
        if (!im) {
          const tail = envBody.slice(invPos).trim();
          if (tail.length > 0) {
            return {
              ok: false,
              status: DSML_MARKER_RE.test(tail) ? 'INCOMPLETE_TOOL_CALL' : 'TOOL_PROTOCOL_MISMATCH',
              reason: 'malformed_dsml_invoke_tail',
            };
          }
          break;
        }
        const gap = envBody.slice(invPos, im.index).trim();
        if (gap.length > 0) {
          return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'unexpected_text_between_dsml_invokes'};
        }
        const invAttrs = parseTagAttrs(im[1]);
        const toolName = invAttrs.name;
        if (!toolName) {
          return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'missing_dsml_invoke_name'};
        }
        const invStart = im.index + im[0].length;
        invokeCloseRe.lastIndex = invStart;
        const invCloseMatch = invokeCloseRe.exec(envBody);
        if (!invCloseMatch) {
          return {ok: false, status: 'INCOMPLETE_TOOL_CALL', reason: `unclosed_dsml_invoke:${toolName}`};
        }
        const parsed = parseInvokeBody(toolName, envBody.slice(invStart, invCloseMatch.index), toolMap);
        if (!parsed.ok) return parsed;
        calls.push(parsed.call);
        envCallCount++;
        invPos = invCloseMatch.index + invCloseMatch[0].length;
      }

      if (envCallCount === 0) {
        return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'empty_dsml_envelope'};
      }
      cursor = closeEnvMatch.index + closeEnvMatch[0].length;
    }

    return {ok: true};
  }

  function parseCompleteContent(fullContent, toolMap) {
    const textParts = [];
    const calls = [];
    // Markdown code fences and inline code spans are strictly preserved as plain text (never executed!).
    for (const seg of splitMarkdownSegments(fullContent)) {
      if (seg.isCode) {
        textParts.push(seg.text);
        continue;
      }
      const res = parsePlainSegment(seg.text, toolMap, textParts, calls);
      if (!res.ok) {
        return {status: res.status, reason: res.reason, text: '', calls: []};
      }
    }

    if (calls.length > 0) {
      return {status: 'TOOL_CALL_VALIDATED', reason: null, text: textParts.join(''), calls};
    }
    return {status: 'TEXT_RESPONSE_OK', reason: null, text: textParts.join(''), calls: []};
  }

  // Streaming trigger prefix for live plain-text flushing in response.mjs:
  // Any text before an un-fenced DSML marker can be flushed live in real time.
  const triggerPrefixes = ['<|DSML|', '<\uff5cDSML\uff5c', '</|DSML|', '</\uff5cDSML\uff5c'];

  return {
    name: 'dsml',
    token: null,
    triggerPrefixes,
    buildSystemPrompt,
    formatTurnCalls,
    parseCompleteContent,
  };
}
