// Tool admission for delegated tasks. OS permissions remain a host responsibility.
import {closeSync, constants, fstatSync, lstatSync, openSync, realpathSync, readSync} from 'node:fs';
import {createHash, createPublicKey, verify} from 'node:crypto';
import {relative, resolve, isAbsolute} from 'node:path';

const COORDINATION_FILES = new Set(['GOAL.md', 'PLAN.md', 'DISPATCH.md', 'DECISIONS.md']);
const READ_TOOLS = new Set(['read', 'glob', 'grep', 'list', 'skill']);
const READONLY_MCP_TOOLS = new Set([
  'coord_panel_snapshot', 'coord_blackboard_list', 'coord_conflicts',
  'coord_inbox', 'coord_objection_list', 'coord_task_list', 'coord_task_show',
  'coord_events_query', 'coord_decisions', 'coord_review_list', 'coord_dag_status',
  'coord_context_pack',
]);
const COORDINATION_TOOLS = new Set(['subagent', 'task', 'todowrite', 'todoread']);
const SHELL_TOOLS = new Set(['bash', 'shell']);
const WRITE_TOOLS = new Set(['write', 'edit', 'apply_patch']);
const PATH_KEYS = ['path', 'filePath', 'file_path', 'target'];

function isReadOnlyMcp(tool) {
  if (typeof tool !== 'string') return false;
  if (READONLY_MCP_TOOLS.has(tool)) return true;
  const tail = tool.includes('__') ? tool.split('__').at(-1) : (tool.includes(':') ? tool.split(':').at(-1) : null);
  return Boolean(tail && READONLY_MCP_TOOLS.has(tail));
}

export function assessMonitorMode(tool, args, {chiefMode = 'execution'} = {}) {
  if (chiefMode !== 'monitor') return null;
  if (READ_TOOLS.has(tool) || isReadOnlyMcp(tool)) {
    return {allowed: true, code: 'MONITOR_READ_ALLOWED', chiefMode};
  }
  if (SHELL_TOOLS.has(tool) && readonlyDiagnostic(args)) {
    return {allowed: true, code: 'MONITOR_READONLY_DIAG_ALLOWED', chiefMode};
  }
  return {
    allowed: false,
    code: 'MONITOR_READONLY_VIOLATION',
    chiefMode,
    tool,
    reason: 'Monitor Chief runs in strict read-only mode; write, dispatch, shell mutation, ACK, review tick, and approval tools are prohibited.',
  };
}

function pathsOverlap(a, b) {
  if (!a || !b) return false;
  return a === b || a.startsWith(b + '/') || b.startsWith(a + '/');
}

