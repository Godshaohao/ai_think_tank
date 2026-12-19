import {readFileSync,mkdirSync,lstatSync,writeFileSync,realpathSync} from 'node:fs';
import {join,resolve,relative} from 'node:path';
import {randomUUID} from 'node:crypto';
import {assess,policy as generationPolicy} from './generation.mjs';
import {classify,policy as contextPolicy,usage} from './context.mjs';
import {decide} from './retry.mjs';
import {ledger,classifyCommand,TaskGuardStateError} from './task-guard.mjs';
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
export async function setupRuntime(ctx,{
 mode=process.env.THINKTANK_RUNTIME_MODE??'disabled',
 taskMode=process.env.THINKTANK_TASK_GUARD_MODE??'disabled',
 unboundPolicy=process.env.THINKTANK_TASK_UNBOUND_POLICY,
 report=x=>console.error('[thinktank-v2]',JSON.stringify(x)),
 config=base, quota=64*1024*1024, writeEvidence=writeFileSync,
}={}){
 if(mode==='disabled')return;
 if(!['observe','enforce'].includes(mode))throw Error('invalid runtime mode');
 if(!ctx.app?.version?.startsWith('2.5.'))throw Error('unverified host version');
 const overflowPolicy=config.output_overflow_policy??'truncate_without_evidence';
 if(!['truncate_without_evidence','passthrough'].includes(overflowPolicy))throw Error('invalid output overflow policy');
 if(!Number.isSafeInteger(quota)||quota<0)throw Error('invalid evidence quota');
 const gp=generationPolicy(config.generation),cp=contextPolicy(config.context);
 if(!['disabled','observe','enforce'].includes(taskMode))throw Error('invalid task guard mode');
 if(taskMode==='enforce'&&mode!=='enforce')throw Error('task enforcement requires runtime enforcement');
 const taskPolicy={...(config.task_guard??{}),...(unboundPolicy?{unbound_policy:unboundPolicy}:{})};
 const workspaceRoot=realpathSync(ctx.location.directory);
 const dir=mode==='enforce'||taskMode!=='disabled'?privateDir(workspaceRoot):null;
 const tasks=taskMode==='disabled'?null:ledger(dir,taskPolicy);
 const registrations=[],abort=new AbortController(),seen=new Set(),failures=new Map();
 let streamHealthy=true,stored=0;
 const emit=x=>report(x);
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
 await hook(ctx.session,'model.request',e=>emit({kind:'model_request',session:e.sessionID,requestKind:e.kind}));
 await hook(ctx.session,'retry',e=>{const r=e.decision?.retry===true&&Number.isInteger(e.attempt)&&e.attempt>config.retry.max_retries+1?{action:'STOP',decision:{retry:false}}:decide(e);emit({kind:'retry',session:e.sessionID,attempt:e.attempt,action:r.action});if(mode==='enforce'&&r.decision)e.decision=r.decision;});
 const types=['session.step.ended','session.step.failed','session.execution.started','session.execution.succeeded','session.execution.failed','session.execution.interrupted','session.created','session.deleted','session.compaction.ended','session.compaction.failed','session.usage.updated'];
 const stream=ctx.event.subscribe({types,signal:abort.signal});
 void(async()=>{try{for await(const e of stream){if(abort.signal.aborted)break;if(typeof e.id!=='string'||seen.has(e.id))continue;seen.add(e.id);if(seen.size>100000){streamHealthy=false;emit({kind:'event_capacity_exceeded'});break;}const d=e.data??{},session=d.sessionID??d.info?.id;if(typeof session!=='string'){emit({kind:'event_schema_unknown',type:e.type,keys:Object.keys(d)});continue;}emit({kind:'host_event',type:e.type,session,id:e.id});if(e.type==='session.created'&&tasks){try{const reg=tasks.registerSession(session,{parentID:d.parentID??d.info?.parentID??null,agent:d.agent??d.info?.agent??'unknown',goalID:d.goalID??null,eventID:e.id});emit({kind:'task_session_registered',...reg});}catch(err){emit({kind:'task_guard_error',code:'STATE_UNAVAILABLE',message:err?.message??String(err),session});}}if(e.type==='session.step.ended'){const n=usage(d.tokens,cp.usageMode);emit({kind:'context',session,input:n,usageMode:cp.usageMode,action:classify(n,d.agent,cp)});failures.set(session,0);}if(e.type==='session.step.failed'&&d.error?.type==='provider.transport'){const n=(failures.get(session)??0)+1;failures.set(session,n);emit({kind:'failure',code:'PROVIDER_TRANSPORT_ERROR',session,count:n,action:n>=config.failure.stop_after?'STOP_REVIEW':n>=config.failure.review_after?'CHANGE_STRATEGY':'CHECK_STATE'});}if(e.type==='session.deleted')failures.delete(session);}}catch{if(!abort.signal.aborted)emit({kind:'event_stream_failed'});}finally{streamHealthy=false;}})();
 emit({kind:'loaded',mode,taskMode,unboundPolicy:tasks?.policy.unbound_policy??'disabled',version:ctx.app.version});return cleanup;
 }catch(e){await cleanup();throw e;}
}
