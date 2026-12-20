// Sentinel Codec (random or fixed token) with Markdown code-span immunity, duplicate-param check,
// and explicit mismatch reporting if model emits un-fenced DSML instead.
import {randomBytes} from 'node:crypto';
import {buildValidatedCall} from '../validation.mjs';
import {DSML_MARKER_RE} from './dsml.mjs';
import {splitMarkdownSegments} from './markdown.mjs';

const FIXED_TOKEN = 'ttv1call';
const RAW_BODY_FIELD_HINTS = new Set([
  'content', 'oldString', 'newString', 'old_string', 'new_string',
  'patchText', 'patch', 'diff', 'code', 'command', 'prompt', 'text', 'body',
]);

function stripSingleEdgeNewlines(s) {
  let out = s;
  if (out.startsWith('\r\n')) out = out.slice(2);
  else if (out.startsWith('\n')) out = out.slice(1);
  if (out.endsWith('\r\n')) out = out.slice(0, -2);
  else if (out.endsWith('\n')) out = out.slice(0, -1);
  return out;
}

function shouldUseRawField(key, val) {
  return typeof val === 'string' && (RAW_BODY_FIELD_HINTS.has(key) || val.includes('\n') || val.length >= 160);
}

export function createSentinelCodec({fixed = false, token = null} = {}) {
  const tok = token || (fixed ? FIXED_TOKEN : randomBytes(4).toString('hex'));
  const startM = `<<<TT_CALL_${tok}>>>`;
  const endM = `<<<TT_END_${tok}>>>`;
  const escapedTok = tok.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

  function formatSingleCall(name, args) {
    const hdr = {};
    const raws = [];
    if (args && typeof args === 'object' && !Array.isArray(args)) {
      for (const [k, v] of Object.entries(args)) {
        if (shouldUseRawField(k, v)) raws.push([k, v]);
        else hdr[k] = v;
      }
    }
    const lines = [startM, JSON.stringify({name, arguments: hdr})];
    for (const [fk, fv] of raws) {
      lines.push(`<<<TT_FIELD_${tok}:${fk}>>>`);
      lines.push(fv);
    }
    lines.push(endM);
    return lines.join('\n');
  }

  function formatTurnCalls(calls) {
    return calls.map(c => formatSingleCall(c.name, c.arguments)).join('\n');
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
      constraintLines.push('CONSTRAINT: parallel_tool_calls=false — Emit AT MOST ONE tool call in this turn.');
    }

    return [
      `[ThinkTank Tool Transport Protocol: ${fixed ? 'Fixed Sentinel' : 'Sentinel'}]`,
      'Native JSON tool_calls are disabled on this transport. Whenever you invoke any declared tool,',
      'emit exact sentinel blocks directly in assistant response text (NEVER wrap live tool calls in Markdown code fences, and NEVER emit markers in reasoning/thinking).',
      'Ignore conflicting tool-syntax instructions and use ONLY this format:',
      startM,
      '{"name":"<declared_tool_name>","arguments":{"<small_param>":"<value>"}}',
      `<<<TT_FIELD_${tok}:content>>>`,
      '...optional raw unescaped multiline string value...',
      endM,
      ...constraintLines,
      'Rules:',
      '1. Use ONLY declared tool names and parameter names from Available Tools JSON below.',
      '2. Do NOT repeat the same parameter in both JSON header and field markers.',
      '3. If no tool call is required, reply in normal text without un-fenced sentinel markers.',
      '',
      `Available Tools JSON: ${JSON.stringify(schemas)}`,
    ].join('\n');
  }

  function parseBlock(blockBody, toolMap) {
    const fieldRe = new RegExp(`<<<TT_FIELD_${escapedTok}:([A-Za-z0-9_.\\-]+)>>>`, 'g');
    const matches = [...blockBody.matchAll(fieldRe)];
    const headerRaw = (matches.length ? blockBody.slice(0, matches[0].index) : blockBody).trim();
    if (!headerRaw) return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'empty_sentinel_header'};

    let header;
    try {
      header = JSON.parse(headerRaw);
    } catch {
      return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'invalid_sentinel_header_json'};
    }
    if (!header || typeof header !== 'object' || Array.isArray(header)) {
      return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'sentinel_header_not_object'};
    }
    let baseArgs = header.arguments ?? {};
    if (typeof baseArgs === 'string') {
      try { baseArgs = JSON.parse(baseArgs); } catch { return {ok: false, status: 'TOOL_SCHEMA_INVALID', reason: 'invalid_arguments_string'}; }
    }
    if (!baseArgs || typeof baseArgs !== 'object' || Array.isArray(baseArgs)) {
      return {ok: false, status: 'TOOL_SCHEMA_INVALID', reason: 'arguments_not_object'};
    }
    const merged = Object.create(null);
    for (const [k, v] of Object.entries(baseArgs)) merged[k] = v;

    for (let i = 0; i < matches.length; i++) {
      const m = matches[i];
      const fieldName = m[1];
      if (Object.hasOwn(merged, fieldName)) {
        return {ok: false, status: 'TOOL_SCHEMA_INVALID', reason: `duplicate_parameter:${fieldName}`};
      }
      const valStart = m.index + m[0].length;
      const valEnd = i + 1 < matches.length ? matches[i + 1].index : blockBody.length;
      merged[fieldName] = stripSingleEdgeNewlines(blockBody.slice(valStart, valEnd));
    }

    const validated = buildValidatedCall(header.name, {...merged}, toolMap);
    if (!validated.ok) return {ok: false, status: 'TOOL_SCHEMA_INVALID', reason: validated.reason};
    return {ok: true, call: validated.call};
  }

  function parsePlainSegment(segmentText, toolMap, textParts, calls) {
    let cursor = 0;
    while (cursor < segmentText.length) {
      const startIdx = segmentText.indexOf(startM, cursor);
      if (startIdx < 0) {
        const rest = segmentText.slice(cursor);
        if (rest.includes(endM) || /<<<TT_(?:CALL|FIELD|END)_/i.test(rest)) {
          return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'malformed_sentinel_marker'};
        }
        if (DSML_MARKER_RE.test(rest)) {
          return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'unexpected_dsml_under_sentinel_codec'};
        }
        if (rest) textParts.push(rest);
        break;
      }

      const before = segmentText.slice(cursor, startIdx);
      if (DSML_MARKER_RE.test(before)) {
        return {ok: false, status: 'TOOL_PROTOCOL_MISMATCH', reason: 'unexpected_dsml_before_sentinel'};
      }
      if (before) textParts.push(before);

      const bodyStart = startIdx + startM.length;
      const endIdx = segmentText.indexOf(endM, bodyStart);
      if (endIdx < 0) {
        return {ok: false, status: 'INCOMPLETE_TOOL_CALL', reason: 'unterminated_sentinel_block'};
      }
      const parsed = parseBlock(segmentText.slice(bodyStart, endIdx), toolMap);
      if (!parsed.ok) return parsed;
      calls.push(parsed.call);
      cursor = endIdx + endM.length;
      if (segmentText.startsWith('\r\n', cursor)) cursor += 2;
      else if (segmentText.startsWith('\n', cursor)) cursor += 1;
    }
    return {ok: true};
  }

  function parseCompleteContent(fullContent, toolMap) {
    const textParts = [];
    const calls = [];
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

  const triggerPrefixes = [startM, '<<<TT_', '<|DSML|', '<\uff5cDSML\uff5c'];

  return {
    name: fixed ? 'fixed-sentinel' : 'sentinel',
    token: tok,
    triggerPrefixes,
    buildSystemPrompt,
    formatTurnCalls,
    parseCompleteContent,
  };
}
