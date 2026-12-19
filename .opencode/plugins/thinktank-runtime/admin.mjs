import {readFileSync} from 'node:fs';
import {ledger} from './task-guard.mjs';
import {privateDir} from './runtime.mjs';

const policy = JSON.parse(readFileSync(new URL('./policy.json', import.meta.url), 'utf8')).task_guard;
const [root, op, ...rest] = process.argv.slice(2);
if (!root || !op) {
  throw new Error('usage: admin.mjs ROOT bind SESSION TASK [--goal GOAL] [--agent AGENT] [--parent PARENT] | approve TASK PLAN EVIDENCE | progress TASK EVIDENCE | status [TASK] | declare-owner TASK PARENT ROLE PLAN DISPATCH [GOAL [BUDGET_JSON]] | transfer-owner RECEIPT');
}

const l = ledger(privateDir(root), policy);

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
} else {
  throw new Error('usage: admin.mjs ROOT bind SESSION TASK [--goal GOAL] [--agent AGENT] [--parent PARENT] | approve TASK PLAN EVIDENCE | progress TASK EVIDENCE | status [TASK] | declare-owner TASK PARENT ROLE PLAN DISPATCH [GOAL [BUDGET_JSON]] | transfer-owner RECEIPT');
}
