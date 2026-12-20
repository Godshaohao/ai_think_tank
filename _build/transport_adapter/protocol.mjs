// Per-request random-sentinel text-tool wire protocol + dynamic JSON Schema validation.
// Zero external dependencies; never hardcodes tool names or parameter names.
import {randomBytes, createHash} from 'node:crypto';

const RAW_BODY_FIELD_HINTS = new Set([
  'content',
  'oldString',
  'newString',
  'old_string',
  'new_string',
  'patchText',
  'patch',
  'diff',
  'code',
  'command',
  'prompt',
  'text',
  'body',
]);

export function generateSentinelToken() {
  return randomBytes(4).toString('hex');
}

export const callStartMarker = tok => `<<<TT_CALL_${tok}>>>`;
export const callEndMarker = tok => `<<<TT_END_${tok}>>>`;
export const fieldMarker = (tok, name) => `<<<TT_FIELD_${tok}:${name}>>>`;

export function extractToolSchemas(tools) {
  const map = new Map();
  if (!Array.isArray(tools)) return map;
  for (const t of tools) {
    if (!t || typeof t !== 'object') continue;
    const fn = t.type === 'function' ? t.function : t;
    if (!fn || typeof fn !== 'object' || typeof fn.name !== 'string' || !fn.name.trim()) continue;
    const params = fn.parameters && typeof fn.parameters === 'object' ? fn.parameters : {type: 'object', properties: {}};
    map.set(fn.name, {
      name: fn.name,
      description: typeof fn.description === 'string' ? fn.description : '',
      parameters: params,
    });
  }
  return map;
}

function shouldUseRawField(key, val) {
  return typeof val === 'string' && (RAW_BODY_FIELD_HINTS.has(key) || val.includes('\n') || val.length >= 160);
}

export function formatToolCallAsText(name, args, tok) {
  const headerArgs = {};
  const rawFields = [];
  if (args && typeof args === 'object' && !Array.isArray(args)) {
    for (const [k, v] of Object.entries(args)) {
      if (shouldUseRawField(k, v)) rawFields.push([k, v]);
      else headerArgs[k] = v;
    }
  }
  const lines = [callStartMarker(tok), JSON.stringify({name, arguments: headerArgs})];
  for (const [fk, fv] of rawFields) {
    lines.push(fieldMarker(tok, fk));
    lines.push(fv);
  }
  lines.push(callEndMarker(tok));
  return lines.join('\n');
}

export function buildProtocolPrompt(toolMap, tok) {
  const schemas = [];
  for (const s of toolMap.values()) {
    schemas.push({name: s.name, description: s.description, parameters: s.parameters});
  }
  const start = callStartMarker(tok);
  const end = callEndMarker(tok);
  const fContent = fieldMarker(tok, 'content');
  const fOld = fieldMarker(tok, 'oldString');
  const fNew = fieldMarker(tok, 'newString');

  return [
    '[ThinkTank In-Process Text-Tool Transport Protocol]',
    'Native tool_calls are disabled on this transport. Whenever you need to invoke any declared tool,',
    'emit exact sentinel blocks directly in your assistant response text (NEVER wrap sentinel markers',
    'in markdown fences, and NEVER emit sentinel blocks inside reasoning/thinking).',
    '',
    'Short call (all arguments in JSON header):',
    start,
    '{"name":"<declared_tool_name>","arguments":{"<param>":"<value>"}}',
    end,
    '',
    'Call with large or multiline string arguments (put small args in JSON header, emit each large string RAW and UNESCAPED after its field marker):',
    start,
    '{"name":"<declared_write_tool>","arguments":{"<path_param>":"<file>"}}',
    fContent,
    '...raw unescaped file content...',
    end,
    '',
    `Multiple raw fields example (${fOld} / ${fNew}):`,
    start,
    '{"name":"<declared_edit_tool>","arguments":{"<path_param>":"<file>"}}',
    fOld,
    'exact old lines',
    fNew,
    'exact new lines',
    end,
    '',
    'Rules:',
    '1. Use ONLY exact tool names and parameter names from Available Tools JSON below.',
    '2. Do NOT JSON-escape text inside raw field blocks; a single newline immediately after a field marker and immediately before the next marker are framing syntax.',
    '3. Multiple tool calls may be emitted sequentially in one turn.',
    '4. If no tool is required, reply in normal text with no sentinel markers.',
    '',
    `Available Tools JSON: ${JSON.stringify(schemas)}`,
  ].join('\n');
}

