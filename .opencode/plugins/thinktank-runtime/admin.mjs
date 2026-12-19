import {ledger} from './task-guard.mjs';
import {privateDir} from './runtime.mjs';
const [root,op,...args]=process.argv.slice(2);const l=ledger(privateDir(root));
if(op==='bind'&&args.length===2)l.bind(...args);
else if(op==='approve'&&args.length===3)l.approve(args[0],Number(args[1]),args[2]);
else if(op==='progress'&&args.length===2)l.progress(...args);
else throw Error('usage: admin.mjs ROOT bind SESSION TASK | approve TASK PLAN EVIDENCE | progress TASK EVIDENCE');