export function assessSharedWorktreeConflict(tool, args, workspace, {
  session = null,
  worktreeId = null,
  activeIntents = [],
  requireExplicitClaim = false,
  parentSession = null,
  boundTaskId = null,
} = {}) {
  if (!worktreeId || !Array.isArray(activeIntents)) return null;
  const activeOnWt = activeIntents.filter(it => it && it.status === 'ACTIVE' && it.worktree_id === worktreeId);
  // P0-4: Allow a spawned child Builder to inherit its own parent Chief's pre-claim reservation
  // for the same task/worktree before execute.after atomic transfer completes (prevents parent locking child!).
  const isOwnIntent = it => {
    if (session && it.owner_session === session) return true;
    if (parentSession && it.owner_session === parentSession && it.owner_agent === 'builder') {
      if (!boundTaskId || !it.task_id || it.task_id === boundTaskId) return true;
    }
    return false;
  };
  const mine = activeOnWt.filter(isOwnIntent);
  const others = activeOnWt.filter(it => !isOwnIntent(it));

  if (WRITE_TOOLS.has(tool)) {
    if (!activeOnWt.length && !requireExplicitClaim) return null;
    const rawPaths = directWritePaths(tool, args || {});
    const canonical = [];
    for (const p of rawPaths) {
      const dest = destination(workspace, p);
      if (!dest) {
        return {
          blocked: true,
          code: 'UNSAFE_WRITE_PATH',
          worktreeId,
          path: p,
          reason: 'Rejected symlink, path traversal, or non-canonical write path in shared worktree.',
        };
      }
      canonical.push(dest);
    }
    if (requireExplicitClaim && !mine.length) {
      return {
        blocked: true,
        code: 'UNCLAIMED_SHARED_WORKTREE_WRITE',
        worktreeId,
        targetPaths: canonical,
        resolutionOptions: ['claim_coord_task', 'use_separate_worktree'],
        reason: 'Shared-worktree enforce mode requires an active SQLite task claim before writing.',
      };
    }
    if (mine.length && canonical.length) {
      const myPaths = mine.flatMap(m => (Array.isArray(m.paths) && m.paths.length ? m.paths : ['*']));
      if (!myPaths.includes('*')) {
        const outside = canonical.filter(cp => !myPaths.some(mp => cp === mp || cp.startsWith(mp + '/')));
        if (outside.length) {
          return {
            blocked: true,
            code: 'WRITE_OUTSIDE_CLAIMED_SCOPE',
            worktreeId,
            outsidePaths: outside,
            claimedPaths: [...new Set(myPaths)],
            resolutionOptions: ['update_task_scope', 'use_separate_worktree'],
            reason: 'Target write path falls outside this session active claimed write_paths scope.',
          };
        }
      }
    }
    for (const other of others) {
      const oPaths = Array.isArray(other.paths) && other.paths.length ? other.paths : ['*'];
      const overlaps = [];
      for (const cp of canonical) {
        if (oPaths.includes('*') || oPaths.some(op => pathsOverlap(cp, op))) overlaps.push(cp);
      }
      if (overlaps.length) {
        return {
          blocked: true,
          code: 'SHARED_WORKTREE_WRITE_CONFLICT',
          worktreeId,
          overlappingPaths: [...new Set(overlaps)],
          conflictTaskId: other.task_id ?? null,
          conflictOwnerAgent: other.owner_agent ?? null,
          conflictOwnerSession: other.owner_session ?? null,
          resolutionOptions: ['wait_for_completion', 'negotiate_scope', 'use_separate_worktree', 'merge_later'],
          reason: 'Canonical target path overlaps with another active writer in the same physical worktree.',
        };
      }
    }
    return others.length ? {blocked: false, code: 'SHARED_WORKTREE_DISJOINT_ALLOWED', worktreeId} : null;
  }

  if (!others.length) return null;
  if (SHELL_TOOLS.has(tool) && !readonlyDiagnostic(args)) {
    return {
      blocked: true,
      code: 'SHARED_WORKTREE_SHELL_UNCONTROLLED',
      worktreeId,
      activeConflictTasks: others.map(o => o.task_id).filter(Boolean),
      resolutionOptions: ['use_separate_worktree', 'wait_for_completion'],
      reason: 'Uncontrolled shell execution cannot be safely path-isolated in a shared worktree with another active writer; use an isolated git worktree.',
    };
  }
  return null;
}

export function safeRelativePath(path) {
  return typeof path === 'string' && path !== '' && !isAbsolute(path) && !/[\\\r\n\0]/.test(path)
    && path.split('/').every(part => part && part !== '.' && part !== '..');
}

function destination(workspace, path) {
  if (typeof workspace !== 'string' || typeof path !== 'string' || /[\\\r\n\0]/.test(path)) return null;
  if (path.split('/').some(part => part === '..')) return null;
  try {
    const root = realpathSync(workspace);
    const target = resolve(root, path);
    const rel = relative(root, target);
    if (!safeRelativePath(rel)) return null;
    // Reject symbolic links in every component and hard links at the target.
    let actual = root;
    const parts = rel.split('/');
    for (const [index, part] of parts.entries()) {
      actual = resolve(actual, part);
      try {
        const stat = lstatSync(actual);
        if (stat.isSymbolicLink()) return null;
        if (index < parts.length - 1 ? !stat.isDirectory() : !stat.isFile() || stat.nlink !== 1) return null;
      } catch (error) {
        if (error.code !== 'ENOENT' || index < parts.length - 1) return null;
      }
    }
    return rel;
  } catch {
    return null;
  }
}

