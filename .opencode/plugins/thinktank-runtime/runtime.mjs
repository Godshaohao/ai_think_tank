import {readFileSync,mkdirSync,lstatSync,writeFileSync,realpathSync} from 'node:fs';
import {join,resolve,relative} from 'node:path';
import {randomUUID} from 'node:crypto';
import {assess,policy as generationPolicy} from './generation.mjs';
import {classify,policy as contextPolicy,usage} from './context.mjs';
import {decide,normalizeRetryPolicy} from './retry.mjs';
import {ledger,TaskGuardStateError} from './task-guard.mjs';
import {appendRuntimeEvent,dispatchLedger,evaluateLayeredRecovery} from './dispatch.mjs';
const base=JSON.parse(readFileSync(new URL('./policy.json',import.meta.url),'utf8'));
const bytes=s=>Buffer.byteLength(s,'utf8');
export function preview(s,limit,ref,{saved=true}={}){
 const b=Buffer.from(s), marker=saved
  ? `\n[omitted; evidence ${ref}]\n`
  : `\n[omitted; evidence_not_saved: ${ref}]\n`;
 const n=Math.floor((limit-bytes(marker)-8)/2);
 if(n<1)throw Error('preview budget too small');
 return b.subarray(0,n).toString('utf8')+marker+b.subarray(-n).toString('utf8');
}
export function privateDir(root){let p=realpathSync(root);for(const part of ['.thinktank','runtime-v2']){p=join(p,part);try{mkdirSync(p,{mode:0o700})}catch(e){if(e.code!=='EEXIST')throw e;}const st=lstatSync(p);if(!st.isDirectory()||st.isSymbolicLink()||st.uid!==process.getuid()||(st.mode&0o077))throw Error('runtime directory must be private and owned');}return p;}
function targetsProtectedState(tool,input,root,dir){
 if(!dir||!['write','edit','apply_patch'].includes(tool))return false;
 const candidates=[];
 for(const k of ['path','filePath','file_path','target']){if(typeof input?.[k]==='string')candidates.push(input[k]);}
 if(tool==='apply_patch'&&typeof input?.patchText==='string'){
  for(const m of input.patchText.matchAll(/^\*\*\* (?:Update|Add|Delete) File: (.+)$/gm))candidates.push(m[1].trim());
 }
 for(const c of candidates){
  const full=resolve(root,c);const rel=relative(dir,full);
  if(rel===''||(!rel.startsWith('..')&&!rel.startsWith('/')))return true;
 }
 return false;
}
function formatTaskError(t,r){
 const payload=JSON.stringify({...t,actual_bytes:r.bytes,limit:r.limit,tool:r.tool});
 if(t.code==='UNBOUND')return `ThinkTank UNBOUND ${payload}: session is not bound (unbound_policy=${t.unbound_policy}); pre-bind via admin.mjs bind or switch unbound_policy to auto_session.`;
 if(t.code==='SPLIT_REQUIRED')return `ThinkTank SPLIT_REQUIRED ${payload}: arguments exceed budget (1st rejection); split into smaller logical units and do not repeat identical arguments.`;
 if(t.code==='REVIEW_REQUIRED')return `ThinkTank REVIEW_REQUIRED ${payload}: repeated policy rejection (${t.rejections}); review strategy and split by logical unit before retrying.`;
 if(t.code==='REPLAN_REQUIRED')return `ThinkTank REPLAN_REQUIRED ${payload}: task writes paused after repeated rejections; read-only diagnostics remain allowed; obtain trusted Chief replan and admin.mjs approve to resume.`;
 return `ThinkTank POLICY_REJECTION ${payload}`;
}
const PERSISTED_KINDS=new Set([
 'loaded','retry','failure','session_recovery_triggered','recovery_evidence',
 'dispatch_intent','dispatch_state','dispatch_reconcile','host_event',
 'task_session_registered','task_generation','task_guard_error','task_guard_protection',
 'context','quota_exceeded','output_preservation_failed','event_stream_failed',
]);
export async function setupRuntime(ctx,{
 mode=process.env.THINKTANK_RUNTIME_MODE??'disabled',
 taskMode=process.env.THINKTANK_TASK_GUARD_MODE??'disabled',
 unboundPolicy=process.env.THINKTANK_TASK_UNBOUND_POLICY,
 report=x=>console.error('[thinktank-v2]',JSON.stringify(x)),
 config=base, quota=64*1024*1024, writeEvidence=writeFileSync,
 persistEvents=true, random=Math.random, now=Date.now,
 onSessionRecovery=null,
}={}){
 if(mode==='disabled')return;
 if(!['observe','enforce'].includes(mode))throw Error('invalid runtime mode');
 if(!ctx.app?.version?.startsWith('2.5.'))throw Error('unverified host version');
 const overflowPolicy=config.output_overflow_policy??'truncate_without_evidence';
 if(!['truncate_without_evidence','passthrough'].includes(overflowPolicy))throw Error('invalid output overflow policy');
 if(!Number.isSafeInteger(quota)||quota<0)throw Error('invalid evidence quota');
 const gp=generationPolicy(config.generation),cp=contextPolicy(config.context),rp=normalizeRetryPolicy(config.retry);
 if(!['disabled','observe','enforce'].includes(taskMode))throw Error('invalid task guard mode');
 if(taskMode==='enforce'&&mode!=='enforce')throw Error('task enforcement requires runtime enforcement');
 const taskPolicy={...(config.task_guard??{}),...(unboundPolicy?{unbound_policy:unboundPolicy}:{})};
 const recoveryPolicy={...(config.recovery??{})};
 const workspaceRoot=realpathSync(ctx.location.directory);
 const dir=mode==='enforce'||taskMode!=='disabled'||persistEvents?privateDir(workspaceRoot):null;
 const tasks=taskMode==='disabled'?null:ledger(dir,taskPolicy);
 const dispatches=dir?dispatchLedger(dir):null;
 const registrations=[],abort=new AbortController(),seen=new Set(),failures=new Map();
 const requestAttempts=new Map(),recoveryCounts=new Map(),inflightDispatches=new Map();
 let streamHealthy=true,stored=0;
 const emit=x=>{
  report(x);
  if(persistEvents&&dir&&PERSISTED_KINDS.has(x?.kind)){
   try{appendRuntimeEvent(dir,x);}catch{ /* never crash hook on audit log write failure */ }
  }
 };
 const hook=async(domain,name,fn)=>{const r=await domain.hook(name,fn);registrations.push(r);};
 const cleanup=async()=>{abort.abort();for(const r of registrations.reverse())await r.dispose();};
 try{
 await hook(ctx.tool,'execute.before',e=>{
  if(targetsProtectedState(e.tool,e.input,workspaceRoot,dir)){
   const detail={code:'PROTECTED_STATE_WRITE',tool:e.tool,session:e.sessionID??null};
   emit({kind:'task_guard_protection',...detail});
   if(mode==='enforce')throw Error(`ThinkTank POLICY_REJECTION ${JSON.stringify(detail)}: direct modification of runtime-v2 state/ledger is prohibited; use trusted admin.mjs.`);
   return;
  }
  // Track delegation intent for subagent/task launches before execution (prevents duplicate Builders)
  if(dispatches&&['subagent','task'].includes(e.tool)){
   const dispatchId=e.input?.dispatch_id??e.callID??`disp_${randomUUID().slice(0,8)}`;
   const targetAgent=e.input?.agent??e.input?.subagent_type??'builder';
   const taskId=e.input?.task_id??`${targetAgent}_${dispatchId}`;
   const parentSessionId=e.sessionID??'unknown_parent';
   const existing=dispatches.get(dispatchId);
   if(existing&&existing.state!=='DISPATCH_FAILED'){
    const detail={code:'DUPLICATE_DISPATCH_BLOCKED',dispatchId,state:existing.state,childSessionId:existing.child_session_id};
    emit({kind:'dispatch_reconcile',...detail});
    if(mode==='enforce')throw Error(`ThinkTank DUPLICATE_DISPATCH_BLOCKED ${JSON.stringify(detail)}: reconcile real child session state before re-dispatching.`);
   }else{
    try{
     if(!existing)dispatches.plan({dispatchId,goalId:e.input?.goal_id??null,taskId,parentSessionId,agent:targetAgent});
     dispatches.transition(dispatchId,'DISPATCHING');
     inflightDispatches.set(e.callID??e.input?.dispatch_id??`${parentSessionId}:latest`,dispatchId);
    }catch(err){
     emit({kind:'dispatch_reconcile',dispatchId,outcome:'PLAN_OR_TRANSITION_ERROR',reason:err?.message??String(err)});
    }
   }
  }
  const r=assess(e.tool,e.input,gp);if(!r)return;emit({kind:'generation',...r});
  if(tasks){
   let t;
   try{
    t=tasks.check(e.sessionID,r,{enforce:taskMode==='enforce',tool:e.tool,args:e.input,agent:e.agent});
   }catch(err){
    const code=err instanceof TaskGuardStateError?err.code:'STATE_UNAVAILABLE';
    const detail={code,reason:err?.detail?.reason??'state_error',message:err?.message??String(err),session:e.sessionID??null,tool:e.tool};
    emit({kind:'task_guard_error',...detail});
    if(taskMode==='enforce')throw Error(`ThinkTank STATE_UNAVAILABLE ${JSON.stringify(detail)}: inspect runtime-v2 ledger/lock before continuing.`);
    return;
   }
   emit({kind:'task_generation',...t});
   if(t.blocked)throw Error(formatTaskError(t,r));
  }
  if(mode==='enforce'&&!r.allowed)throw Error(`ThinkTank SPLIT_REQUIRED ${JSON.stringify({code:'SPLIT_REQUIRED',tool:r.tool,actual_bytes:r.bytes,limit:r.limit})}: split operation by logical unit; do not repeat identical arguments.`);
 });
 await hook(ctx.tool,'execute.after',e=>{
  if(dispatches&&['subagent','task'].includes(e.tool)){
   const parentSessionId=e.sessionID??'unknown_parent';
   const key=e.callID??e.input?.dispatch_id??`${parentSessionId}:latest`;
   const dispatchId=inflightDispatches.get(key)??e.input?.dispatch_id??null;
   if(dispatchId){
    inflightDispatches.delete(key);
    const childId=e.result?.metadata?.sessionID??e.result?.metadata?.sessionId??e.result?.sessionID??null;
    try{
     if(e.status==='completed'&&childId)dispatches.transition(dispatchId,'DISPATCHED',{childSessionId:childId});
     else if(e.status==='failed')dispatches.transition(dispatchId,'DISPATCH_UNKNOWN',{error:e.error?.message??'tool_failed_unknown_child'});
     else dispatches.transition(dispatchId,'DISPATCH_UNKNOWN',{reason:'missing_child_session_id'});
    }catch{ /* already reconciled */ }
   }
  }
  if(e.status!=='completed'||!Object.hasOwn(config.output,e.tool))return;
  const limit=config.output[e.tool], c=e.result?.content;
  const texts=typeof c==='string'?[c]:Array.isArray(c)
   &&c.every(x=>x?.type==='text'&&typeof x.text==='string')?c.map(x=>x.text):null;
  if(!texts){emit({kind:'output_unsupported',tool:e.tool});return;}
  const s=texts.join('\n'), size=bytes(s);
  if(size<=limit)return;
  emit({kind:'output_oversize',tool:e.tool,bytes:size,limit});
  if(mode!=='enforce')return;
  const raw=JSON.stringify(c), rawSize=bytes(raw);
  let ref, missingEvidence;
  if(stored+rawSize>quota){
   missingEvidence='quota_exceeded';
   emit({kind:'quota_exceeded',tool:e.tool});
  }else{
   ref=join(dir,randomUUID()+'.json');
   try{
    writeEvidence(ref,raw,{flag:'wx',mode:0o600});
    stored+=rawSize;
   }catch{
    missingEvidence='write_failed';
    emit({kind:'output_preservation_failed',tool:e.tool,reason:missingEvidence});
   }
  }
  if(missingEvidence&&overflowPolicy==='passthrough')return;
  const clipped=preview(s,limit,missingEvidence??ref,{saved:!missingEvidence});
  if(bytes(clipped)>limit)throw Error('preview exceeds limit');
  e.result={...e.result,content:typeof c==='string'?clipped:[{type:'text',text:clipped}]};
 });
 await hook(ctx.session,'context',e=>{emit({kind:'context_preflight',session:e.sessionID,agent:e.agent,serializedBytes:bytes(JSON.stringify([e.system,e.messages,e.tools])),unit:'bytes_not_tokens'});if(mode==='enforce'&&streamHealthy)e.system.push({type:'text',text:'Use bounded logical write units; delegate substantial implementation to Builder; read only relevant evidence. Do not repeat identical failed operations.'});});
 await hook(ctx.session,'compaction',e=>emit({kind:'compaction_request',session:e.sessionID}));
 await hook(ctx.session,'prompt',e=>emit({kind:'prompt_admission',session:e.sessionID}));
 await hook(ctx.session,'model.request',e=>{
  const sid=e.sessionID??'unknown';
  const count=(requestAttempts.get(sid)??0)+1;
  requestAttempts.set(sid,count);
  emit({kind:'model_request',session:sid,requestKind:e.kind,actualAttempts:count});
 });
 await hook(ctx.session,'retry',async e=>{
  const sid=e.sessionID??'unknown';
  const observed=requestAttempts.get(sid)??0;
  const r=decide(e,rp,{random,now,actualAttempts:observed||null});
  emit({
   kind:'retry',
   session:sid,
   attempt:e.attempt,
   actualAttempts:r.actualAttempts??observed,
   action:r.action,
   reason:r.reason,
   category:r.category??null,
   delay:r.decision?.delay??null,
   retryAfterMs:r.retryAfterMs??null,
   retryExhausted:Boolean(r.retryExhausted),
   nextLayer:r.nextLayer??null,
  });
  if(mode==='enforce'&&r.decision)e.decision=r.decision;
  if(r.retryExhausted){
   const used=recoveryCounts.get(sid)??0;
   const gate=evaluateLayeredRecovery({
    layer:'SESSION_RECOVERY',
    recoveriesUsed:used,
    elapsedMs:e.elapsedMs??0,
    recordedInput:e.recordedInput??0,
    maxRecordedInput:e.maxRecordedInput??Infinity,
    progressedSinceLastRecovery:e.progressedSinceLastRecovery??true,
    policy:recoveryPolicy,
   });
   emit({kind:'session_recovery_triggered',session:sid,category:r.category,actualAttempts:r.actualAttempts??observed,...gate});
   if(gate.allowed&&typeof onSessionRecovery==='function'){
    recoveryCounts.set(sid,used+1);
    await onSessionRecovery({session:sid,reason:r.reason,category:r.category,recoveryIndex:used+1});
   }
  }
 });
 const types=['session.step.ended','session.step.failed','session.execution.started','session.execution.succeeded','session.execution.failed','session.execution.interrupted','session.created','session.deleted','session.compaction.ended','session.compaction.failed','session.usage.updated'];
 const stream=ctx.event.subscribe({types,signal:abort.signal});
 void(async()=>{try{for await(const e of stream){if(abort.signal.aborted)break;if(typeof e.id!=='string'||seen.has(e.id))continue;seen.add(e.id);if(seen.size>100000){streamHealthy=false;emit({kind:'event_capacity_exceeded'});break;}const d=e.data??{},session=d.sessionID??d.info?.id;if(typeof session!=='string'){emit({kind:'event_schema_unknown',type:e.type,keys:Object.keys(d)});continue;}emit({kind:'host_event',type:e.type,session,id:e.id});if(e.type==='session.created'&&tasks){try{const reg=tasks.registerSession(session,{parentID:d.parentID??d.info?.parentID??null,agent:d.agent??d.info?.agent??'unknown',goalID:d.goalID??null,eventID:e.id});emit({kind:'task_session_registered',...reg});}catch(err){emit({kind:'task_guard_error',code:'STATE_UNAVAILABLE',message:err?.message??String(err),session});}}if(e.type==='session.step.ended'){const n=usage(d.tokens,cp.usageMode);emit({kind:'context',session,input:n,usageMode:cp.usageMode,action:classify(n,d.agent,cp)});failures.set(session,0);requestAttempts.set(session,0);}if(e.type==='session.step.failed'&&d.error?.type==='provider.transport'){const n=(failures.get(session)??0)+1;failures.set(session,n);emit({kind:'failure',code:'PROVIDER_TRANSPORT_ERROR',session,count:n,action:n>=config.failure.stop_after?'STOP_REVIEW':n>=config.failure.review_after?'CHANGE_STRATEGY':'CHECK_STATE'});}if(e.type==='session.deleted'){failures.delete(session);requestAttempts.delete(session);recoveryCounts.delete(session);}}}catch{if(!abort.signal.aborted)emit({kind:'event_stream_failed'});}finally{streamHealthy=false;}})();
 emit({kind:'loaded',mode,taskMode,unboundPolicy:tasks?.policy.unbound_policy??'disabled',maxRetries:rp.max_retries,version:ctx.app.version});return cleanup;
 }catch(e){await cleanup();throw e;}
}
