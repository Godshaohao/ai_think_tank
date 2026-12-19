// Task identity is supplied by a trusted operator, never inferred from model arguments.
import {readFileSync,writeFileSync,renameSync,mkdirSync,rmdirSync,lstatSync} from 'node:fs';
import {join} from 'node:path';
import {randomUUID} from 'node:crypto';
export function classifyCommand(tool,args){
 if(!['shell','bash'].includes(tool))return 'direct';
 const s=args?.command??'';
 return /<<|write_text|write_bytes|base64|\b(?:echo|printf|tee)\b|(?:^|\s)python\S*\s+-c/.test(s)?'possible_inline_write':'unknown_or_execution';
}
export function ledger(dir,policy={review_after:2,stop_after:3}){
 const file=join(dir,'task-guard.json'),lock=join(dir,'task-guard.lock');
 function transaction(fn){
  mkdirSync(lock,{mode:0o700}); // fail closed on contention/crash; never silently reset
  try{
   let s;try{const st=lstatSync(file);if(!st.isFile()||st.isSymbolicLink()||st.uid!==process.getuid()||(st.mode&0o077))throw Error('unsafe ledger');s=JSON.parse(readFileSync(file,'utf8'));}catch(e){if(e.code!=='ENOENT')throw e;s={version:1,tasks:{},sessions:{}};}
   if(s.version!==1||!s.tasks||!s.sessions)throw Error('invalid ledger');
   const r=fn(s),tmp=file+'.'+randomUUID();writeFileSync(tmp,JSON.stringify(s),{flag:'wx',mode:0o600});renameSync(tmp,file);return r;
  }finally{rmdirSync(lock);}
 }
 const key=x=>{if(typeof x!=='string'||!/^[A-Za-z0-9_-]{1,128}$/.test(x)||['__proto__','constructor','prototype'].includes(x))throw Error('invalid identity');return x;};
 return {
  bind(session,task){session=key(session);task=key(task);return transaction(s=>{if(Object.hasOwn(s.sessions,session)&&s.sessions[session]!==task)throw Error('session already bound');s.sessions[session]=task;if(!Object.hasOwn(s.tasks,task))s.tasks[task]={plan:1,rejections:0,attempts:0,bytes:0,totalRejections:0,started:Date.now(),progress:0};});},
  approve(task,plan,evidence){task=key(task);if(typeof evidence!=='string'||!evidence.trim())throw Error('approval evidence required');return transaction(s=>{const t=s.tasks[task];if(!t||plan!==t.plan+1)throw Error('invalid plan version');t.plan=plan;t.rejections=0;t.approval=evidence.slice(0,512);});},
  progress(task,evidence){task=key(task);if(typeof evidence!=='string'||!evidence.trim())throw Error('verification evidence required');return transaction(s=>{const t=s.tasks[task];if(!t)throw Error('unknown task');t.progress++;t.lastEvidence=evidence.slice(0,512);});},
  check(session,r,{enforce=false}={}){return transaction(s=>{const task=typeof session==='string'&&Object.hasOwn(s.sessions,session)?s.sessions[session]:null;if(!task)return {action:'UNBOUND',blocked:enforce,task:null};const t=s.tasks[task];t.attempts++;t.bytes+=r.bytes;const paused=t.rejections>=policy.stop_after;if(!r.allowed){t.rejections++;t.totalRejections++;}const action=t.rejections>=policy.stop_after?'REPLAN_REQUIRED':t.rejections>=policy.review_after?'REVIEW_REQUIRED':!r.allowed?'SPLIT_REQUIRED':'CONTINUE';return {task,plan:t.plan,rejections:t.rejections,totalRejections:t.totalRejections,attempts:t.attempts,generatedArgumentBytes:t.bytes,elapsedMs:Date.now()-t.started,progress:t.progress,action,blocked:enforce&&(paused||!r.allowed||action==='REPLAN_REQUIRED')};});}
 };
}
