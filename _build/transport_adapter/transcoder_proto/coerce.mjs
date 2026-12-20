// Schema-aware non-string coercion helper for IncrementalDsmlTranscoder (aligned with vLLM v0.23.0).

export function coerceScalarBySchema(rawValue, propSchema) {
  const trimmed = String(rawValue).trim();
  if (!trimmed) {
    return {ok: false, reason: 'empty_non_string_value'};
  }
  try {
    const parsed = JSON.parse(trimmed);
    return {ok: true, value: parsed};
  } catch {
    // Fallback if schema explicitly allows string or untyped
    const allowed = propSchema && typeof propSchema === 'object'
      ? (Array.isArray(propSchema.type) ? propSchema.type : (propSchema.type ? [propSchema.type] : []))
      : [];
    if (allowed.includes('string')) {
      return {ok: true, value: rawValue};
    }
    return {ok: false, reason: 'invalid_json_for_string_false'};
  }
}