function directWritePaths(tool, args) {
  if (tool === 'write' || tool === 'edit') {
    const paths = new Set(PATH_KEYS.filter(key => Object.hasOwn(args, key)).map(key => args[key]));
    return paths.size === 1 ? [...paths] : [];
  }
  if (tool !== 'apply_patch' || typeof args.patchText !== 'string') return [];
  const lines = args.patchText.trimEnd().split('\n');
  if (lines[0] !== '*** Begin Patch' || lines.at(-1) !== '*** End Patch') return [];
  const paths = [];
  for (const line of lines.slice(1, -1)) {
    const header = /^\*\*\* (?:Add|Update|Delete) File: (.+)$/.exec(line);
    if (header) paths.push(header[1]);
    else if (!/^[ +\-@]|^\*\*\* End of File$/.test(line)) return [];
  }
  return paths;
}

export function approvedWrite(tool, args, workspace, allowed = COORDINATION_FILES) {
  if (!args || typeof args !== 'object' || Array.isArray(args)) return false;
  const paths = directWritePaths(tool, args);
  return paths.length > 0 && paths.every(path => allowed.has(destination(workspace, path)));
}

function readonlyDiagnostic(args) {
  if (!args || typeof args.command !== 'string' || args.command.length > 4096
      || !Object.keys(args).every(key => ['command', 'description', 'timeout', 'workdir', 'cwd'].includes(key))) {
    return false;
  }
  // One command, literal arguments, no shell expansion, redirects, environment changes, or options.
  const command = args.command.trim();
  if (!/^[\w./:-]+(?: [\w./:-]+)*$/.test(command)) return false;
  const [bin, ...operands] = command.split(' ');
  if (bin === 'pwd') return operands.length === 0;
  if (bin === 'git') {
    return ['rev-parse', 'ls-files', 'status'].includes(operands[0])
      && operands.length === 1;
  }
  if (bin === 'python3' && operands[0] === '-B' && operands[1]?.endsWith('tools/tt')
      && ['panel', 'doctor', 'status'].includes(operands[2])) {
    return true;
  }
  return ['ls', 'cat', 'wc', 'stat', 'head', 'tail', 'sha256sum'].includes(bin)
    && operands.every(part => !part.startsWith('-'));
}

export function ownershipVerdict(state, session, {role, parentSession, tool, args, workspace, chiefMode = 'execution'}) {
  if (chiefMode === 'monitor') {
    const mon = assessMonitorMode(tool, args, {chiefMode});
    return mon?.allowed ? {blocked: false, code: mon.code} : {blocked: true, code: 'MONITOR_READONLY_VIOLATION'};
  }
  const rec = session && Object.hasOwn(state.sessions, session) ? state.sessions[session] : null;
  const task = rec && state.tasks[rec.task_id];
  const knownRole = rec?.agent === 'unknown' ? null : rec?.agent;
  const readonly = READ_TOOLS.has(tool) || (SHELL_TOOLS.has(tool) && readonlyDiagnostic(args));
  if (readonly) return {blocked: false, code: 'OWNER_READ_ALLOWED'};

  if (task?.owner_role && (task.owner_session !== session || task.owner_recovery
      || knownRole !== task.owner_role || (role && role !== task.owner_role))) {
    return {blocked: true, code: 'TASK_OWNER_REQUIRED', task_id: task.task_id};
  }
  const parent = parentSession || rec?.parent_session_id;
  const chief = (knownRole ?? role) === 'chief';
  const recGoal = rec?.goal_id || null;
  const owned = Object.values(state.tasks).filter(candidate => candidate.owner_role);
  // Scope delegation restrictions to the delegating session or a Chief bound to the same Goal,
  // never to unrelated Chief sessions sharing the ledger.
  const delegated = owned.filter(candidate =>
    candidate.delegated_by === session
    || (chief && recGoal && candidate.goal_id && candidate.goal_id === recGoal));
  if ((!session || (!knownRole && !role && !delegated.length)) && owned.length) {
    return {blocked: true, code: 'TASK_OWNER_IDENTITY_UNAVAILABLE'};
  }
  if (!task?.owner_role && owned.some(candidate =>
    !candidate.owner_session
      && (parent ? candidate.delegated_by === parent : (knownRole ?? role) === candidate.owner_role)
      && (!knownRole || candidate.owner_role === knownRole))) {
    return {blocked: true, code: 'TASK_OWNER_RECEIPT_PENDING'};
  }
  if (!delegated.length) return {blocked: false, code: 'OWNER_UNMANAGED'};
  if (role && knownRole && role !== knownRole) {
    return {blocked: true, code: 'TASK_OWNER_ROLE_MISMATCH'};
  }
  if (COORDINATION_TOOLS.has(tool) || approvedWrite(tool, args, workspace)) {
    return {blocked: false, code: 'OWNER_COORDINATION_ALLOWED'};
  }
  if (task?.owner_session === session
      && task.owner_transfer?.planVersion === task.plan_version
      && Array.isArray(task.owner_transfer.paths)
      && approvedWrite(tool, args, workspace, new Set(task.owner_transfer.paths))) {
    return {blocked: false, code: 'OWNER_TRANSFER_ALLOWED', task_id: task.task_id};
  }
  return {blocked: true, code: 'TASK_OWNER_REQUIRED'};
}