function stripSingleEdgeNewlines(s) {
  let out = s;
  if (out.startsWith('\r\n')) out = out.slice(2);
  else if (out.startsWith('\n')) out = out.slice(1);
  if (out.endsWith('\r\n')) out = out.slice(0, -2);
  else if (out.endsWith('\n')) out = out.slice(0, -1);
  return out;
}

function matchesJsonType(val, expectedType) {
  if (Array.isArray(expectedType)) {
    return expectedType.some(t => matchesJsonType(val, t));
  }
  switch (expectedType) {
    case 'string': return typeof val === 'string';
    case 'number': return typeof val === 'number' && Number.isFinite(val);
    case 'integer': return typeof val === 'number' && Number.isInteger(val);
    case 'boolean': return typeof val === 'boolean';
    case 'array': return Array.isArray(val);
    case 'object': return val !== null && typeof val === 'object' && !Array.isArray(val);
    case 'null': return val === null;
    default: return true;
  }
}

export function validateToolCall(name, args, toolMap) {
  if (typeof name !== 'string' || !name) return {ok: false, reason: 'missing_tool_name'};
  const schema = toolMap.get(name);
  if (!schema) return {ok: false, reason: `undeclared_tool:${name}`};
  if (!args || typeof args !== 'object' || Array.isArray(args)) {
    return {ok: false, reason: 'arguments_not_object'};
  }
  const params = schema.parameters ?? {};
  const required = Array.isArray(params.required) ? params.required : [];
  for (const reqKey of required) {
    if (!Object.hasOwn(args, reqKey) || args[reqKey] === undefined) {
      return {ok: false, reason: `missing_required_arg:${reqKey}`};
    }
  }
  const props = params.properties && typeof params.properties === 'object' ? params.properties : {};
  for (const [k, v] of Object.entries(args)) {
    if (Object.hasOwn(props, k)) {
      const propSchema = props[k];
      if (propSchema && propSchema.type !== undefined && !matchesJsonType(v, propSchema.type)) {
        return {ok: false, reason: `invalid_arg_type:${k}:expected_${propSchema.type}`};
      }
      if (Array.isArray(propSchema?.enum) && !propSchema.enum.includes(v)) {
        return {ok: false, reason: `invalid_arg_enum:${k}`};
      }
    } else if (params.additionalProperties === false) {
      return {ok: false, reason: `unexpected_arg:${k}`};
    }
  }
  return {ok: true, reason: null};
}

export function parseCallBlock(blockBody, tok, toolMap) {
  const escapedTok = tok.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const fieldRe = new RegExp(`<<<TT_FIELD_${escapedTok}:([A-Za-z0-9_.\\-]+)>>>`, 'g');
  const matches = [...blockBody.matchAll(fieldRe)];
  const headerRaw = (matches.length ? blockBody.slice(0, matches[0].index) : blockBody).trim();
  if (!headerRaw) return {ok: false, reason: 'empty_header', call: null};

  let header;
  try {
    header = JSON.parse(headerRaw);
  } catch (err) {
    return {ok: false, reason: `invalid_header_json:${err?.message ?? 'parse_error'}`, call: null};
  }
  if (!header || typeof header !== 'object' || Array.isArray(header)) {
    return {ok: false, reason: 'header_not_object', call: null};
  }
  let baseArgs = header.arguments ?? {};
  if (typeof baseArgs === 'string') {
    try {
      baseArgs = JSON.parse(baseArgs);
    } catch {
      return {ok: false, reason: 'invalid_arguments_string', call: null};
    }
  }
  if (!baseArgs || typeof baseArgs !== 'object' || Array.isArray(baseArgs)) {
    return {ok: false, reason: 'arguments_not_object', call: null};
  }
  const merged = {...baseArgs};
  for (let i = 0; i < matches.length; i++) {
    const m = matches[i];
    const fieldName = m[1];
    const valStart = m.index + m[0].length;
    const valEnd = i + 1 < matches.length ? matches[i + 1].index : blockBody.length;
    merged[fieldName] = stripSingleEdgeNewlines(blockBody.slice(valStart, valEnd));
  }

  const check = validateToolCall(header.name, merged, toolMap);
  if (!check.ok) return {ok: false, reason: check.reason, call: null};

  const serializedArgs = JSON.stringify(merged);
  return {
    ok: true,
    reason: null,
    call: {
      id: `call_tt_${randomBytes(6).toString('hex')}`,
      name: header.name,
      arguments: merged,
      serializedArgs,
      argBytes: Buffer.byteLength(serializedArgs, 'utf8'),
      argSha256: createHash('sha256').update(serializedArgs, 'utf8').digest('hex').slice(0, 16),
    },
  };
}

