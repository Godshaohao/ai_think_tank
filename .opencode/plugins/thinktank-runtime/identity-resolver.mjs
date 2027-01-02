// v1.6 Batch A: Trusted Identity & Role Resolver (ID-01..04, ID-10).
// Separates:
//   - Canonical 14-agent definitions (statically cross-checked by tools/validate_package.py)
//   - Per-session / per-turn verified role binding + monotonic roleRevision + provenance
//   - Auxiliary/non-execution requests (title, summary, compaction, background) that MUST NOT overwrite active role
//   - Same-turn authoritative conflict detection (CONFLICT) & fail-closed gating for role-sensitive operations

export const CANONICAL_AGENTS = Object.freeze([
  'chief',
  'product-expert',
  'system-architect',
  'math-algorithm',
  'data-knowledge',
  'information-architect',
  'information-designer',
  'communication-expert',
  'philosopher',
  'builder',
  'verifier',
  'knowledge-architect',
  'decision-expert',
  'challenger',
]);

const CANONICAL_SET = new Set(CANONICAL_AGENTS);
const AUXILIARY_KINDS = new Set(['title', 'summary', 'compaction', 'background', 'auxiliary', 'title_generation']);
const ROLE_SENSITIVE_TOOLS = new Set(['subagent', 'task', 'write', 'edit', 'apply_patch', 'bash', 'shell']);
const READONLY_TOOLS = new Set(['read', 'glob', 'grep', 'ls', 'search', 'view', 'list']);

export function normalizeCanonicalRole(rawRole) {
  if (typeof rawRole !== 'string') return null;
  const trimmed = rawRole.trim();
  if (!trimmed || trimmed.toUpperCase() === 'UNKNOWN') return null;
  if (!CANONICAL_SET.has(trimmed)) return null;
  return trimmed;
}

export function isAuxiliaryRequestKind(kind) {
  if (typeof kind !== 'string' || !kind.trim()) return false;
  return AUXILIARY_KINDS.has(kind.trim().toLowerCase());
}

