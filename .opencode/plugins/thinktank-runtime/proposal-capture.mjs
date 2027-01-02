// v1.6.3 P0-B: Strict JS DECISION_PROPOSAL extractor & pre-validator for runtime tool.execute.after.
// Runs BEFORE generic output clipping so immutable raw DE output is never silently lost.
// Mirrors tools/tt_coord/proposals.py rules: single strict JSON block, bounded size, no raw DSML,
// no forged identity/approval fields, disposition === 'PROPOSED'.
import {createHash} from 'node:crypto';

export const MAX_PROPOSAL_RAW_BYTES = 131072;
const FENCED_JSON_RE = /```(?:json|JSON)\s*\n([\s\S]*?)\n```/g;
const RAW_DSML_RE = /<[|｜]DSML[|｜]/i;

const FORBIDDEN_IDENTITY_FIELDS = new Set([
  'decider_session', 'decider_role', 'decider_role_revision', 'decider_activation_epoch',
  'parent_session_id', 'dispatch_id', 'dispatch_receipt_id', 'host_instance_id', 'call_id',
  'approval_ref', 'approver', 'principal', 'trust_status', 'proof_kind', 'status',
  'policy_id', 'policy_revision', 'policy_digest', 'scope_level', 'scope_ref',
  'project_id', 'worktree_id', 'goal_id', 'task_id',
]);

const ALLOWED_FIELDS = new Set([
  'schema_version', 'kind', 'decision_id', 'requested_revision', 'selected', 'operation',
  'decision_summary', 'evidence_refs', 'alternative', 'crux', 'flip_conditions',
  'residual_risks', 'disposition',
]);

export function extractRawToolResultText(result) {
  const c = result?.content;
  if (typeof c === 'string') return c;
  if (Array.isArray(c)) {
    const parts = c
      .filter(x => x && x.type === 'text' && typeof x.text === 'string')
      .map(x => x.text);
    if (parts.length > 0) return parts.join('\n');
  }
  if (typeof result?.text === 'string') return result.text;
  if (typeof result?.output === 'string') return result.output;
  return null;
}

export function prevalidateDecisionProposal(rawText) {
  if (typeof rawText !== 'string' || !rawText.trim()) {
    return {ok: false, code: 'PROPOSAL_EMPTY', detail: 'empty DE output'};
  }
  const rawBytes = Buffer.byteLength(rawText, 'utf8');
  const rawDigest = createHash('sha256').update(rawText, 'utf8').digest('hex');
  if (rawBytes > MAX_PROPOSAL_RAW_BYTES) {
    return {ok: false, code: 'PROPOSAL_SIZE_EXCEEDED', detail: `raw output ${rawBytes}B > ${MAX_PROPOSAL_RAW_BYTES}B`, rawDigest};
  }

  const fenced = [];
  let m;
  FENCED_JSON_RE.lastIndex = 0;
  while ((m = FENCED_JSON_RE.exec(rawText)) !== null) {
    fenced.push(m[1].trim());
  }
  let candidates = fenced;
  let mode = 'fenced';
  if (!candidates.length) {
    const trimmed = rawText.trim();
    if (trimmed.startsWith('{') && trimmed.endsWith('}')) {
      candidates = [trimmed];
      mode = 'bare_object';
    } else {
      mode = 'none';
    }
  }
  if (!candidates.length) {
    if (RAW_DSML_RE.test(rawText)) {
      return {ok: false, code: 'PROPOSAL_RAW_DSML_REJECTED', detail: 'raw DSML text is not a valid DECISION_PROPOSAL', rawDigest};
    }
    return {ok: false, code: 'PROPOSAL_MISSING', detail: 'no DECISION_PROPOSAL JSON block found', rawDigest};
  }
  if (mode === 'fenced') {
    const outside = rawText.replace(FENCED_JSON_RE, '');
    if (RAW_DSML_RE.test(outside)) {
      return {ok: false, code: 'PROPOSAL_RAW_DSML_REJECTED', detail: 'raw DSML outside JSON block is rejected', rawDigest};
    }
  }

  const proposals = [];
  const parseErrors = [];
  for (let i = 0; i < candidates.length; i++) {
    try {
      const obj = JSON.parse(candidates[i]);
      if (obj && typeof obj === 'object' && !Array.isArray(obj) && (obj.kind === 'DECISION_PROPOSAL' || candidates.length === 1)) {
        proposals.push(obj);
      }
    } catch (err) {
      parseErrors.push(`block#${i + 1}: ${err?.message ?? String(err)}`);
    }
  }

  if (proposals.length > 1) {
    return {ok: false, code: 'PROPOSAL_AMBIGUOUS_MULTIPLE', detail: `found ${proposals.length} proposal blocks`, rawDigest};
  }
  if (!proposals.length) {
    return {ok: false, code: 'PROPOSAL_INVALID_JSON', detail: parseErrors.join('; ') || 'invalid JSON', rawDigest};
  }
  if (parseErrors.length) {
    return {ok: false, code: 'PROPOSAL_AMBIGUOUS_INVALID_BLOCK', detail: parseErrors.join('; '), rawDigest};
  }

  const obj = proposals[0];
  const forged = Object.keys(obj).filter(k => FORBIDDEN_IDENTITY_FIELDS.has(k));
  if (forged.length) {
    return {ok: false, code: 'PROPOSAL_FORGED_IDENTITY_FIELD', detail: `forbidden fields: ${forged.join(',')}`, rawDigest};
  }
  const unknown = Object.keys(obj).filter(k => !ALLOWED_FIELDS.has(k));
  if (unknown.length) {
    return {ok: false, code: 'PROPOSAL_UNKNOWN_FIELDS', detail: `unexpected fields: ${unknown.join(',')}`, rawDigest};
  }
  if (obj.schema_version !== 1 || obj.kind !== 'DECISION_PROPOSAL') {
    return {ok: false, code: 'PROPOSAL_INVALID_SCHEMA', detail: 'requires schema_version=1 and kind=DECISION_PROPOSAL', rawDigest};
  }
  if (obj.disposition !== 'PROPOSED') {
    return {ok: false, code: 'PROPOSAL_INVALID_DISPOSITION', detail: `disposition must be PROPOSED (got ${String(obj.disposition)})`, rawDigest};
  }
  if (typeof obj.decision_id !== 'string' || !obj.decision_id.trim() ||
      typeof obj.selected !== 'string' || !obj.selected.trim() ||
      typeof obj.operation !== 'string' || !obj.operation.trim() ||
      typeof obj.decision_summary !== 'string' || !obj.decision_summary.trim() ||
      !Array.isArray(obj.evidence_refs)) {
    return {ok: false, code: 'PROPOSAL_INVALID_SCHEMA', detail: 'missing required decision fields', rawDigest};
  }

  return {ok: true, proposal: obj, rawDigest, rawBytes};
}