function partialPrefixLen(text, marker) {
  const maxK = Math.min(text.length, marker.length - 1);
  for (let k = maxK; k > 0; k--) {
    if (text.endsWith(marker.slice(0, k))) return k;
  }
  return 0;
}

export class ProtocolStreamParser {
  constructor(tok, toolMap, {emitChunkSize = 16384} = {}) {
    this.tok = tok;
    this.toolMap = toolMap;
    this.emitChunkSize = Math.max(256, emitChunkSize);
    this.state = 'OUTSIDE';
    this._buf = '';
    this.toolIndex = 0;
    this.emittedCalls = [];
    this.validationErrors = [];
  }

  get inToolCall() {
    return this.state === 'IN_CALL';
  }

  _encodeCallDeltas(call) {
    const index = this.toolIndex++;
    this.emittedCalls.push({index, ...call});
    const args = call.serializedArgs;
    const step = this.emitChunkSize;
    const deltas = [
      {
        tool_calls: [
          {
            index,
            id: call.id,
            type: 'function',
            function: {name: call.name, arguments: args.slice(0, step)},
          },
        ],
      },
    ];
    for (let pos = step; pos < args.length; pos += step) {
      deltas.push({
        tool_calls: [
          {
            index,
            function: {arguments: args.slice(pos, pos + step)},
          },
        ],
      });
    }
    return deltas;
  }

  feed(text) {
    if (!text) return [];
    this._buf += text;
    const startM = callStartMarker(this.tok);
    const endM = callEndMarker(this.tok);
    const out = [];

    while (this._buf.length > 0) {
      if (this.state === 'OUTSIDE') {
        const idx = this._buf.indexOf(startM);
        if (idx >= 0) {
          if (idx > 0) out.push({content: this._buf.slice(0, idx)});
          this._buf = this._buf.slice(idx + startM.length);
          this.state = 'IN_CALL';
          continue;
        }
        const hold = partialPrefixLen(this._buf, startM);
        const flushLen = this._buf.length - hold;
        if (flushLen > 0) {
          out.push({content: this._buf.slice(0, flushLen)});
          this._buf = this._buf.slice(flushLen);
        }
        break;
      } else {
        const idx = this._buf.indexOf(endM);
        if (idx < 0) break;
        const blockBody = this._buf.slice(0, idx);
        this._buf = this._buf.slice(idx + endM.length);
        if (this._buf.startsWith('\r\n')) this._buf = this._buf.slice(2);
        else if (this._buf.startsWith('\n')) this._buf = this._buf.slice(1);
        this.state = 'OUTSIDE';

        const parsed = parseCallBlock(blockBody, this.tok, this.toolMap);
        if (parsed.ok && parsed.call) {
          out.push(...this._encodeCallDeltas(parsed.call));
        } else {
          this.validationErrors.push(parsed.reason ?? 'unknown_validation_error');
          // Never execute an invalid/undeclared tool call; surface as plain text.
          out.push({content: `${startM}${blockBody}${endM}`});
        }
      }
    }
    return out;
  }

  finalize(upstreamFinishReason = 'stop', {eofClean = true} = {}) {
    if (this.state === 'IN_CALL') {
      const err = new Error(
        `unterminated tool call block (buffered=${this._buf.length}, upstreamFinish=${upstreamFinishReason}, eofClean=${eofClean})`,
      );
      err.code = 'INCOMPLETE_TOOL_CALL';
      throw err;
    }
    if (!eofClean && this.emittedCalls.length > 0) {
      const err = new Error('upstream stream ended prematurely after partial tool turn');
      err.code = 'INCOMPLETE_TOOL_CALL';
      throw err;
    }
    const tail = [];
    if (this._buf.length > 0) {
      tail.push({content: this._buf});
      this._buf = '';
    }
    const finishReason = this.emittedCalls.length > 0 ? 'tool_calls' : (upstreamFinishReason || 'stop');
    return {tail, finishReason};
  }
}
