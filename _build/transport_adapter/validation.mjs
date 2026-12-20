// Dynamic Tool Schema extraction and structural pre-validation.
//
// Scope boundary: performs structural pre-validation (required, types, nested objects/arrays,
// key-order-independent enum/const, allOf/anyOf/oneOf/not, pattern, numeric/length bounds,
// uniqueItems, boolean schemas) while passing `$ref`/`$defs` through so final execution-time
// validation stays aligned with OpenCode's native tool executor (no conflicting dual standard).
import {createHash, randomBytes} from 'node:crypto';

export function extractToolSchemas(tools) {
  const map = new Map();
  if (!Array.isArray(tools)) return map;
  for (const t of tools) {
    if (!t || typeof t !== 'object') continue;
    const fn = t.type === 'function' ? t.function : t;
    if (!fn || typeof fn !== 'object' || typeof fn.name !== 'string' || !fn.name.trim()) continue;
    const params = fn.parameters && typeof fn.parameters === 'object'
      ? fn.parameters
      : {type: 'object', properties: {}};
    map.set(fn.name, {
      name: fn.name,
      description: typeof fn.description === 'string' ? fn.description : '',
      parameters: params,
    });
  }
  return map;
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

export function validateValueAgainstSchema(val, schema, path = '$') {
  if (schema === true || schema === null || schema === undefined) return {ok: true, reason: null};
  if (schema === false) return {ok: false, reason: `boolean_schema_false:${path}`};
  if (typeof schema !== 'object') return {ok: true, reason: null};
  // Defer $ref resolution to OpenCode's native tool executor rather than false-rejecting valid schemas.
  if (typeof schema.$ref === 'string') return {ok: true, reason: null};

  if (Object.hasOwn(schema, 'const')) {
    if (canonicalStringify(val) !== canonicalStringify(schema.const)) {
      return {ok: false, reason: `const_mismatch:${path}`};
    }
  }
  if (Array.isArray(schema.enum)) {
    const target = canonicalStringify(val);
    if (!schema.enum.some(item => canonicalStringify(item) === target)) {
      return {ok: false, reason: `enum_mismatch:${path}`};
    }
  }
  if (Array.isArray(schema.allOf)) {
    for (const sub of schema.allOf) {
      const res = validateValueAgainstSchema(val, sub, path);
      if (!res.ok) return res;
    }
  }
  if (Array.isArray(schema.anyOf) && schema.anyOf.length > 0) {
    if (!schema.anyOf.some(sub => validateValueAgainstSchema(val, sub, path).ok)) {
      return {ok: false, reason: `anyOf_failed:${path}`};
    }
  }
  if (Array.isArray(schema.oneOf) && schema.oneOf.length > 0) {
    const matches = schema.oneOf.filter(sub => validateValueAgainstSchema(val, sub, path).ok).length;
    if (matches !== 1) return {ok: false, reason: `oneOf_failed:${path}`};
  }
  if (schema.not !== undefined) {
    if (validateValueAgainstSchema(val, schema.not, path).ok) {
      return {ok: false, reason: `not_failed:${path}`};
    }
  }

  if (schema.type !== undefined) {
    const types = Array.isArray(schema.type) ? schema.type : [schema.type];
    if (!types.some(t => matchesPrimitiveType(val, t))) {
      return {ok: false, reason: `type_mismatch:${path}:expected_${types.join('|')}`};
    }
  }

  if (typeof val === 'string') {
    if (Number.isInteger(schema.minLength) && val.length < schema.minLength) {
      return {ok: false, reason: `minLength:${path}`};
    }
    if (Number.isInteger(schema.maxLength) && val.length > schema.maxLength) {
      return {ok: false, reason: `maxLength:${path}`};
    }
    if (typeof schema.pattern === 'string') {
      try {
        if (!new RegExp(schema.pattern).test(val)) {
          return {ok: false, reason: `pattern_mismatch:${path}`};
        }
      } catch {
        // Ignore invalid regex in third-party schema; let native executor decide.
      }
    }
  }

  if (typeof val === 'number') {
    if (typeof schema.minimum === 'number' && val < schema.minimum) {
      return {ok: false, reason: `minimum:${path}`};
    }
    if (typeof schema.maximum === 'number' && val > schema.maximum) {
      return {ok: false, reason: `maximum:${path}`};
    }
    if (typeof schema.exclusiveMinimum === 'number' && val <= schema.exclusiveMinimum) {
      return {ok: false, reason: `exclusiveMinimum:${path}`};
    }
    if (typeof schema.exclusiveMaximum === 'number' && val >= schema.exclusiveMaximum) {
      return {ok: false, reason: `exclusiveMaximum:${path}`};
    }
  }

  if (Array.isArray(val)) {
    if (Number.isInteger(schema.minItems) && val.length < schema.minItems) {
      return {ok: false, reason: `minItems:${path}`};
    }
    if (Number.isInteger(schema.maxItems) && val.length > schema.maxItems) {
      return {ok: false, reason: `maxItems:${path}`};
    }
    if (schema.uniqueItems === true) {
      const seen = new Set();
      for (const item of val) {
        const key = canonicalStringify(item);
        if (seen.has(key)) return {ok: false, reason: `uniqueItems:${path}`};
        seen.add(key);
      }
    }
    if (schema.items && typeof schema.items === 'object' && !Array.isArray(schema.items)) {
      for (let i = 0; i < val.length; i++) {
        const res = validateValueAgainstSchema(val[i], schema.items, `${path}[${i}]`);
        if (!res.ok) return res;
      }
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
    for (const [k, v] of Object.entries(val)) {
      if (Object.hasOwn(props, k)) {
        const res = validateValueAgainstSchema(v, props[k], `${path}.${k}`);
        if (!res.ok) return res;
      } else if (schema.additionalProperties === false) {
        return {ok: false, reason: `additional_property_forbidden:${path}.${k}`};
      } else if (schema.additionalProperties && typeof schema.additionalProperties === 'object') {
        const res = validateValueAgainstSchema(v, schema.additionalProperties, `${path}.${k}`);
        if (!res.ok) return res;
      }
    }
  }

  return {ok: true, reason: null};
}

export function validateToolCall(name, args, toolMap) {
  if (typeof name !== 'string' || !name.trim()) {
    return {ok: false, reason: 'missing_tool_name'};
  }
  const schema = toolMap.get(name);
  if (!schema) {
    return {ok: false, reason: `undeclared_tool:${name}`};
  }
  if (!args || typeof args !== 'object' || Array.isArray(args)) {
    return {ok: false, reason: 'arguments_not_object'};
  }
  return validateValueAgainstSchema(args, schema.parameters ?? {type: 'object'}, name);
}

export function buildValidatedCall(name, args, toolMap) {
  const check = validateToolCall(name, args, toolMap);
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
