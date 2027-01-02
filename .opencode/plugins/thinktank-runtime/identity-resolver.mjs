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
const SAFE_AGENT_SLUG_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;

export function parseExtraAgents(raw) {
  const list = Array.isArray(raw)
    ? raw
    : typeof raw === 'string'
      ? raw.split(',')
      : [];
  const out = [];
  for (const item of list) {
    const s = String(item ?? '').trim();
    if (s && SAFE_AGENT_SLUG_RE.test(s) && !CANONICAL_SET.has(s) && !out.includes(s)) {
      out.push(s);
    }
  }
  return out;
}

export function normalizeCanonicalRole(rawRole, extraSet = null) {
  if (typeof rawRole !== 'string') return null;
  const trimmed = rawRole.trim();
  if (!trimmed || trimmed.toUpperCase() === 'UNKNOWN') return null;
  if (!CANONICAL_SET.has(trimmed) && !(extraSet && extraSet.has(trimmed))) return null;
  return trimmed;
}

export function isAuxiliaryRequestKind(kind) {
  if (typeof kind !== 'string' || !kind.trim()) return false;
  return AUXILIARY_KINDS.has(kind.trim().toLowerCase());
}

export function createIdentityResolver({
  hostInstanceId = 'unknown-host',
  chiefMode = 'execution',
  sourceNamespace = 'opencode',
  extraAgents = [],
  now = Date.now,
} = {}) {
  const extraList = parseExtraAgents(extraAgents);
  const extraSet = new Set(extraList);
  // sessionId -> {
  //   role: string,                 // current active turn effective role ('UNKNOWN' until verified in this turn)
  //   lastVerifiedRole: string,     // historical last verified canonical role (never grants active-turn privilege alone!)
  //   roleRevision: number,         // strictly monotonic >= 0 across turns & restarts
  //   status: 'PENDING'|'VERIFIED'|'CONFLICT',
  //   turnVerified: boolean,        // true ONLY when the current turn received an authoritative canonical role
  //   mode: 'execution'|'monitor'|'coordination',
  //   activationEpoch: number,
  //   sourceNamespace: string,
  //   currentTurnKey: string|null,
  //   turnClosed: boolean,
  //   closedTurnKeys: Set<string>,  // bounded set of closed turnKeys so late events cannot resurrect old roles
  //   turnCounter: number,
  //   provenance: object|null,
  //   conflictEvidence: array,
  //   memberId: string|null,
  //   hydrated: boolean,
  //   updatedAt: number,
  // }
  const sessions = new Map();
  const MAX_CLOSED_TURNS = 64;

  function recordClosedTurn(rec, tk) {
    if (!tk) return;
    rec.closedTurnKeys.add(tk);
    if (rec.closedTurnKeys.size > MAX_CLOSED_TURNS) {
      const oldest = rec.closedTurnKeys.values().next().value;
      rec.closedTurnKeys.delete(oldest);
    }
  }

  function ensure(sid, {mode = null, parentID = null} = {}) {
    if (!sessions.has(sid)) {
      const effMode = mode ?? ((!parentID && chiefMode === 'monitor') ? 'monitor' : chiefMode);
      sessions.set(sid, {
        role: 'UNKNOWN',
        lastVerifiedRole: 'UNKNOWN',
        roleRevision: 0,
        status: 'PENDING',
        turnVerified: false,
        mode: effMode,
        activationEpoch: 1,
        sourceNamespace,
        currentTurnKey: null,
        turnClosed: true,
        closedTurnKeys: new Set(),
        turnCounter: 0,
        provenance: null,
        conflictEvidence: [],
        memberId: null,
        hydrated: false,
        updatedAt: now(),
      });
    }
    return sessions.get(sid);
  }

  function snapshot(s) {
    return {
      role: s.role,
      lastVerifiedRole: s.lastVerifiedRole,
      roleRevision: s.roleRevision,
      status: s.status,
      turnVerified: s.turnVerified,
      mode: s.mode,
      activationEpoch: s.activationEpoch,
      sourceNamespace: s.sourceNamespace,
      currentTurnKey: s.currentTurnKey,
      turnClosed: s.turnClosed,
      provenance: s.provenance ? {...s.provenance} : null,
      conflictEvidence: [...s.conflictEvidence],
      memberId: s.memberId,
      hydrated: s.hydrated,
      updatedAt: s.updatedAt,
    };
  }

  return {
    get(sid) {
      if (!sid || !sessions.has(sid)) return null;
      return snapshot(sessions.get(sid));
    },

    /**
     * Hydrate historical watermark (roleRevision, activationEpoch, lastVerifiedRole, memberId) from SQLite
     * on process restart. NEVER grants active-turn verification (`turnVerified` remains false until live host hook verifies).
     */
    hydrate(sid, coordAgent) {
      if (!sid || !coordAgent || typeof coordAgent !== 'object') return null;
      const rec = ensure(sid);
      const sqlRev = Number(coordAgent.role_revision ?? 0);
      const sqlEpoch = Number(coordAgent.activation_epoch ?? 1);
      if (Number.isInteger(sqlRev) && sqlRev > rec.roleRevision) {
        rec.roleRevision = sqlRev;
      }
      if (Number.isInteger(sqlEpoch) && sqlEpoch > rec.activationEpoch) {
        rec.activationEpoch = sqlEpoch;
      }
      const histRole = normalizeCanonicalRole(coordAgent.role, extraSet);
      if (histRole && rec.lastVerifiedRole === 'UNKNOWN') {
        rec.lastVerifiedRole = histRole;
      }
      if (typeof coordAgent.member_id === 'string' && coordAgent.member_id) {
        rec.memberId = coordAgent.member_id;
      }
      if (typeof coordAgent.source_namespace === 'string' && coordAgent.source_namespace) {
        rec.sourceNamespace = coordAgent.source_namespace;
      }
      rec.hydrated = true;
      return snapshot(rec);
    },

    markTurnClosed(sid) {
      if (!sid || !sessions.has(sid)) return;
      const s = sessions.get(sid);
      if (s.status === 'VERIFIED' && s.role !== 'UNKNOWN') {
        s.lastVerifiedRole = s.role;
      }
      recordClosedTurn(s, s.currentTurnKey);
      s.turnClosed = true;
      s.turnVerified = false;
      s.currentTurnKey = null;
      if (s.status !== 'CONFLICT') {
        s.status = 'PENDING';
        s.role = 'UNKNOWN';
      }
    },

    delete(sid) {
      if (sid) sessions.delete(sid);
    },

    /**
     * Observe an authoritative host hook/event for a session (v1.6.1 Batch C).
     * - Separates historical `lastVerifiedRole` from active-turn `role` / `turnVerified`.
     * - Rejects late events from previously closed turns (`stale_closed_turn`).
     * - Rejects stale lower `incomingRevision` or `incomingActivationEpoch`.
     * - Never inherits prior turn's verified role into a new turn with missing `rawAgent`.
     * - Never lets auxiliary requests (title/summary/compaction) overwrite execution role.
     * - Detects contradictory authoritative roles within the same active turn -> status='CONFLICT'.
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
      incomingActivationEpoch = null,
    } = {}) {
      if (typeof sid !== 'string' || !sid.trim()) {
        return {changed: false, ignored: true, reason: 'missing_session_id', record: null};
      }
      if (isAuxiliaryRequestKind(requestKind)) {
        return {changed: false, ignored: true, reason: `auxiliary_request:${requestKind}`, record: this.get(sid)};
      }
      const rec = ensure(sid, {mode, parentID});
      const ts = now();

      // Reject stale out-of-order incoming revision / activation epoch / already-closed turn!
      if (Number.isInteger(incomingActivationEpoch) && incomingActivationEpoch < rec.activationEpoch) {
        return {changed: false, ignored: true, reason: 'stale_activation_epoch', record: snapshot(rec)};
      }
      if (Number.isInteger(incomingRevision) && incomingRevision < rec.roleRevision) {
        return {changed: false, ignored: true, reason: 'stale_role_revision', record: snapshot(rec)};
      }
      if (turnKey && rec.closedTurnKeys.has(turnKey)) {
        return {changed: false, ignored: true, reason: 'stale_closed_turn', record: snapshot(rec)};
      }

      const canonical = normalizeCanonicalRole(rawAgent, extraSet);
      const rawNonEmpty = typeof rawAgent === 'string' && rawAgent.trim().length > 0 && rawAgent.trim().toUpperCase() !== 'UNKNOWN';

      // Non-canonical role strings (e.g. model-invented 'super-chief') are NEVER accepted as verified!
      if (rawNonEmpty && !canonical) {
        return {
          changed: false,
          ignored: true,
          reason: `non_canonical_role:${rawAgent.trim().slice(0, 64)}`,
          record: snapshot(rec),
        };
      }

      // Detect whether this observation starts a NEW turn (previous turn closed, or explicit new turnKey differs)
      const isExplicitNewTurn = Boolean(turnKey && rec.currentTurnKey && turnKey !== rec.currentTurnKey);
      const startingNewTurn = rec.turnClosed || isExplicitNewTurn;
      if (startingNewTurn) {
        if (rec.status === 'VERIFIED' && rec.role !== 'UNKNOWN') {
          rec.lastVerifiedRole = rec.role;
        }
        recordClosedTurn(rec, rec.currentTurnKey);
        rec.turnCounter += 1;
        rec.currentTurnKey = turnKey ?? `turn-auto-${rec.turnCounter}`;
        rec.turnClosed = false;
        rec.turnVerified = false;
        rec.status = 'PENDING';
        rec.role = 'UNKNOWN';
        rec.conflictEvidence = [];
      }

      // Missing/empty agent:
      // - If starting a NEW turn (after turnClosed or new turnKey), stay PENDING/UNKNOWN (do NOT inherit old turn role!).
      // - If within the SAME already-verified active turn (e.g. late empty prompt), preserve current turn's verified role.
      if (!canonical) {
        if (!startingNewTurn && rec.status === 'VERIFIED' && rec.turnVerified) {
          return {
            changed: false,
            ignored: true,
            reason: 'preserve_verified_in_same_turn',
            record: snapshot(rec),
          };
        }
        rec.updatedAt = ts;
        return {
          changed: startingNewTurn,
          ignored: false,
          reason: 'pending_agent',
          record: snapshot(rec),
        };
      }

      const prov = {
        source,
        hostInstanceId,
        activationEpoch: rec.activationEpoch,
        sourceNamespace: rec.sourceNamespace,
        eventType: eventType ?? source,
        eventId: eventId ?? null,
        dispatchReceiptId: dispatchReceiptId ?? null,
        observedAt: new Date(ts).toISOString(),
        turnKey: rec.currentTurnKey,
      };

      // Case 1: Active turn is PENDING -> resolve authoritative role for this turn!
      if (rec.status === 'PENDING' || !rec.turnVerified) {
        const switched = rec.lastVerifiedRole !== 'UNKNOWN' && rec.lastVerifiedRole !== canonical;
        const upgraded = rec.lastVerifiedRole === 'UNKNOWN';
        if (upgraded || switched) {
          rec.roleRevision = Math.max(1, rec.roleRevision + 1);
        } else if (rec.roleRevision < 1) {
          rec.roleRevision = 1;
        }
        rec.role = canonical;
        rec.lastVerifiedRole = canonical;
        rec.status = 'VERIFIED';
        rec.turnVerified = true;
        rec.provenance = prov;
        rec.conflictEvidence = [];
        rec.updatedAt = ts;
        return {
          changed: true,
          conflict: false,
          upgradedFromPending: upgraded,
          switched,
          record: snapshot(rec),
        };
      }

      // Case 2: Same authoritative role confirmed in the same active turn
      if (rec.status === 'VERIFIED' && rec.role === canonical) {
        rec.provenance = prov;
        rec.updatedAt = ts;
        return {changed: false, conflict: false, confirmed: true, record: snapshot(rec)};
      }

      // Case 3: Contradictory authoritative role within the SAME active turn -> CONFLICT!
      const prior = rec.provenance ? {role: rec.role, ...rec.provenance} : {role: rec.role};
      rec.status = 'CONFLICT';
      rec.turnVerified = false;
      rec.conflictEvidence = [...rec.conflictEvidence.slice(-4), prior, {role: canonical, ...prov}];
      rec.updatedAt = ts;
      return {
        changed: true,
        conflict: true,
        reason: `same_turn_role_conflict:${rec.role}_vs_${canonical}`,
        record: snapshot(rec),
      };
    },

    /**
     * Evaluate whether a tool call is allowed under current active-turn identity state (ID-03, ID-10, Batch C).
     * - Read-only diagnostic tools are ALWAYS allowed for unregistered/PENDING/UNKNOWN/CONFLICT.
     * - Role-sensitive tools are ALWAYS blocked on CONFLICT.
     * - When `requireVerified=true`, role-sensitive tools are blocked for unregistered sessions, PENDING/UNKNOWN,
     *   or closed/unverified new turns (`!rec.turnVerified`) — historical `lastVerifiedRole` alone is NOT sufficient!
     */
    checkToolBoundary(sid, tool, {requireVerified = false} = {}) {
      if (!sid || !tool) return {allowed: true};
      if (READONLY_TOOLS.has(tool)) return {allowed: true, readonly: true};
      if (!ROLE_SENSITIVE_TOOLS.has(tool)) return {allowed: true};
      const rec = sessions.get(sid);
      if (!rec) {
        if (requireVerified) {
          return {
            allowed: false,
            code: 'IDENTITY_ROLE_UNVERIFIED',
            role: 'UNKNOWN',
            lastVerifiedRole: 'UNKNOWN',
            roleRevision: 0,
            reason: 'Unregistered session has no verified canonical host role for role-sensitive operation.',
          };
        }
        return {allowed: true};
      }
      if (rec.status === 'CONFLICT') {
        return {
          allowed: false,
          code: 'IDENTITY_ROLE_CONFLICT',
          role: rec.role,
          lastVerifiedRole: rec.lastVerifiedRole,
          roleRevision: rec.roleRevision,
          reason: 'Conflicting authoritative host roles detected in active turn; role-sensitive tool refused while read-only diagnostics remain allowed.',
          conflictEvidence: rec.conflictEvidence,
        };
      }
      if (requireVerified && (!rec.turnVerified || rec.status !== 'VERIFIED' || rec.role === 'UNKNOWN')) {
        return {
          allowed: false,
          code: 'IDENTITY_ROLE_UNVERIFIED',
          role: rec.role,
          lastVerifiedRole: rec.lastVerifiedRole,
          roleRevision: rec.roleRevision,
          reason: 'Current execution turn has no verified canonical host role; privileged action refused until verified.',
        };
      }
      return {
        allowed: true,
        role: rec.role,
        lastVerifiedRole: rec.lastVerifiedRole,
        roleRevision: rec.roleRevision,
        status: rec.status,
      };
    },
  };
}