export function createIdentityResolver({hostInstanceId = 'unknown-host', chiefMode = 'execution', now = Date.now} = {}) {
  // sessionId -> {
  //   role: string,                 // 'UNKNOWN' or one of CANONICAL_AGENTS
  //   roleRevision: number,         // 0 for PENDING/UNKNOWN, strictly monotonic >= 1 once verified
  //   status: 'PENDING'|'VERIFIED'|'CONFLICT',
  //   mode: 'execution'|'monitor'|'coordination',
  //   activationEpoch: number,
  //   currentTurnKey: string|null,
  //   turnClosed: boolean,
  //   provenance: object|null,
  //   conflictEvidence: array,
  //   memberId: string|null,
  //   updatedAt: number,
  // }
  const sessions = new Map();

  function ensure(sid, {mode = null, parentID = null} = {}) {
    if (!sessions.has(sid)) {
      const effMode = mode ?? ((!parentID && chiefMode === 'monitor') ? 'monitor' : chiefMode);
      sessions.set(sid, {
        role: 'UNKNOWN',
        roleRevision: 0,
        status: 'PENDING',
        mode: effMode,
        activationEpoch: 1,
        currentTurnKey: null,
        turnClosed: true,
        provenance: null,
        conflictEvidence: [],
        memberId: null,
        updatedAt: now(),
      });
    }
    return sessions.get(sid);
  }

  return {
    get(sid) {
      if (!sid || !sessions.has(sid)) return null;
      const s = sessions.get(sid);
      return {...s, provenance: s.provenance ? {...s.provenance} : null, conflictEvidence: [...s.conflictEvidence]};
    },

    markTurnClosed(sid) {
      if (!sid || !sessions.has(sid)) return;
      const s = sessions.get(sid);
      s.turnClosed = true;
      s.currentTurnKey = null;
    },

    delete(sid) {
      if (sid) sessions.delete(sid);
    },

    /**
     * Observe an authoritative host hook/event for a session.
     * NEVER fabricates 'chief' when rawAgent is missing/non-canonical.
     * NEVER lets auxiliary requests (title/summary/compaction) overwrite execution role.
     * Detects contradictory authoritative roles within the same active turn -> status='CONFLICT'.
     */
    observe(sid, {
      rawAgent = null,
      source = 'unknown',
      eventType = null,
      eventId = null,
      requestKind = null,
      turnKey = null,
      parentID = null,
      mode = null,
      dispatchReceiptId = null,
      incomingRevision = null,
    } = {}) {
      if (typeof sid !== 'string' || !sid.trim()) {
        return {changed: false, ignored: true, reason: 'missing_session_id', record: null};
      }
      if (isAuxiliaryRequestKind(requestKind)) {
        return {changed: false, ignored: true, reason: `auxiliary_request:${requestKind}`, record: this.get(sid)};
      }
      const rec = ensure(sid, {mode, parentID});
      const ts = now();

      // Reject stale out-of-order incoming revision if explicitly supplied.
      if (Number.isInteger(incomingRevision) && incomingRevision < rec.roleRevision) {
        return {changed: false, ignored: true, reason: 'stale_role_revision', record: this.get(sid)};
      }

      const canonical = normalizeCanonicalRole(rawAgent);
      const rawNonEmpty = typeof rawAgent === 'string' && rawAgent.trim().length > 0 && rawAgent.trim().toUpperCase() !== 'UNKNOWN';

      // Non-canonical role strings (e.g. model-invented 'super-chief') are NEVER accepted as verified!
      if (rawNonEmpty && !canonical) {
        return {
          changed: false,
          ignored: true,
          reason: `non_canonical_role:${rawAgent.trim().slice(0, 64)}`,
          record: this.get(sid),
        };
      }

      // Missing/empty agent: keep PENDING/UNKNOWN if not yet verified; NEVER downgrade an already-verified role!
      if (!canonical) {
        return {
          changed: false,
          ignored: rec.status === 'VERIFIED',
          reason: rec.status === 'VERIFIED' ? 'preserve_verified_over_empty' : 'pending_agent',
          record: this.get(sid),
        };
      }

      const prov = {
        source,
        hostInstanceId,
        activationEpoch: rec.activationEpoch,
        eventType: eventType ?? source,
        eventId: eventId ?? null,
        dispatchReceiptId: dispatchReceiptId ?? null,
        observedAt: new Date(ts).toISOString(),
        turnKey: turnKey ?? null,
      };

      const effTurn = turnKey ?? rec.currentTurnKey;
      const sameActiveTurn = !rec.turnClosed && Boolean(
        (turnKey && rec.currentTurnKey && turnKey === rec.currentTurnKey) ||
        (!turnKey && rec.currentTurnKey === null && rec.status === 'VERIFIED' && source !== 'session.context')
      );

      // Case 1: First authoritative resolution (PENDING -> VERIFIED)
      if (rec.status === 'PENDING' || rec.role === 'UNKNOWN') {
        rec.role = canonical;
        rec.roleRevision = Math.max(1, rec.roleRevision + 1);
        rec.status = 'VERIFIED';
        rec.currentTurnKey = effTurn ?? `turn-${rec.roleRevision}`;
        rec.turnClosed = false;
        rec.provenance = prov;
        rec.conflictEvidence = [];
        rec.updatedAt = ts;
        return {changed: true, conflict: false, upgradedFromPending: true, record: this.get(sid)};
      }

      // Case 2: Same authoritative role confirmed
      if (rec.status === 'VERIFIED' && rec.role === canonical) {
        rec.provenance = prov;
        if (turnKey) rec.currentTurnKey = turnKey;
        rec.turnClosed = false;
        rec.updatedAt = ts;
        return {changed: false, conflict: false, confirmed: true, record: this.get(sid)};
      }

      // Case 3: Contradictory authoritative role within the SAME active turn -> CONFLICT!
      if (sameActiveTurn || (rec.status === 'CONFLICT' && (!rec.turnClosed || (turnKey && turnKey === rec.currentTurnKey)))) {
        const prior = rec.provenance ? {role: rec.role, ...rec.provenance} : {role: rec.role};
        rec.status = 'CONFLICT';
        rec.conflictEvidence = [...rec.conflictEvidence.slice(-4), prior, {role: canonical, ...prov}];
        rec.updatedAt = ts;
        return {
          changed: true,
          conflict: true,
          reason: `same_turn_role_conflict:${rec.role}_vs_${canonical}`,
          record: this.get(sid),
        };
      }

      // Case 4: Legitimate role switch on a NEW turn (previous turn closed or distinct explicit turnKey) -> monotonic roleRevision++
      rec.role = canonical;
      rec.roleRevision += 1;
      rec.status = 'VERIFIED';
      rec.currentTurnKey = turnKey ?? `turn-${rec.roleRevision}`;
      rec.turnClosed = false;
      rec.provenance = prov;
      rec.conflictEvidence = [];
      rec.updatedAt = ts;
      return {changed: true, conflict: false, switched: true, record: this.get(sid)};
    },

    /**
     * Evaluate whether a tool call is allowed under current identity verification state (ID-03, ID-10).
     * Read-only diagnostic tools are ALWAYS allowed for PENDING/UNKNOWN/CONFLICT.
     * Role-sensitive tools are BLOCKED on CONFLICT (and on UNKNOWN when requireVerified=true).
     */
    checkToolBoundary(sid, tool, {requireVerified = false} = {}) {
      if (!sid || !tool) return {allowed: true};
      if (READONLY_TOOLS.has(tool)) return {allowed: true, readonly: true};
      if (!ROLE_SENSITIVE_TOOLS.has(tool)) return {allowed: true};
      const rec = sessions.get(sid);
      if (!rec) return {allowed: true};
      if (rec.status === 'CONFLICT') {
        return {
          allowed: false,
          code: 'IDENTITY_ROLE_CONFLICT',
          role: rec.role,
          roleRevision: rec.roleRevision,
          reason: 'Conflicting authoritative host roles detected in active turn; role-sensitive tool refused while read-only diagnostics remain allowed.',
          conflictEvidence: rec.conflictEvidence,
        };
      }
      if (requireVerified && (rec.status !== 'VERIFIED' || rec.role === 'UNKNOWN')) {
        return {
          allowed: false,
          code: 'IDENTITY_ROLE_UNVERIFIED',
          role: rec.role,
          roleRevision: rec.roleRevision,
          reason: 'Session role is UNKNOWN/PENDING; privileged action requires a verified canonical host role.',
        };
      }
      return {allowed: true, role: rec.role, roleRevision: rec.roleRevision, status: rec.status};
    },
  };
}