function readRestrictedFile(path, limit, validate) {
  const fd = openSync(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const stat = fstatSync(fd);
    if (!stat.isFile() || stat.size > limit || !validate(stat)) throw Error('invalid ownership approval file');
    const bytes = Buffer.alloc(limit + 1);
    let count = 0;
    while (count < bytes.length) {
      const read = readSync(fd, bytes, count, bytes.length - count, null);
      if (!read) break;
      count += read;
    }
    if (count > limit) throw Error('ownership approval file too large');
    return bytes.subarray(0, count);
  } finally {
    closeSync(fd);
  }
}

// The trust anchor is selected by the trusted operator process, outside the workspace.
export function verifyTransferReceipt(workspace, receiptPath, trustAnchor, anchorFingerprint) {
  const root = realpathSync(workspace);
  if (!trustAnchor || !isAbsolute(trustAnchor) || realpathSync(trustAnchor) !== trustAnchor
      || relative(root, trustAnchor).split('/')[0] !== '..') {
    throw Error('ownership trust anchor must be an external absolute path');
  }
  if (typeof anchorFingerprint !== 'string' || !/^[a-f0-9]{64}$/.test(anchorFingerprint)) {
    throw Error('pinned ownership approval key fingerprint required');
  }
  const pem = readRestrictedFile(trustAnchor, 8192, stat => stat.nlink === 1
    && !(stat.mode & 0o022) && [0, process.getuid()].includes(stat.uid));
  if (createHash('sha256').update(pem).digest('hex') !== anchorFingerprint) {
    throw Error('ownership approval key fingerprint mismatch');
  }
  const {payload, signature} = JSON.parse(readRestrictedFile(receiptPath, 16384, () => true).toString('utf8'));
  const pub = createPublicKey(pem);
  if (pub.asymmetricKeyType !== 'ed25519' || typeof payload !== 'string'
      || typeof signature !== 'string' || !/^[A-Za-z0-9+/]{86}==$/.test(signature)
      || !verify(null, Buffer.from(payload, 'utf8'), pub, Buffer.from(signature, 'base64'))) {
    throw Error('invalid ownership approval signature');
  }
  const receipt = JSON.parse(payload);
  if (receipt.version !== 1 || receipt.workspace !== root || receipt.old_writer_stopped !== true
      || !Number.isSafeInteger(receipt.expires_at) || Date.now() >= receipt.expires_at
      || receipt.new_role !== 'chief' || !Array.isArray(receipt.paths) || !receipt.paths.length
      || receipt.paths.length > 50 || new Set(receipt.paths).size !== receipt.paths.length
      || !receipt.paths.every(path => safeRelativePath(path) && !path.startsWith('.')
        && destination(root, path) === path)) {
    throw Error('invalid, expired, or unscoped ownership approval');
  }
  return receipt;
}
