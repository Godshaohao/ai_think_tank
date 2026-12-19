import {readFileSync} from 'node:fs';
import {ledger} from './task-guard.mjs';
import {dispatchLedger} from './dispatch.mjs';
import {privateDir} from './runtime.mjs';

const policy = JSON.parse(readFileSync(new URL('./policy.json', import.meta.url), 'utf8')).task_guard;
const USAGE = 'usage: admin.mjs ROOT bind SESSION TASK [--goal GOAL] [--agent AGENT] [--parent PARENT] | approve TASK PLAN EVIDENCE | progress TASK EVIDENCE | status [TASK] | declare-owner TASK PARENT ROLE PLAN DISPATCH [GOAL [BUDGET_JSON]] | transfer-owner RECEIPT | dispatch-status [DISPATCH_ID] | dispatch-reconcile DISPATCH_ID COMPLETED|DISPATCH_FAILED|RUNNING [REASON] | dispatch-close-stale COMPLETED|DISPATCH_FAILED [REASON]';
const [root, op, ...rest] = process.argv.slice(2);
if (!root || !op) {
  throw new Error(USAGE);
}

const dir = privateDir(root);
const l = ledger(dir, policy);
const d = dispatchLedger(dir);

if (op === 'declare-owner' && [5, 6, 7].includes(rest.length)) {
  const [taskId, parentSession, role, plan, dispatchId, goalId, budget] = rest;
  console.log(JSON.stringify(l.declareOwner(taskId, {
    parentSession, role, planVersion: Number(plan), dispatchId, goalId,
    budget: budget ? JSON.parse(budget) : null,
  })));
} else if (op === 'transfer-owner' && rest.length === 1) {
  const {THINKTANK_OWNERSHIP_APPROVER_KEY, THINKTANK_OWNERSHIP_APPROVER_SHA256} = process.env;
  console.log(JSON.stringify(l.transferOwner(
    root, rest[0], THINKTANK_OWNERSHIP_APPROVER_KEY, THINKTANK_OWNERSHIP_APPROVER_SHA256,
  )));
} else if (op === 'bind') {
  const pos = [];
  const opts = {};
  for (let i = 0; i < rest.length; i++) {
    if (rest[i] === '--goal' && rest[i + 1]) opts.goalId = rest[++i];
    else if (rest[i] === '--agent' && rest[i + 1]) opts.agent = rest[++i];
    else if (rest[i] === '--parent' && rest[i + 1]) opts.parentSessionId = rest[++i];
    else pos.push(rest[i]);
  }
  if (pos.length !== 2) throw new Error('usage: admin.mjs ROOT bind SESSION TASK [--goal GOAL] [--agent AGENT] [--parent PARENT]');
  console.log(JSON.stringify(l.bind(pos[0], pos[1], opts)));
} else if (op === 'approve' && rest.length === 3) {
  console.log(JSON.stringify(l.approve(rest[0], Number(rest[1]), rest[2])));
} else if (op === 'progress' && rest.length === 2) {
  console.log(JSON.stringify(l.progress(rest[0], rest[1])));
} else if (op === 'status' && rest.length <= 1) {
  console.log(JSON.stringify(l.status(rest[0] ?? null), null, 2));
} else if (op === 'dispatch-status' && rest.length <= 1) {
  console.log(JSON.stringify(rest[0] ? d.get(rest[0]) : d.list(), null, 2));
} else if (op === 'dispatch-reconcile' && [2, 3].includes(rest.length)) {
  const [dispatchId, nextState, reason = 'operator_reconciled'] = rest;
  if (!['COMPLETED', 'DISPATCH_FAILED', 'RUNNING'].includes(nextState)) {
    throw new Error('dispatch-reconcile target state must be COMPLETED, DISPATCH_FAILED, or RUNNING');
  }
  console.log(JSON.stringify(d.transition(dispatchId, nextState, {reason}), null, 2));
} else if (op === 'dispatch-close-stale' && [1, 2].includes(rest.length)) {
  const [nextState, reason = 'operator_closed_stale_dispatches'] = rest;
  if (!['COMPLETED', 'DISPATCH_FAILED'].includes(nextState)) {
    throw new Error('dispatch-close-stale target state must be COMPLETED or DISPATCH_FAILED');
  }
  const updated = [];
  for (const row of d.list()) {
    if (['DISPATCHING', 'DISPATCHED', 'RUNNING', 'DISPATCH_UNKNOWN'].includes(row.state)) {
      updated.push(d.transition(row.dispatch_id, nextState, {reason}));
    }
  }
  console.log(JSON.stringify({closed: updated.length, dispatches: updated}, null, 2));
} else {
  throw new Error(USAGE);
}
