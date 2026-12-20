// Dynamic Tool Schema extraction and lightweight structural pre-validation (P2.4).
//
// Explicit Scope Boundary:
// Transport Adapter performs ONLY transport-level pre-validation:
//   - Strict tool schema extraction (Boolean schemas `true`/`false`, duplicate tool rejection,
//     non-`function` tool rejection)
//   - Declared tool allowlist, required keys, top-level primitive types, `string="false"` JSON coercion
// Complex JSON Schema keywords ($ref, $defs, allOf/anyOf/oneOf/not, pattern, uniqueItems,
// patternProperties, dependentRequired, if/then/else) are delegated to OpenCode's native tool
// executor so we never maintain a conflicting second JSON Schema engine.
import {createHash, randomBytes} from 'node:crypto';

export function extractToolSchemasStrict(tools) {
  const map = new Map();
  if (!Array.isArray(tools)) return {ok: true, map, reason: null};
  for (let i = 0; i < tools.length; i++) {
    const t = tools[i];
    if (!t || typeof t !== 'object') {
      return {ok: false, map, reason: `invalid_tool_entry_at_${i}`};
    }
    if (t.type !== undefined && t.type !== 'function') {
      return {ok: false, map, reason: `unsupported_tool_type:${String(t.type)}`};
    }
    const fn = t.type === 'function' ? t.function : t;
    if (!fn || typeof fn !== 'object' || typeof fn.name !== 'string' || !fn.name.trim()) {
      return {ok: false, map, reason: `missing_tool_name_at_${i}`};
    }
    const name = fn.name.trim();
    if (map.has(name)) {
      return {ok: false, map, reason: `duplicate_tool_name:${name}`};
    }
    // Preserve Boolean schemas (`parameters: false` or `parameters: true`) faithfully.
    let params;
    if (typeof fn.parameters === 'boolean') {
      params = fn.parameters;
    } else if (fn.parameters && typeof fn.parameters === 'object' && !Array.isArray(fn.parameters)) {
      params = fn.parameters;
    } else if (fn.parameters === undefined || fn.parameters === null) {
      params = {type: 'object', properties: {}};
    } else {
      return {ok: false, map, reason: `invalid_tool_parameters_schema:${name}`};
    }
    map.set(name, {
      name,
      description: typeof fn.description === 'string' ? fn.description : '',
      parameters: params,
    });
  }
  return {ok: true, map, reason: null};
}

export function extractToolSchemas(tools) {
  const res = extractToolSchemasStrict(tools);
  if (!res.ok) throw new Error(res.reason);
  return res.map;
}

export function canonicalStringify(val) {
  if (val === null || typeof val !== 'object') return JSON.stringify(val);
  if (Array.isArray(val)) return '[' + val.map(canonicalStringify).join(',') + ']';
  const keys = Object.keys(val).sort();
  return '{' + keys.map(k => `${JSON.stringify(k)}:${canonicalStringify(val[k])}`).join(',') + '}';
}

function matchesPrimitiveType(val, expectedType) {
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

export function coerceNonStringParam(rawValue, propSchema) {
  const trimmed = String(rawValue ?? '').trim();
  if (!trimmed) {
    return {ok: false, reason: 'empty_non_string_value', value: null};
  }
  try {
    return {ok: true, reason: null, value: JSON.parse(trimmed)};
  } catch {
    // Allow string fallback ONLY when the declared property schema explicitly permits string.
    const types = propSchema && typeof propSchema === 'object'
      ? (Array.isArray(propSchema.type) ? propSchema.type : (propSchema.type ? [propSchema.type] : []))
      : [];
    if (types.includes('string')) {
      return {ok: true, reason: null, value: String(rawValue)};
    }
    return {ok: false, reason: 'invalid_json', value: null};
  }
}

/**
 * Lightweight transport-layer structural pre-validation.
 * Complex JSON Schema semantics ($ref, allOf/anyOf/oneOf/not, pattern, uniqueItems, etc.)
 * are intentionally delegated to OpenCode's native tool executor.
 */
export function validateValueAgainstSchema(val, schema, path = '$') {
  if (schema === true || schema === null || schema === undefined) return {ok: true, reason: null};
  if (schema === false) return {ok: false, reason: `boolean_schema_false:${path}`};
  if (typeof schema !== 'object') return {ok: true, reason: null};
  if (typeof schema.$ref === 'string') return {ok: true, reason: null};

  if (schema.type !== undefined) {
    const types = Array.isArray(schema.type) ? schema.type : [schema.type];
    if (!types.some(t => matchesPrimitiveType(val, t))) {
      return {ok: false, reason: `type_mismatch:${path}:expected_${types.join('|')}`};
    }
  }

  if (val !== null && typeof val === 'object' && !Array.isArray(val)) {
    const required = Array.isArray(schema.required) ? schema.required : [];
    for (const reqKey of required) {
      if (!Object.hasOwn(val, reqKey) || val[reqKey] === undefined) {
        return {ok: false, reason: `missing_required:${path}.${reqKey}`};
      }
    }
    const props = schema.properties && typeof schema.properties === 'object' ? schema.properties : {};
    const hasComplexObjectRule = Boolean(schema.patternProperties || schema.dependentRequired || schema.if);
    for (const [k, v] of Object.entries(val)) {
      if (Object.hasOwn(props, k)) {
        const res = validateValueAgainstSchema(v, props[k], `${path}.${k}`);
        if (!res.ok) return res;
      } else if (!hasComplexObjectRule && schema.additionalProperties === false) {
        return {ok: false, reason: `additional_property_forbidden:${path}.${k}`};
      }
    }
  }

  return {ok: true, reason: null};
}

export function validateToolCallLight(name, args, toolMap) {
  if (typeof name !== 'string' || !name.trim()) {
    return {ok: false, reason: 'missing_tool_name'};
  }
  if (!toolMap) return {ok: true, reason: null};
  const schema = toolMap.get(name);
  if (!schema) {
    return {ok: false, reason: `undeclared_tool:${name}`};
  }
  if (!args || typeof args !== 'object' || Array.isArray(args)) {
    return {ok: false, reason: 'arguments_not_object'};
  }
  return validateValueAgainstSchema(args, schema.parameters, name);
}

export function validateToolCall(name, args, toolMap) {
  return validateToolCallLight(name, args, toolMap);
}

export function buildValidatedCall(name, args, toolMap) {
  const check = validateToolCallLight(name, args, toolMap);
  if (!check.ok) return {ok: false, reason: check.reason, call: null};
  const serializedArgs = JSON.stringify(args);
  return {
    ok: true,
    reason: null,
    call: {
      id: `call_tt_${randomBytes(6).toString('hex')}`,
      name,
      arguments: args,
      serializedArgs,
      argBytes: Buffer.byteLength(serializedArgs, 'utf8'),
      argSha256: createHash('sha256').update(serializedArgs, 'utf8').digest('hex').slice(0, 16),
    },
  };
}
