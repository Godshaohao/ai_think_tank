import {readFileSync,mkdirSync,lstatSync,writeFileSync,realpathSync} from 'node:fs';
import {join,resolve,relative,isAbsolute,dirname,basename} from 'node:path';
import {fileURLToPath} from 'node:url';
import {createHash,randomUUID} from 'node:crypto';
import {assess,policy as generationPolicy} from './generation.mjs';
import {classify,policy as contextPolicy,usage} from './context.mjs';
import {decide,normalizeRetryPolicy} from './retry.mjs';
import {normalizeModelProfiles,extractModelIdentity,resolveModelProfile,effectiveGenerationPolicy} from './model-profile.mjs';
import {ledger,TaskGuardStateError} from './task-guard.mjs';
import {appendRuntimeEvent,dispatchLedger} from './dispatch.mjs';
import {createRecoveryExecutor} from './recovery-executor.mjs';
import {createCoordClient,resolveGitWorktreeIdLocal} from './coord-client.mjs';
import {createIdentityResolver,parseExtraAgents} from './identity-resolver.mjs';
import {buildStaticEnvironmentSnapshot,renderEnvironmentContextPrompt,resolveCapabilityRoute} from './environment-context.mjs';
import {createExplorationController} from './exploration-control.mjs';
import {extractRawToolResultText,prevalidateDecisionProposal} from './proposal-capture.mjs';
import {assessCodeModeCall,normalizeCodeModePolicy} from './code-mode.mjs';
import {assessMonitorMode,assessSharedWorktreeConflict} from './ownership.mjs';
import {loadAdapterConfig,setupTransportAdapter} from './transport/adapter.mjs';
import {isWasmLoaded,getActiveWasmHandles} from './transport/codecs/dsml-transcoder.mjs';
const HARNESS_PLUGIN_DIR=dirname(fileURLToPath(import.meta.url));
const base=JSON.parse(readFileSync(new URL('./policy.json',import.meta.url),'utf8'));
const bytes=s=>Buffer.byteLength(s,'utf8');
const MAX_SEEN_EVENTS=50000;
function makeMarker(ref,saved){
 return saved?`\n[omitted; evidence ${ref}]\n`:`\n[omitted; evidence_not_saved: ${ref}]\n`;
}
export function preview(s,limit,ref,{saved=true}={}){
 const b=Buffer.from(s);
 // If full ref path is too long for limit, degrade gracefully to basename / short label so preview never crashes execute.after.
 let marker=makeMarker(ref,saved);
 if(Math.floor((limit-bytes(marker)-8)/2)<1){
  const shortRef=saved?basename(String(ref)):String(ref).slice(0,32);
  marker=makeMarker(shortRef,saved);
  if(Math.floor((limit-bytes(marker)-8)/2)<1)marker=saved?'\n[omitted]\n':'\n[omitted; unsaved]\n';
 }
 const n=Math.floor((limit-bytes(marker)-8)/2);
 if(n<1)throw Error('preview budget too small');
 return b.subarray(0,n).toString('utf8')+marker+b.subarray(-n).toString('utf8');
}
export function ensurePrivateSubpath(baseRoot, parts){
 let p=realpathSync(baseRoot);
 for(const part of parts){
  if(!part||part==='.'||part==='..'||part.includes('/')||part.includes('\\'))throw Error('invalid runtime state path segment');
  p=join(p,part);
  try{mkdirSync(p,{mode:0o700});}catch(e){if(e.code!=='EEXIST')throw e;}
  const st=lstatSync(p);
  if(!st.isDirectory()||st.isSymbolicLink()||st.uid!==process.getuid()||(st.mode&0o077))throw Error('runtime directory must be private and owned');
 }
 return p;
}
export function resolveRuntimeStatePath(root,{stateHome=process.env.TT_STATE_HOME,projectId=null,worktreeId=null}={}){
 if(stateHome&&typeof stateHome==='string'&&stateHome.trim()){
  const base=stateHome.trim();
  if(!isAbsolute(base))throw Error(`TT_STATE_HOME must be an absolute canonical path (got: ${base})`);
  let st;
  try{st=lstatSync(base);}catch(err){
   if(err?.code==='ENOENT'){
    throw Error(`TT_STATE_HOME must be a private owned directory (path does not exist: ${base}; run mkdir -m 700 "${base}" or tt setup --apply)`);
   }
   throw err;
  }
  if(!st.isDirectory()||st.isSymbolicLink()||st.uid!==process.getuid()||(st.mode&0o077)){
   const oct=`0${(st.mode&0o777).toString(8).padStart(3,'0')}`;
   const why=st.isSymbolicLink()?'symlink':!st.isDirectory()?'not_directory':st.uid!==process.getuid()?`uid=${st.uid}`:`mode=${oct}`;
   throw Error(`TT_STATE_HOME must be a private owned directory (path=${base}, ${why}; fix with: chmod 700 "${base}")`);
  }
  const wsHash=createHash('sha256').update(realpathSync(root)).digest('hex').slice(0,16);
  const pid=(projectId&&/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$/.test(projectId))?projectId:`ws-${wsHash}`;
  const wid=(worktreeId&&/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$/.test(worktreeId))?worktreeId:`wt-${wsHash}`;
  return ensurePrivateSubpath(base,['projects',pid,'worktrees',wid]);
 }
 return ensurePrivateSubpath(root,['.thinktank','runtime-v2']);
}
export function privateDir(root,opts){return resolveRuntimeStatePath(root,opts);}
function resolveRealPath(target){
 // Resolve symlinks even when the leaf file does not exist yet by walking up to the nearest existing ancestor.
 const tail=[];
 let cur=target;
 while(true){
  try{return tail.length?join(realpathSync(cur),...tail.reverse()):realpathSync(cur);}catch(e){
   if(e.code!=='ENOENT'&&e.code!=='ENOTDIR')return target;
   const parent=dirname(cur);
   if(parent===cur)return target;
   tail.push(basename(cur));
   cur=parent;
  }
 }
}
function targetsProtectedState(tool,input,root,dir){
 if(!dir||!['write','edit','apply_patch'].includes(tool))return false;
 const candidates=[];
 for(const k of ['path','filePath','file_path','target']){if(typeof input?.[k]==='string')candidates.push(input[k]);}
 if(tool==='apply_patch'&&typeof input?.patchText==='string'){
  for(const m of input.patchText.matchAll(/^\*\*\* (?:(?:Update|Add|Delete) File|Move to): (.+)$/gm))candidates.push(m[1].trim());
 }
 const protectedPaths=[dir,resolveRealPath(join(root,'.thinktank','goal-runtime'))];
 for(const c of candidates){
  const lexical=resolve(root,c);
  const real=resolveRealPath(lexical);
  for(const checkPath of [lexical,real]){
   for(const protectedPath of protectedPaths){
    const rel=relative(protectedPath,checkPath);
    if(rel===''||(!isAbsolute(rel)&&rel!=='..'&&!rel.startsWith('../')))return true;
   }
  }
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
 'loaded','retry','failure','session_recovery_triggered','recovery_decision','recovery_evidence','protocol_recovery',
 'dispatch_intent','dispatch_state','dispatch_reconcile','host_event',
 'task_session_registered','task_generation','task_guard_error','task_guard_protection','task_ownership','monitor_guard','worktree_conflict',
 'context','coord_context_pack','compaction_request','code_mode_guard','quota_exceeded','output_preservation_failed','event_stream_failed',
 'review_evaluated','coord_task_claim','identity_resolved','identity_conflict',
 'capability_route_resolved','decision_proposal_captured','dispatch_sync_result',
 'decision_activation_requested','decision_activation_result','builder_admission','decision_superseded',
]);
export async function setupRuntime(ctx,{
 mode=process.env.THINKTANK_RUNTIME_MODE??'disabled',
 taskMode=process.env.THINKTANK_TASK_GUARD_MODE??'disabled',
 unboundPolicy=process.env.THINKTANK_TASK_UNBOUND_POLICY,
 strictOrchestration=/^(?:1|true)$/i.test(String(process.env.THINKTANK_STRICT_ORCHESTRATION??'')),
 ownershipMode=process.env.THINKTANK_OWNERSHIP_MODE??null,
 dispatchGuardMode=process.env.THINKTANK_DISPATCH_GUARD_MODE??null,
 recoveryMode=process.env.THINKTANK_RECOVERY_MODE??null,
 chiefMode=process.env.THINKTANK_CHIEF_MODE??'execution',
 reviewMode=process.env.THINKTANK_REVIEW_MODE??'observe',
 reviewBridgeManifest=process.env.THINKTANK_REVIEW_BRIDGE_MANIFEST??null,
 reviewThrottleMs=30000,
 reviewActiveIntervalMinutes=null,
 report=x=>console.error('[thinktank-v2]',JSON.stringify(x)),
 config=base, quota=64*1024*1024, writeEvidence=writeFileSync,
 persistEvents=true, random=Math.random, now=Date.now,
 recoveryAdapter,
 verifiedHostVersion=process.env.THINKTANK_RUNTIME_HOST_VERSION,
 proxyActive=/^(?:1|true)$/i.test(String(process.env.THINKTANK_TOOL_STREAM_PROXY??'')),
 defaultModelProfile=process.env.THINKTANK_MODEL_PROFILE??null,
 transportEnv=process.env,
 transportOverrides={},
 hostInstanceId=ctx.app?.instanceID??ctx.instanceID??process.env.THINKTANK_HOST_INSTANCE_ID??randomUUID(),
 coordHome=process.env.TT_COORD_HOME??null,
 coordProject=process.env.TT_COORD_PROJECT??null,
 worktreeId=process.env.TT_WORKTREE_ID??null,
 coordClient=null,
 codeMode=process.env.THINKTANK_CODE_MODE??null,
 codeModeNestedHooksVerified=false,
 activeIntentsProvider=null,
 intentCacheTtlMs=200,
 requireExplicitClaim=/^(?:1|true)$/i.test(String(process.env.THINKTANK_REQUIRE_COORD_CLAIM??'')),
 autoCoordClaim=/^(?:1|true)$/i.test(String(process.env.THINKTANK_AUTO_COORD_CLAIM??'')),
 heartbeatIntervalMs=20000,
 heartbeatMinGapMs=2000,
 eventIngestThrottleMs=5000,
 extraAgents=process.env.THINKTANK_EXTRA_AGENTS??'',
 trustedMcpVerified=false,
 explorationSoftThreshold=null,
}={}) {
 const isProxyActive=Boolean(proxyActive);
 const transportCfg=loadAdapterConfig(transportEnv,{
  policyDefaults:config.transport_adapter,
  proxyActive:isProxyActive,
  ...transportOverrides,
 });
 const transportEnabled=transportCfg.enabled;
 if(mode==='disabled'&&!transportEnabled)return;
 if(mode!=='disabled'&&!['observe','enforce'].includes(mode))throw Error('invalid runtime mode');
 const strict=Boolean(strictOrchestration);
 const hostVersion=ctx.app?.version;
 const supported=hostVersion?.startsWith('2.5.')||
  (hostVersion==='2.6.4'&&(mode==='observe'||mode==='disabled'||verifiedHostVersion===hostVersion));
 if(!supported)throw Error('unverified host version');
 if(mode==='disabled'&&transportEnabled){
  const tCleanup=await setupTransportAdapter(ctx,{
   env:transportEnv,
   policyDefaults:config.transport_adapter,
   proxyActive:isProxyActive,
   report,
   now,
   ...transportOverrides,
  });
  report({kind:'loaded',mode:'disabled',transportEnabled:true,transportEngine:transportCfg.engine,
   transportStreamingMode:transportCfg.streamingMode,transportSseEndContract:transportCfg.sseEndContract,
   transportProfiles:transportCfg.profiles.map(p=>({provider:p.provider,model:p.model,mode:p.mode,codec:p.codec,engine:p.engine,streamingMode:p.streamingMode})),
   transportWasmLoaded:isWasmLoaded(),version:ctx.app.version,proxyActive:isProxyActive});
  return tCleanup;
 }
 const textStreamActive=isProxyActive||transportEnabled;
 const overflowPolicy=config.output_overflow_policy??'truncate_without_evidence';
 if(!['truncate_without_evidence','passthrough'].includes(overflowPolicy))throw Error('invalid output overflow policy');
 if(!Number.isSafeInteger(quota)||quota<0)throw Error('invalid evidence quota');
 for(const [t,lim] of Object.entries(config.output??{})){if(!Number.isSafeInteger(lim)||lim<128)throw Error('invalid output limit '+t);}
 const gp=generationPolicy(config.generation),cp=contextPolicy(config.context),rp=normalizeRetryPolicy(config.retry);
 const cmPolicy=normalizeCodeModePolicy(config.code_mode??{},codeMode);
 const mp=normalizeModelProfiles(config.model_profiles);
 const gpCache=new Map();
 const getGpForProfile=(key,prof)=>{
  if(key==='default'||!prof?.generation_override)return gp;
  if(!gpCache.has(key))gpCache.set(key,effectiveGenerationPolicy(config.generation,prof,{proxyActive:textStreamActive}));
  return gpCache.get(key);
 };
 if(!['disabled','observe','enforce'].includes(taskMode))throw Error('invalid task guard mode');
 const effOwnershipMode=ownershipMode??(strict?'enforce':'disabled');
 const effDispatchMode=dispatchGuardMode??(strict?'enforce':'disabled');
 const effRecoveryMode=recoveryMode??(strict&&mode==='enforce'?'auto':'off');
 if(!['disabled','observe','enforce'].includes(effOwnershipMode))throw Error('invalid ownership mode');
 if(!['disabled','observe','enforce'].includes(effDispatchMode))throw Error('invalid dispatch guard mode');
 if(!['off','observe','manual','auto'].includes(effRecoveryMode))throw Error('invalid recovery mode');
 if(!['execution','monitor','coordination'].includes(chiefMode))throw Error('invalid chief mode');
 const effReviewMode=reviewMode??'observe';
 if(!['off','observe','enforce'].includes(effReviewMode))throw Error('invalid review mode');
 if(strict&&taskMode==='enforce'&&mode!=='enforce')throw Error('task enforcement requires runtime enforcement');
 const taskPolicy={...(config.task_guard??{}),...(unboundPolicy?{unbound_policy:unboundPolicy}:{})};
 const recoveryPolicy={...(config.recovery??{})};
 const workspaceRoot=realpathSync(ctx.location.directory);
 const hostId=String(hostInstanceId);
 const coord=coordClient??createCoordClient({coordHome,projectId:coordProject,hostInstanceId:hostId});
 const effWorktreeId=worktreeId??(coord?.enabled&&typeof coord.resolveWorktreeId==='function'?coord.resolveWorktreeId(workspaceRoot):null)??resolveGitWorktreeIdLocal(workspaceRoot);
 const needLedger=effOwnershipMode!=='disabled'||effDispatchMode!=='disabled'||(strict&&taskMode!=='disabled')||effRecoveryMode==='auto';
 const dir=mode==='enforce'||needLedger||persistEvents?privateDir(workspaceRoot,{projectId:coordProject,worktreeId:effWorktreeId}):null;
 // Decoupled governance switches (P3): each capability runs at its own mode while preserving
 // legacy lightweight defaults when strictOrchestration=false and decoupled flags are unset.
 const ownership=(effOwnershipMode!=='disabled'||(strict&&taskMode!=='disabled'))&&dir?ledger(dir,taskPolicy):null;
 const tasks=strict&&taskMode!=='disabled'?ownership:null;
 const dispatches=effDispatchMode!=='disabled'&&dir?dispatchLedger(dir):null;
 const recovery=effRecoveryMode==='auto'&&mode==='enforce'&&ownership?createRecoveryExecutor({
  directory:dir,workspace:workspaceRoot,taskLedger:ownership,policy:recoveryPolicy,adapter:recoveryAdapter,now,
 }):null;
 const registrations=[],abort=new AbortController(),seen=new Set(),failures=new Map();
 const requestAttempts=new Map(),requestStartedAt=new Map(),sessionModels=new Map();
 const liveSessions=new Map();
 const hydratedSessions=new Set();
 const sourceNamespace=String(process.env.TT_SOURCE_NAMESPACE??'default').trim()||'default';
 const resolvedExtraAgents=parseExtraAgents(extraAgents);
 const identityResolver=createIdentityResolver({
  hostInstanceId:hostId,chiefMode,sourceNamespace,extraAgents:resolvedExtraAgents,now,
 });
 const envSnapshot=buildStaticEnvironmentSnapshot({
  workspaceRoot,hostVersion,hostInstanceId:hostId,coord,worktreeId:effWorktreeId,
  chiefMode,extraAgents:resolvedExtraAgents,harnessDir:HARNESS_PLUGIN_DIR,
 });
 const explorationController=createExplorationController({
  workspaceRoot,
  harnessDir:HARNESS_PLUGIN_DIR,
  isHarnessWorkspace:envSnapshot.is_harness_workspace,
  softThreshold:explorationSoftThreshold??config.exploration_control?.soft_threshold??3,
 });
 const pendingCoordDispatches=new Map();
 const sessionCoordClaims=new Map();
 const pendingDeProposals=new Map();
 const sessionParents=new Map();
 let cachedIntents=null,cachedIntentsAt=0,lastEventIngestAt=0;
 const fetchActiveIntents=({fresh=false}={})=>{
  const ts=now();
  // V15R-06: 200ms cache is ONLY allowed for observe/read-only views; enforce writes MUST read fresh!
  if(!fresh&&cachedIntents&&intentCacheTtlMs>0&&(ts-cachedIntentsAt)<intentCacheTtlMs)return cachedIntents;
  if(typeof activeIntentsProvider==='function'){
   try{
    const raw=activeIntentsProvider();
    if(Array.isArray(raw)){
     cachedIntents={ok:true,intents:raw};
     cachedIntentsAt=ts;
     return cachedIntents;
    }
    if(raw&&typeof raw==='object'&&'ok' in raw){
     if(raw.ok){cachedIntents=raw;cachedIntentsAt=ts;}
     return raw;
    }
    return {ok:false,intents:null,error:'invalid_intents_provider_result'};
   }catch(err){
    return {ok:false,intents:null,error:String(err?.message??err).slice(0,160)};
   }
  }
  if(coord?.enabled&&typeof coord.listActiveIntents==='function'){
   const res=coord.listActiveIntents();
   if(res?.ok){cachedIntents=res;cachedIntentsAt=ts;}
   return res;
  }
  return {ok:false,intents:null,error:'no_active_intents_provider'};
 };
 const hydrateIdentityIfNeeded=sid=>{
  if(!sid||hydratedSessions.has(sid)||!coord?.enabled||typeof coord.lookupAgent!=='function')return;
  hydratedSessions.add(sid);
  const existing=coord.lookupAgent(sid);
  if(existing)identityResolver.hydrate(sid,existing);
 };
 const syncAuthoritativeIdentity=(sid,{rawAgent=null,source='unknown',eventType=null,eventId=null,requestKind=null,turnKey=null,parentID=null,modeOverride=null,status='IDLE',dispatchReceiptId=null,forceRegister=false}={})=>{
  if(!sid)return null;
  hydrateIdentityIfNeeded(sid);
  const obs=identityResolver.observe(sid,{
   rawAgent,source,eventType,eventId,requestKind,turnKey,parentID,mode:modeOverride,dispatchReceiptId,
  });
  const rec=obs?.record??identityResolver.get(sid);
  if(obs?.conflict&&rec){
   emit({kind:'identity_conflict',session:sid,role:rec.role,roleRevision:rec.roleRevision,status:rec.status,
    reason:obs.reason,source,conflictEvidence:rec.conflictEvidence});
  }else if(obs?.changed&&rec){
   emit({kind:'identity_resolved',session:sid,role:rec.role,roleRevision:rec.roleRevision,status:rec.status,
    source,upgraded:Boolean(obs.upgradedFromPending),switched:Boolean(obs.switched),provenance:rec.provenance});
  }
  const shouldSync=coord?.enabled&&typeof coord.registerSession==='function'&&!obs?.ignored&&(
   forceRegister||obs?.changed||obs?.conflict||(rec&&rec.status==='VERIFIED'&&(!liveSessions.has(sid)||liveSessions.get(sid).role!==rec.role||(sessionModels.get(sid)?.model&&liveSessions.get(sid).model!==sessionModels.get(sid)?.model)))
  );
  if(shouldSync){
   const effRole=rec?.role??'UNKNOWN';
   const effMode=rec?.mode??modeOverride??chiefMode;
   const modelId=sessionModels.get(sid)?.model??null;
   const prevStatus=liveSessions.get(sid)?.status??status;
   const reg=coord.registerSession(sid,effRole,{
    mode:effMode,worktreeId:effWorktreeId,model:modelId,status:prevStatus,
    roleRevision:rec?.roleRevision??0,roleStatus:rec?.status??'PENDING',
    roleProvenance:obs?.conflict?{...(rec?.provenance??{}),conflictEvidence:rec?.conflictEvidence??[]}:(rec?.provenance??null),
    sourceNamespace:rec?.sourceNamespace??sourceNamespace,
   });
   if(!reg?.failed&&['REGISTERED','ALREADY_REGISTERED'].includes(reg?.status)){
    if(reg?.agent)identityResolver.hydrate(sid,reg.agent);
    liveSessions.set(sid,{role:reg?.agent?.role??effRole,mode:effMode,model:modelId,status:prevStatus,lastHbAt:now()});
   }else{
    liveSessions.delete(sid);
   }
   return {obs,rec:identityResolver.get(sid)??rec,reg};
  }
  return {obs,rec,reg:null};
 };
 const sendHeartbeat=(sid,status,{role=null,force=false}={})=>{
  if(!coord?.enabled||!sid||typeof coord.heartbeat!=='function')return null;
  const ts=now();
  const prev=liveSessions.get(sid);
  const idRec=identityResolver.get(sid);
  const effRole=(idRec?.status==='VERIFIED'?idRec.role:null)||role||(prev?.role)||'UNKNOWN';
  const effMode=prev?.mode??idRec?.mode??chiefMode;
  const modelId=sessionModels.get(sid)?.model??null;
  if(!force&&prev&&prev.status===status&&heartbeatMinGapMs>0&&(ts-prev.lastHbAt)<heartbeatMinGapMs){
   return null;
  }
  const res=coord.heartbeat(sid,{status,worktreeId:effWorktreeId,model:modelId,role:effRole,mode:effMode});
  if(status==='EXITED'||(res?.failed&&res?.status==='HOST_INSTANCE_CONFLICT')){
   liveSessions.delete(sid);
  }else if(!res?.failed){
   liveSessions.set(sid,{role:effRole,mode:effMode,model:modelId,status,lastHbAt:ts});
  }
  return res;
 };
 const ingestEventsIfNeeded=({force=false}={})=>{
  if(!persistEvents||!dir||!coord?.enabled||chiefMode==='monitor'||typeof coord.importEvents!=='function')return null;
  const ts=now();
  if(!force&&eventIngestThrottleMs>0&&(ts-lastEventIngestAt)<eventIngestThrottleMs)return null;
  lastEventIngestAt=ts;
  return coord.importEvents(join(dir,'events.jsonl'),{worktreeId:effWorktreeId});
 };
 const pendingDispatchSyncs=new Map();
 const syncDispatchLedgerIfNeeded=({force=false,dispatchId=null,reason='lifecycle'}={})=>{
  if(!dir||!coord?.enabled||chiefMode==='monitor'||typeof coord.importDispatch!=='function'){
   return {status:'DISABLED'};
  }
  if(!dispatches){
   emit({
    kind:'dispatch_sync_result',
    projectId:coord.projectId,
    worktreeId:effWorktreeId??null,
    hostInstanceId:hostId,
    dispatchId:dispatchId??null,
    status:'DISPATCH_LEDGER_DISABLED',
    reason:'dispatch_guard_disabled',
    nextAction:'enable_dispatch_observe_or_use_review_receipt',
   });
   return {status:'DISPATCH_LEDGER_DISABLED'};
  }
  const dispPath=join(dir,'dispatch-state.json');
  const res=coord.importDispatch(dispPath,{worktreeId:effWorktreeId});
  const ok=res?.status==='OK';
  const key=dispatchId??'__all__';
  if(ok){
   pendingDispatchSyncs.delete(key);
  }else if(force){
   const prev=pendingDispatchSyncs.get(key)??{attempts:0};
   pendingDispatchSyncs.set(key,{dispatchId,reason,attempts:prev.attempts+1,lastStatus:res?.status??'DEGRADED'});
  }
  const effectiveStatus=ok?'SYNCED':(res?.status==='DEGRADED'&&Array.isArray(res?.conflicts)&&res.conflicts.length?'DEGRADED':'DISPATCH_SYNC_PENDING');
  emit({
   kind:'dispatch_sync_result',
   projectId:coord.projectId,
   worktreeId:effWorktreeId??null,
   hostInstanceId:hostId,
   dispatchId:dispatchId??null,
   status:effectiveStatus,
   rawStatus:res?.status??'DEGRADED',
   reason,
   attemptsRecorded:res?.attempts_recorded??0,
   regressedSkipped:res?.regressed_skipped??0,
   conflictsCount:Array.isArray(res?.conflicts)?res.conflicts.length:0,
   nextAction:ok?'ready_for_controlled_activation':'retry_same_dispatch_sync_do_not_redispatch_de',
  });
  return {...(res??{}),syncStatus:effectiveStatus};
 };
 const hbTimer=(coord?.enabled&&heartbeatIntervalMs>0)?setInterval(()=>{
  if(abort.signal.aborted)return;
  for(const [sid,info] of liveSessions.entries()){
   try{sendHeartbeat(sid,info.status,{role:info.role,force:true});}catch{}
  }
  try{ingestEventsIfNeeded();}catch{}
 },heartbeatIntervalMs):null;
 if(hbTimer&&typeof hbTimer.unref==='function')hbTimer.unref();
 const makeInflightKey=(hId,parentId,agent,taskReq,explicitDisp,callKey)=>
  JSON.stringify([String(hId??''),String(parentId??''),String(agent??''),taskReq??'',explicitDisp??'',callKey??'']);
 const makeScopedDispatchId=(hId,parentId,taskId,callKey)=>
  callKey
   ?`disp_${createHash('sha256').update(JSON.stringify([String(hId??''),String(parentId??''),String(taskId??''),String(callKey)])).digest('hex').slice(0,16)}`
   :`disp_${randomUUID().slice(0,12)}`;
 const inflightDispatches=new Map(),terminalEvents=new Map();
 const completedSessions=new Set(),failedSessions=new Set();
 const stepActiveStart=new Map();
 const lastReviewTickByScope=new Map(),reviewActiveByScope=new Map();
 const sessionDecisionContextBlocked=new Map();
 const sessionScopeFor=sid=>{
  const st=ownership?.status?.();
  const sRec=sid&&st?.sessions&&Object.hasOwn(st.sessions,sid)?st.sessions[sid]:null;
  const tRec=sRec?.task_id&&st?.tasks?st.tasks[sRec.task_id]:null;
  const claimRec=sid?sessionCoordClaims.get(sid):null;
  const goalId=sRec?.goal_id??tRec?.goal_id??claimRec?.goalId??null;
  const taskId=sRec?.task_id??claimRec?.taskId??null;
  return {goalId,taskId,scopeKey:goalId?`goal:${goalId}`:`project:${coord?.projectId??'default'}`};
 };
 const triggerReviewEvaluation=({session=null,trigger='PERIODIC',issueId=null,evidenceDigest=null,activeDeltaSeconds=0,scopeKeyOverride=null,force=false}={})=>{
  // Monitor Chief is strictly read-only and NEVER triggers or schedules reviews; observe mode never spawns models.
  if(chiefMode==='monitor'||effReviewMode==='off'||!coord?.enabled)return null;
  const ts=now();
  const scopeKey=scopeKeyOverride||sessionScopeFor(session).scopeKey;
  const lastAt=lastReviewTickByScope.get(scopeKey)??0;
  if(!force&&trigger==='PERIODIC'&&reviewThrottleMs>0&&(ts-lastAt)<reviewThrottleMs)return null;
  lastReviewTickByScope.set(scopeKey,ts);

  // §2.1: In enforce mode WITHOUT a verified bridge manifest, explicitly emit BLOCKED_UNVERIFIED_BRIDGE
  // (NEVER quietly downgrade enforce to observe!).
  if(effReviewMode==='enforce'&&!reviewBridgeManifest){
   const blocked={
    status:'BLOCKED_UNVERIFIED_BRIDGE',
    reason:'THINKTANK_REVIEW_BRIDGE_MANIFEST is required for reviewMode=enforce; refusing silent downgrade to observe',
    dispatched:false,
   };
   emit({
    kind:'review_evaluated',session,scopeKey,trigger,issueId,reviewMode:effReviewMode,
    status:blocked.status,reason:blocked.reason,reviewId:null,requestStatus:'BLOCKED',dispatched:false,llmCalls:0,
   });
   return blocked;
  }

  const res=coord.reviewTick({
   scopeKey,
   trigger,
   issueId,
   evidenceDigest,
   activeDeltaSeconds,
   mode:'observe',
   intervalActiveMinutes:reviewActiveIntervalMinutes,
   nowIso:new Date(ts).toISOString(),
  });
  let dispatchRes=null;
  if(effReviewMode==='enforce'&&reviewBridgeManifest&&res?.review_id
     &&['CREATED','DEDUPED'].includes(res.status)
     &&typeof coord.promoteReview==='function'&&typeof coord.dispatchReview==='function'){
   if(res.request_status==='NOT_DISPATCHED'||res.status==='CREATED'){
    coord.promoteReview({reviewId:res.review_id,nowIso:new Date(ts).toISOString()});
   }
   dispatchRes=coord.dispatchReview({
    reviewId:res.review_id,
    workspace:workspaceRoot,
    bridgeManifest:reviewBridgeManifest,
    claimedBy:`runtime:${hostId}`,
    nowIso:new Date(ts).toISOString(),
   });
  }
  const finalStatus=dispatchRes?.status??res?.status??'DEGRADED';
  emit({
   kind:'review_evaluated',
   session,
   scopeKey,
   trigger,
   issueId,
   reviewMode:effReviewMode,
   status:finalStatus,
   reviewId:res?.review_id??null,
   requestStatus:dispatchRes?.request_status??res?.request_status??null,
   dispatched:Boolean(dispatchRes&&['DISPATCHED_AND_COMPLETED','RECONCILED_PENDING_NO_DUPLICATE_START','ALREADY_COMPLETED'].includes(dispatchRes.status)),
   startCalled:Boolean(dispatchRes?.start_called),
   childSessions:Array.isArray(dispatchRes?.child_sessions)?dispatchRes.child_sessions.length:0,
   llmCalls:0,
  });
  return dispatchRes?{...res,dispatch:dispatchRes,status:finalStatus}:res;
 };
 const recordModel=(sid,ev)=>{
  const id=extractModelIdentity(ev);
  if(sid&&id)sessionModels.set(sid,id);
 };
 const activeProfileFor=sid=>{
  const id=(sid&&sessionModels.get(sid))||(defaultModelProfile?{model:defaultModelProfile}:null);
  return resolveModelProfile(id,mp);
 };
 let streamHealthy=true,stored=0;
 const emit=x=>{
  report(x);
  if(persistEvents&&dir&&PERSISTED_KINDS.has(x?.kind)){
   try{appendRuntimeEvent(dir,x);}catch{ /* never crash hook on audit log write failure */ }
  }
 };
 const hook=async(domain,name,fn)=>{const r=await domain.hook(name,fn);registrations.push(r);};
 const recoveryWork=new Set(),recoveryQueues=new Map();
 let startupReconcile=Promise.resolve();
 let transportCleanup=null;
 const cleanup=async()=>{
  abort.abort();
  if(hbTimer){clearInterval(hbTimer);}
  if(coord?.enabled&&liveSessions.size>0){
   for(const [sid,info] of [...liveSessions.entries()]){
    try{sendHeartbeat(sid,'EXITED',{role:info.role,force:true});}catch{}
   }
   liveSessions.clear();
  }
  if(transportCleanup){const fn=transportCleanup;transportCleanup=null;try{await fn();}catch{}}
  for(const r of registrations.reverse())await r.dispose();
  await Promise.allSettled([...recoveryWork]);
  try{ingestEventsIfNeeded({force:true});}catch{}
 };
 const finalizeDeProposalCapture=(item)=>{
  const capRes=typeof coord?.captureProposal==='function'?coord.captureProposal({
   rawOutput:item.rawText,
   parentSessionId:item.parentSessionId,
   deciderSession:item.childId,
   dispatchId:item.dispatchId,
   attemptNo:item.attemptNo,
   callId:item.callKey,
   goalId:item.goalId,
   taskId:item.taskId,
   worktreeId:effWorktreeId,
   candidateRef:item.candidateRef,
   completionStatus:'COMPLETED',
   rawEvidencePath:item.rawEvidencePath,
   capturedBy:'runtime_hook',
  }):{status:'DISABLED'};
  const capturedProp=capRes?.proposal??null;
  const capOk=['CAPTURED','IDEMPOTENT_REPLAY'].includes(capRes?.status);
  emit({
   kind:'decision_proposal_captured',
   projectId:coord?.projectId??null,
   worktreeId:effWorktreeId??null,
   hostInstanceId:hostId,
   parentSession:item.parentSessionId,
   childSession:item.childId,
   dispatchId:item.dispatchId,
   attemptNo:item.attemptNo,
   proposalId:capturedProp?.proposal_id??null,
   decisionId:capturedProp?.decision_id??item.decisionId??null,
   payloadDigest:capturedProp?.payload_digest??null,
   rawDigest:item.rawDigest,
   rawEvidencePath:item.rawEvidencePath,
   status:capRes?.status??'DEGRADED',
   reasonCode:capRes?.code??capturedProp?.reason_code??null,
   deferredUntilSessionSucceeded:Boolean(item.deferred),
   nextAction:capOk?'request_controlled_activation_by_proposal_id':'inspect_proposal_rejection',
  });
  return {capRes,capturedProp,capOk};
 };
 const syncDispatchLifecycle=(session,nextState,reason)=>{
  if(!dispatches||typeof session!=='string'||!session)return;
  try{
   const taskId=ownership?.status?.()?.sessions?.[session]?.task_id??null;
   let syncedAny=false;
   let lastDid=null;
   for(const row of dispatches.list()){
    const matches=row.child_session_id===session||(taskId&&row.task_id===taskId&&row.child_session_id);
    if(!matches||row.state==='COMPLETED'||row.state===nextState)continue;
    if(nextState==='RUNNING'&&['DISPATCHED','DISPATCH_UNKNOWN'].includes(row.state)){
     dispatches.transition(row.dispatch_id,'RUNNING',{childSessionId:session,reason});
    }else if(nextState==='COMPLETED'&&['DISPATCHED','RUNNING','DISPATCH_UNKNOWN'].includes(row.state)){
     dispatches.transition(row.dispatch_id,'COMPLETED',{childSessionId:session,reason});
     syncedAny=true;
     lastDid=row.dispatch_id;
    }else if(nextState==='DISPATCH_FAILED'&&['DISPATCHED','RUNNING','DISPATCH_UNKNOWN'].includes(row.state)){
     dispatches.transition(row.dispatch_id,'DISPATCH_FAILED',{childSessionId:session,reason});
     syncedAny=true;
     lastDid=row.dispatch_id;
    }
   }
   if(syncedAny){
    try{syncDispatchLedgerIfNeeded({force:true,dispatchId:lastDid,reason});}catch{}
   }
  }catch{ /* do not crash event stream on dispatch backfill error */ }
 };
 const observeRecovery=async (operation,input)=>{
  if(!recovery||abort.signal.aborted)return;
  try{
   for(const item of await recovery[operation](input)){
    emit({kind:'recovery_evidence',...item});
    if(item?.phase==='SUCCEEDED'&&item?.newSession)syncDispatchLifecycle(item.newSession,'COMPLETED','recovery_succeeded');
    else if(item?.phase==='STARTED'&&item?.newSession)syncDispatchLifecycle(item.newSession,'RUNNING','recovery_started');
   }
  }catch{
   emit({kind:'recovery_evidence',session:input?.session??null,code:'RECOVERY_BLOCKED',reason:'execution_or_state_error'});
  }
 };
 // Serialize recovery operations per session (and after one-shot startup reconcile) so
 // same-task calls never collide on EEXIST lock, while keeping distinct sessions concurrent.
 const enqueueRecovery=(operation,input)=>{
  if(!recovery||abort.signal.aborted)return Promise.resolve();
  const key=typeof input?.session==='string'&&input.session?input.session:'__global__';
  const prev=recoveryQueues.get(key)??(key==='__global__'?Promise.resolve():startupReconcile);
  const work=prev.catch(()=>{}).then(()=>observeRecovery(operation,input));
  recoveryQueues.set(key,work);
  recoveryWork.add(work);
  void work.finally(()=>{
   recoveryWork.delete(work);
   if(recoveryQueues.get(key)===work)recoveryQueues.delete(key);
  });
  return work;
 };

 try{
 await hook(ctx.tool,'execute.before',e=>{
  if(e.sessionID&&e.agent){
   syncAuthoritativeIdentity(e.sessionID,{
    rawAgent:e.agent,source:'tool.execute.before',eventType:'tool.execute.before',
    turnKey:e.turnID??e.turnId??null,status:'WAITING_TOOL',
   });
  }
  if(e.sessionID){
   const exp=explorationController.record(e.sessionID,e.tool,e.input);
   if(exp.classification==='harness_self_probe'||exp.classification==='redundant_probe'||exp.advisory){
    emit({kind:'exploration_efficiency',session:e.sessionID,tool:e.tool,
     classification:exp.classification,consecutiveWasted:exp.consecutiveWasted??0,
     softReminderTriggered:Boolean(exp.advisory),stats:exp.stats});
   }
  }
  if(e.sessionID){
   const requireVerifiedRole=Boolean(mode==='enforce'&&coord?.enabled&&(effOwnershipMode==='enforce'||strict));
   const idCheck=identityResolver.checkToolBoundary(e.sessionID,e.tool,{requireVerified:requireVerifiedRole});
   if(!idCheck.allowed){
    emit({kind:'identity_conflict',session:e.sessionID,tool:e.tool,...idCheck});
    if(mode==='enforce'){
     throw Error(`ThinkTank ${idCheck.code} ${JSON.stringify(idCheck)}: ${idCheck.reason}`);
    }
   }
  }
  const monVerdict=assessMonitorMode(e.tool,e.input,{chiefMode});
  if(monVerdict&&!monVerdict.allowed){
   emit({kind:'monitor_guard',session:e.sessionID??null,tool:e.tool,...monVerdict});
   if(mode==='enforce'){
    throw Error(`ThinkTank ${monVerdict.code} ${JSON.stringify(monVerdict)}: ${monVerdict.reason}`);
   }
  }
  const cmVerdict=assessCodeModeCall(e,cmPolicy,{nestedHooksVerified:Boolean(codeModeNestedHooksVerified)});
  if(cmVerdict){
   emit({kind:'code_mode_guard',session:e.sessionID??null,tool:e.tool,...cmVerdict});
   if(!cmVerdict.allowed&&mode==='enforce'){
    throw Error(`ThinkTank ${cmVerdict.code} ${JSON.stringify(cmVerdict)}: ${cmVerdict.reason}`);
   }
  }
  if(targetsProtectedState(e.tool,e.input,workspaceRoot,dir)){
   const detail={code:'PROTECTED_STATE_WRITE',tool:e.tool,session:e.sessionID??null};
   emit({kind:'task_guard_protection',...detail});
   if(mode==='enforce')throw Error(`ThinkTank POLICY_REJECTION ${JSON.stringify(detail)}: direct modification of runtime-v2 state/ledger is prohibited; use trusted admin.mjs.`);
   return;
  }
  if(mode==='enforce'&&effOwnershipMode==='enforce'&&['write','edit','apply_patch'].includes(e.tool)
     &&e.sessionID&&sessionDecisionContextBlocked.has(e.sessionID)){
   const decBlk=sessionDecisionContextBlocked.get(e.sessionID);
   emit({kind:'task_ownership',session:e.sessionID,tool:e.tool,code:'DECISION_CONTEXT_INCOMPLETE',...decBlk});
   throw Error(`ThinkTank DECISION_CONTEXT_INCOMPLETE ${JSON.stringify(decBlk)}: approved decisions were truncated or budget-insufficient; re-query paginated decisions before protected writes.`);
  }
  if(effOwnershipMode!=='disabled'&&['write','edit','apply_patch','bash','shell'].includes(e.tool)){
   const hasIntentSource=Boolean(typeof activeIntentsProvider==='function'||coord?.enabled);
   if(hasIntentSource){
    const intentsRes=effWorktreeId?fetchActiveIntents({fresh:effOwnershipMode==='enforce'}):{ok:false,intents:null,error:'worktree_id_unresolved'};
    if(!intentsRes?.ok){
     const detail={
      blocked:true,
      code:'COORD_INTENTS_UNAVAILABLE',
      worktreeId:effWorktreeId??null,
      reason:`Cannot verify shared-worktree write intents (${intentsRes?.error??'coord_unavailable'}); failing closed in enforce mode.`,
     };
     emit({kind:'worktree_conflict',session:e.sessionID??null,tool:e.tool,ownershipMode:effOwnershipMode,...detail});
     if(mode==='enforce'&&effOwnershipMode==='enforce'){
      throw Error(`ThinkTank ${detail.code} ${JSON.stringify(detail)}: ${detail.reason}`);
     }
    }else{
     const parentSess=e.parentID??sessionParents.get(e.sessionID)??ownership?.status?.()?.sessions?.[e.sessionID]?.parent_session_id??null;
     const boundTaskId=sessionScopeFor(e.sessionID).taskId??null;
     const wtConflict=assessSharedWorktreeConflict(e.tool,e.input,workspaceRoot,{
      session:e.sessionID,
      worktreeId:effWorktreeId,
      activeIntents:intentsRes.intents,
      requireExplicitClaim:Boolean(requireExplicitClaim&&effOwnershipMode==='enforce'),
      parentSession:parentSess,
      boundTaskId,
     });
     if(wtConflict?.blocked){
      emit({kind:'worktree_conflict',session:e.sessionID??null,tool:e.tool,ownershipMode:effOwnershipMode,...wtConflict});
      triggerReviewEvaluation({
       session:e.sessionID??null,
       trigger:'CONFLICT',
       issueId:wtConflict.conflictTaskId?`conflict:${wtConflict.worktreeId}:${wtConflict.conflictTaskId}`:`conflict:${wtConflict.worktreeId}:${e.tool}`,
       evidenceDigest:createHash('sha256').update(JSON.stringify({code:wtConflict.code,paths:wtConflict.overlappingPaths??[],wt:wtConflict.worktreeId})).digest('hex').slice(0,16),
       force:true,
      });
      if(mode==='enforce'&&effOwnershipMode==='enforce'){
       throw Error(`ThinkTank ${wtConflict.code} ${JSON.stringify(wtConflict)}: ${wtConflict.reason}`);
      }
     }
    }
   }
  }
  if(e.sessionID&&liveSessions.has(e.sessionID)&&['write','edit','apply_patch','bash','shell','subagent','task'].includes(e.tool)){
   sendHeartbeat(e.sessionID,'WAITING_TOOL');
  }
  if(ownership){
   let verdict;
   try {
    const idRec=e.sessionID?identityResolver.get(e.sessionID):null;
    const resolvedRole=e.agent??(idRec?.status==='VERIFIED'?idRec.role:null);
    const resolvedParent=e.parentID??(e.sessionID?sessionParents.get(e.sessionID):null)??null;
    verdict=ownership.checkOwner(e.sessionID,{role:resolvedRole,parentSession:resolvedParent,tool:e.tool,args:e.input,workspace:workspaceRoot,chiefMode});
   } catch {
    verdict={blocked:true,code:'STATE_UNAVAILABLE'};
   }
   if(verdict.blocked){
    emit({kind:'task_ownership',session:e.sessionID??null,tool:e.tool,code:verdict.code,ownershipMode:effOwnershipMode});
    if(mode==='enforce'&&effOwnershipMode==='enforce'){
     if(verdict.code==='STATE_UNAVAILABLE')throw Error('ThinkTank STATE_UNAVAILABLE: inspect task ownership ledger');
     throw Error(`ThinkTank POLICY_REJECTION ${verdict.code}: task ownership denies this operation`);
    }
   }
  }
  recordModel(e.sessionID,e);
  const {key:profKey,profile:activeProf}=activeProfileFor(e.sessionID);
  const r=assess(e.tool,e.input,getGpForProfile(profKey,activeProf));
  if(r) {
  emit({kind:'generation',...r});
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
  }
  if(!dispatches&&['subagent','task'].includes(e.tool)){
   emit({
    kind:'dispatch_intent',
    session:e.sessionID??null,
    agent:e.input?.agent??e.input?.subagent_type??e.input?.role??null,
    mode:'audit_only',
   });
  }
  // v1.6.3 P0-E + P0-3 (ADMIT-01..03): Deterministic Builder admission gate BEFORE any claim/dispatch/ownership mutation!
  // Decoupled from untrusted model `review_level`: checks SQLite pending proposals, open reviews,
  // blocking objections, specific decision/scope/policy match, and fails closed when coord context is degraded.
  if(coord?.enabled&&chiefMode!=='monitor'&&['subagent','task'].includes(e.tool)){
   const targetAgent=String(e.input?.agent??e.input?.subagent_type??e.input?.role??'').trim().toLowerCase();
   if(targetAgent==='builder'){
    const scope=sessionScopeFor(e.sessionID);
    const admGoal=typeof e.input?.goal_id==='string'&&e.input.goal_id?e.input.goal_id:scope.goalId;
    const admTask=typeof e.input?.task_id==='string'&&e.input.task_id?e.input.task_id:scope.taskId;
    const reviewLevel=String(e.input?.review_level??e.input?.deliberation_level??'').trim().toUpperCase();
    const requiredDecisionId=typeof e.input?.decision_id==='string'&&e.input.decision_id.trim()?e.input.decision_id.trim():null;
    const cpAdm=typeof coord.queryContextPack==='function'
     ?coord.queryContextPack({recipient:e.sessionID??'chief',goalId:admGoal,taskId:admTask,scopeRef:admGoal??null})
     :null;
    const admPack=cpAdm?.pack??null;
    let admitCode='ADMITTED';
    let admitBlocked=false;
    let nextAction='proceed_with_builder';
    const activePol=admPack?.active_policy??null;
    const approvedDecs=Array.isArray(admPack?.approved_decisions)?admPack.approved_decisions:[];
    const blockingCount=Number(admPack?.blocking_count??0);
    const pendingProposalsCount=Number(admPack?.pending_proposals_count??0);
    const openReviewsCount=Number(admPack?.open_reviews_count??0);
    if(!cpAdm||cpAdm.degraded||!admPack){
     admitCode='COORD_POLICY_CONTEXT_UNAVAILABLE';
     admitBlocked=true;
     nextAction='restore_coord_context_pack_before_builder';
    }else{
     const matchesTaskScope=d=>{
      if(d.status!=='APPROVED')return false;
      if(requiredDecisionId&&d.decision_id!==requiredDecisionId)return false;
      if(admGoal&&d.scope_level!=='project'&&d.scope_ref!==admGoal)return false;
      return true;
     };
     const hasHumanApproval=approvedDecs.some(d=>matchesTaskScope(d)&&(d.trust_status==='VERIFIED_HUMAN'||d.proof_kind==='VERIFIED_HUMAN'));
     const hasVerifiedDecision=approvedDecs.some(d=>{
      if(!matchesTaskScope(d))return false;
      const tk=d.trust_status??d.proof_kind;
      if(tk==='VERIFIED_HUMAN')return true;
      if(tk==='POLICY_AUTHORIZED'){
       return Boolean(activePol&&d.policy_id===activePol.policy_id&&(!activePol.policy_digest||!d.policy_digest||d.policy_digest===activePol.policy_digest));
      }
      return false;
     });
     if(activePol?.autonomy==='consultative'&&!hasHumanApproval){
      admitCode='CONSULTATIVE_IMPLEMENTATION_UNAPPROVED';
      admitBlocked=true;
      nextAction='obtain_verified_human_approval_before_builder';
     }else if(blockingCount>0){
      admitCode='BLOCKING_OBJECTION_UNRESOLVED';
      admitBlocked=true;
      nextAction='resolve_open_blocking_objections_before_builder';
     }else if(pendingProposalsCount>0){
      admitCode='PROPOSAL_ACTIVATION_PENDING';
      admitBlocked=true;
      nextAction='activate_captured_proposal_before_builder';
     }else if(openReviewsCount>0&&!hasVerifiedDecision){
      admitCode='REVIEW_IN_PROGRESS_BEFORE_BUILD';
      admitBlocked=true;
      nextAction='complete_open_review_and_activate_decision_before_builder';
     }else if((reviewLevel==='L2'||reviewLevel==='L3'||Boolean(requiredDecisionId))&&!hasVerifiedDecision){
      admitCode='DECISION_REQUIRED_BEFORE_BUILD';
      admitBlocked=true;
      nextAction='run_de_deliberation_and_activate_decision_ref_first';
     }
    }
    emit({
     kind:'builder_admission',
     projectId:coord.projectId,
     worktreeId:effWorktreeId??null,
     hostInstanceId:hostId,
     session:e.sessionID??null,
     goalId:admGoal??null,
     taskId:admTask??null,
     requiredDecisionId,
     targetAgent:'builder',
     autonomy:activePol?.autonomy??'none',
     reviewLevel:reviewLevel||'L0/L1',
     status:admitBlocked?'REJECTED':'ADMITTED',
     code:admitCode,
     blockingCount,
     pendingProposalsCount,
     openReviewsCount,
     approvedDecisions:approvedDecs.length,
     nextAction,
    });
    if(admitBlocked&&mode==='enforce'){
     throw Error(`ThinkTank ${admitCode} ${JSON.stringify({code:admitCode,autonomy:activePol?.autonomy??'none',reviewLevel:reviewLevel||'L0/L1',goalId:admGoal,requiredDecisionId,nextAction})}: Builder dispatch denied without leaving orphan claims.`);
    }
   }
  }
  if(autoCoordClaim&&coord?.enabled&&chiefMode!=='monitor'&&['subagent','task'].includes(e.tool)){
   const cTaskId=typeof e.input?.task_id==='string'&&e.input.task_id.trim()?e.input.task_id.trim():null;
   const cAgent=e.input?.agent??e.input?.subagent_type??e.input?.role??null;
   const cPaths=Array.isArray(e.input?.write_paths)?e.input.write_paths.filter(x=>typeof x==='string'&&x.trim()):[];
   const cCallKey=e.callID??e.callId??e.toolCallID??e.toolCallId??e.id??cTaskId;
   if(String(cAgent||'').trim().toLowerCase()==='builder'&&(!cTaskId||!cPaths.length)){
    emit({kind:'coord_task_claim',action:'preclaim_skipped_no_task_metadata',parentSession:e.sessionID??null,
     taskId:cTaskId,worktreeId:effWorktreeId,writePaths:cPaths,status:'SKIPPED',
     note:'Host omitted task_id/write_paths; use isolated linked git worktrees for parallel multi-Chief writes.'});
   }
   if(cTaskId&&cAgent&&cAgent!=='monitor'){
    const cGoal=typeof e.input?.goal_id==='string'&&e.input.goal_id?e.input.goal_id:sessionScopeFor(e.sessionID).goalId;
    coord.registerCoordTask({taskId:cTaskId,goalId:cGoal,worktreeId:effWorktreeId,writePaths:cPaths});
    // ADMIT-04 / P0-4: Pre-claim write scope BEFORE child subagent starts writing (transferred atomically on execute.after without passing through READY!)
    let preClaimed=null;
    if(String(cAgent).trim().toLowerCase()==='builder'&&cPaths.length>0&&e.sessionID){
     preClaimed=coord.claimCoordTask({
      taskId:cTaskId,ownerAgent:'builder',ownerSession:e.sessionID,
      worktreeId:effWorktreeId,writePaths:cPaths,
     });
     emit({kind:'coord_task_claim',action:'pre_claim_before_dispatch',taskId:cTaskId,parentSession:e.sessionID,
      status:preClaimed?.status??'DEGRADED',ownerEpoch:preClaimed?.owner_epoch??null,
      worktreeId:effWorktreeId,writePaths:cPaths});
     if(mode==='enforce'&&effOwnershipMode==='enforce'&&preClaimed?.status==='SHARED_WORKTREE_CONFLICT'){
      throw Error(`ThinkTank SHARED_WORKTREE_CONFLICT ${JSON.stringify(preClaimed)}: overlapping write_paths already claimed in worktree ${effWorktreeId}.`);
     }
    }
    pendingCoordDispatches.set(`${e.sessionID??''}:${cCallKey??''}`,{
     taskId:cTaskId,goalId:cGoal,agent:cAgent,writePaths:cPaths,worktreeId:effWorktreeId,
     preClaimedEpoch:preClaimed?.owner_epoch??null,
    });
   }
  }
  if(dispatches&&['subagent','task'].includes(e.tool)){
   const parentSessionId=e.sessionID;
   const targetAgent=e.input?.agent??e.input?.subagent_type??e.input?.role;
   const explicitDispatchId=typeof e.input?.dispatch_id==='string'&&e.input.dispatch_id?e.input.dispatch_id:null;
   const callKey=e.callID??e.callId??e.toolCallID??e.toolCallId??e.id??null;
   const callHostId=e.hostInstanceID??e.instanceID??hostId;
   const reject=code=>{
    emit({kind:'dispatch_reconcile',code,session:parentSessionId??null,hostInstanceId:callHostId,dispatchGuardMode:effDispatchMode});
    if(mode==='enforce'&&effDispatchMode==='enforce')throw Error(`ThinkTank ${code}: reconcile delegation ownership before dispatch`);
   };
   if(!parentSessionId||!targetAgent){reject('DISPATCH_IDENTITY_UNAVAILABLE');return;}
   if(String(callHostId)!==hostId){reject('DISPATCH_HOST_MISMATCH');return;}
   // A trusted Goal predeclares its task. A host tool need not accept extra Task ID fields.
   const ownerState=ownership?.status?.()??{sessions:{},tasks:{}};
   const parentRec=Object.hasOwn(ownerState.sessions,parentSessionId)?ownerState.sessions[parentSessionId]:null;
   const parentGoal=parentRec?.goal_id??null;
   const owned=Object.values(ownerState.tasks);
   const pending=owned.filter(t=>t.delegated_by===parentSessionId&&t.owner_role===targetAgent&&!t.owner_session);
   const requested=e.input?.task_id;
   const inputGoal=typeof e.input?.goal_id==='string'&&e.input.goal_id?e.input.goal_id:null;
   let prepared=null;
   if(requested){
    const existingTask=owned.find(t=>t.task_id===requested)??null;
    if(existingTask){
     if(existingTask.delegated_by!==parentSessionId||existingTask.owner_role!==targetAgent){
      const dupDispatch=explicitDispatchId?dispatches.get(explicitDispatchId):null;
      if(dupDispatch&&dupDispatch.task_id===requested&&(dupDispatch.state!=='DISPATCH_FAILED'||dupDispatch.child_session_id)){
       reject('DUPLICATE_DISPATCH_BLOCKED');return;
      }
      reject('TASK_IDENTITY_MISMATCH');return;
     }
     if(parentGoal&&existingTask.goal_id&&parentGoal!==existingTask.goal_id){
      reject('GOAL_BINDING_MISMATCH');return;
     }
     if(existingTask.owner_session){
      reject('DUPLICATE_DISPATCH_BLOCKED');return;
     }
     prepared=existingTask;
    }
   }else{
    if(pending.length>1){reject('DISPATCH_IDENTITY_AMBIGUOUS');return;}
    prepared=pending[0]??null;
   }
   const preparedGoal=prepared?.goal_id??null;
   if(parentGoal&&preparedGoal&&parentGoal!==preparedGoal){
    reject('GOAL_BINDING_MISMATCH');return;
   }
   // Inherit the trusted Goal from prepared task or parent session; never let model input invent/override it.
   const resolvedGoal=preparedGoal??parentGoal??null;
   if(inputGoal&&inputGoal!==resolvedGoal){
    reject('GOAL_BINDING_MISMATCH');return;
   }
   const taskId=prepared?.task_id??requested??`${targetAgent}_${makeScopedDispatchId(hostId,parentSessionId,'untagged',callKey)}`;
   const dispatchId=prepared?.owner_dispatch??explicitDispatchId??makeScopedDispatchId(hostId,parentSessionId,taskId,callKey);
   const inflightKey=makeInflightKey(hostId,parentSessionId,targetAgent,requested??null,explicitDispatchId,callKey);
   if(inflightDispatches.has(inflightKey)){
    reject('DUPLICATE_DISPATCH_BLOCKED');
    return;
   }
   const existing=dispatches.get(dispatchId);
   if(existing&&(existing.state!=='DISPATCH_FAILED'||existing.child_session_id)){
    reject('DUPLICATE_DISPATCH_BLOCKED');
    return;
   }
   const activeStates=new Set(['PLANNED','DISPATCHING','DISPATCHED','RUNNING','DISPATCH_UNKNOWN']);
   // Deduplicate by Task ID when explicitly scoped; keep same-role fallback only for untagged retries.
   const hasExplicitTask=Boolean(prepared||requested);
   const related=dispatches.list().find(row=>
    (row.task_id===taskId&&row.dispatch_id!==dispatchId&&activeStates.has(row.state))
    ||(!hasExplicitTask&&row.dispatch_id!==dispatchId&&row.parent_session_id===parentSessionId
      &&row.agent===targetAgent&&activeStates.has(row.state))
   );
   if(related){reject('DUPLICATE_DISPATCH_BLOCKED');return;}
   try{
    if(!prepared&&ownership)ownership.declareOwner(taskId,{parentSession:parentSessionId,role:targetAgent,
     planVersion:1,dispatchId,goalId:resolvedGoal});
    if(!existing)dispatches.plan({dispatchId,goalId:resolvedGoal,
     taskId,parentSessionId,agent:targetAgent});
    const started=dispatches.transition(dispatchId,'DISPATCHING');
    inflightDispatches.set(inflightKey,{
     dispatchId,
     hostInstanceId:hostId,
     parentSessionId,
     targetAgent,
     taskId,
     requestedTaskId:requested??null,
     explicitDispatchId,
     callKey,
     attempt:started.attempts,
    });
   }catch{
    reject('DISPATCH_OWNERSHIP_UNAVAILABLE');
   }
  }
 });
 await hook(ctx.tool,'execute.after',e=>{
  if(e.sessionID&&liveSessions.get(e.sessionID)?.status==='WAITING_TOOL'){
   sendHeartbeat(e.sessionID,'RUNNING');
  }
  if(autoCoordClaim&&coord?.enabled&&chiefMode!=='monitor'&&['subagent','task'].includes(e.tool)){
   const cTaskId=typeof e.input?.task_id==='string'&&e.input.task_id.trim()?e.input.task_id.trim():null;
   const cCallKey=e.callID??e.callId??e.toolCallID??e.toolCallId??e.id??cTaskId;
   const pKey=`${e.sessionID??''}:${cCallKey??''}`;
   const pend=pendingCoordDispatches.get(pKey)??null;
   if(pend){
    pendingCoordDispatches.delete(pKey);
    const childId=e.result?.metadata?.sessionID??e.result?.metadata?.sessionId??e.result?.sessionID??null;
    if(e.status==='completed'&&childId){
     if(e.sessionID)sessionParents.set(childId,e.sessionID);
     let clRes;
     if(pend.preClaimedEpoch&&e.sessionID&&childId!==e.sessionID&&typeof coord.transferCoordTaskOwner==='function'){
      // P0-4: Single-transaction atomic owner transfer (NEVER releases back to READY!)
      clRes=coord.transferCoordTaskOwner({
       taskId:pend.taskId,fromSession:e.sessionID,ownerEpoch:pend.preClaimedEpoch,
       ownerAgent:pend.agent,ownerSession:childId,writePaths:pend.writePaths,
      });
     }else{
      clRes=coord.claimCoordTask({
       taskId:pend.taskId,ownerAgent:pend.agent,ownerSession:childId,
       worktreeId:pend.worktreeId,writePaths:pend.writePaths,
      });
     }
     if(['CLAIMED','TRANSFERRED','IDEMPOTENT_REPLAY'].includes(clRes?.status)){
      sessionCoordClaims.set(childId,{taskId:pend.taskId,goalId:pend.goalId??null,ownerEpoch:clRes.owner_epoch,ownerSession:childId});
     }
     emit({kind:'coord_task_claim',action:'claim',transferMode:pend.preClaimedEpoch?'atomic_transfer':'direct_claim',
      taskId:pend.taskId,childSession:childId,
      status:clRes?.status??'DEGRADED',ownerEpoch:clRes?.owner_epoch??null,
      worktreeId:pend.worktreeId,writePaths:pend.writePaths});
    }
   }
  }
  let capturedDispatchEntry=null;
  if(dispatches&&['subagent','task'].includes(e.tool)){
   const parentSessionId=e.sessionID??null;
   const targetAgent=e.input?.agent??e.input?.subagent_type??e.input?.role??'';
   const requested=e.input?.task_id??null;
   const explicitDispatchId=typeof e.input?.dispatch_id==='string'&&e.input.dispatch_id?e.input.dispatch_id:null;
   const callKey=e.callID??e.callId??e.toolCallID??e.toolCallId??e.id??null;
   const afterHostId=String(e.hostInstanceID??e.instanceID??hostId);
   const inflightKey=makeInflightKey(afterHostId,parentSessionId,targetAgent,requested,explicitDispatchId,callKey);
   const entry=inflightDispatches.get(inflightKey)??null;
   if(entry){
    const identityOk=entry.hostInstanceId===hostId
     &&afterHostId===hostId
     &&entry.parentSessionId===parentSessionId
     &&entry.targetAgent===targetAgent
     &&(entry.callKey??null)===(callKey??null);
    if(!identityOk){
     emit({kind:'dispatch_reconcile',code:'DISPATCH_IDENTITY_MISMATCH',session:parentSessionId,dispatchId:entry.dispatchId,hostInstanceId:afterHostId});
    }else{
     inflightDispatches.delete(inflightKey);
     capturedDispatchEntry=entry;
     const childId=e.result?.metadata?.sessionID??e.result?.metadata?.sessionId??e.result?.sessionID??null;
     const record=dispatches.get(entry.dispatchId);
     try{
      if(!record||record.parent_session_id!==parentSessionId||record.agent!==targetAgent||record.task_id!==entry.taskId){
       if(record)dispatches.transition(entry.dispatchId,'DISPATCH_UNKNOWN',{reason:'receipt_identity_mismatch'});
       emit({kind:'dispatch_reconcile',code:'DISPATCH_IDENTITY_MISMATCH',session:parentSessionId,dispatchId:entry.dispatchId,hostInstanceId:hostId});
      }else if(e.status==='completed'&&childId){
       if(ownership)ownership.bindOwner(record.task_id,{parentSession:record.parent_session_id,session:childId,
        role:record.agent,dispatchId:entry.dispatchId});
       if(!['RUNNING','COMPLETED'].includes(record.state)){
        dispatches.transition(entry.dispatchId,'DISPATCHED',{childSessionId:childId});
       }
       // P0-2: NEVER infer child session completion solely from `!failedSessions.has(childId)`!
       // Require explicit host completion evidence (`session.execution.succeeded` or terminal metadata).
       const hostSessionCompleted=completedSessions.has(childId)
        ||e.result?.metadata?.sessionStatus==='completed'
        ||e.result?.metadata?.terminal===true;
       if(hostSessionCompleted&&!failedSessions.has(childId)){
        dispatches.transition(entry.dispatchId,'COMPLETED',{childSessionId:childId,reason:completedSessions.has(childId)?'child_already_succeeded':'host_terminal_metadata'});
        try{syncDispatchLedgerIfNeeded({force:true,dispatchId:entry.dispatchId,reason:'host_session_completed'});}catch{}
       }else if(failedSessions.has(childId)&&!recovery?.available){
        dispatches.transition(entry.dispatchId,'DISPATCH_FAILED',{childSessionId:childId,reason:'child_already_failed'});
        try{syncDispatchLedgerIfNeeded({force:true,dispatchId:entry.dispatchId,reason:'child_already_failed'});}catch{}
       }
      }else dispatches.transition(entry.dispatchId,'DISPATCH_UNKNOWN',{reason:'missing_confirmed_child'});
     }catch{
      try{dispatches.transition(entry.dispatchId,'DISPATCH_UNKNOWN',{reason:'ownership_receipt_invalid'});}catch{}
      emit({kind:'dispatch_reconcile',code:'DISPATCH_OWNERSHIP_UNAVAILABLE',dispatchId:entry.dispatchId,hostInstanceId:hostId});
     }
    }
   }
  }
  // v1.6.3 P0-B + P0-2: Capture immutable Decision Expert DECISION_PROPOSAL BEFORE generic output clipping!
  // Separates tool return from real child session completion: if session.execution.succeeded has not yet
  // arrived, preserves raw evidence and defers SQLite capture until session.execution.succeeded confirms completion.
  if(coord?.enabled&&chiefMode!=='monitor'&&['subagent','task'].includes(e.tool)){
   const targetAgent=String(e.input?.agent??e.input?.subagent_type??e.input?.role??'').trim().toLowerCase();
   if(targetAgent==='decision-expert'){
    const parentSessionId=e.sessionID??null;
    const childId=e.result?.metadata?.sessionID??e.result?.metadata?.sessionId??e.result?.sessionID??null;
    const callKey=e.callID??e.callId??e.toolCallID??e.toolCallId??e.id??null;
    const rawText=extractRawToolResultText(e.result);
    const hostSessionCompleted=Boolean(
     childId&&!failedSessions.has(childId)&&(
      completedSessions.has(childId)
      ||e.result?.metadata?.sessionStatus==='completed'
      ||e.result?.metadata?.terminal===true
     )
    );
    if(!dispatches){
     emit({
      kind:'dispatch_sync_result',
      projectId:coord.projectId,
      worktreeId:effWorktreeId??null,
      hostInstanceId:hostId,
      dispatchId:null,
      status:'DISPATCH_LEDGER_DISABLED',
      reason:'dispatch_guard_disabled',
      nextAction:'enable_dispatch_observe_or_use_review_receipt',
     });
    }
    if(e.status!=='completed'||!childId||failedSessions.has(childId)){
     emit({
      kind:'decision_proposal_captured',
      projectId:coord.projectId,
      worktreeId:effWorktreeId??null,
      hostInstanceId:hostId,
      parentSession:parentSessionId,
      childSession:childId,
      dispatchId:capturedDispatchEntry?.dispatchId??null,
      status:'REJECTED',
      reasonCode:'DE_NOT_COMPLETED',
      nextAction:'inspect_de_failure_do_not_activate',
     });
    }else{
     const pre=prevalidateDecisionProposal(rawText);
     if(!pre.ok){
      emit({
       kind:'decision_proposal_captured',
       projectId:coord.projectId,
       worktreeId:effWorktreeId??null,
       hostInstanceId:hostId,
       parentSession:parentSessionId,
       childSession:childId,
       dispatchId:capturedDispatchEntry?.dispatchId??null,
       status:'REJECTED',
       reasonCode:pre.code,
       detail:pre.detail,
       rawDigest:pre.rawDigest??null,
       nextAction:'bounded_single_format_correction_or_manual_review',
      });
     }else{
      let rawEvidencePath=null;
      if(dir){
       try{
        const evName=`proposal-${pre.rawDigest.slice(0,16)}.raw.txt`;
        const evPath=join(dir,evName);
        try{writeEvidence(evPath,rawText,{flag:'wx',mode:0o600});}catch(wErr){if(wErr?.code!=='EEXIST')throw wErr;}
        rawEvidencePath=evPath;
       }catch{rawEvidencePath=null;}
      }
      const scope=sessionScopeFor(parentSessionId);
      let goalId=scope.goalId||(typeof e.input?.goal_id==='string'&&e.input.goal_id?e.input.goal_id:null);
      if(!goalId&&coord?.enabled&&typeof coord.queryContextPack==='function'){
       try{
        const cpSnap=coord.queryContextPack({recipient:parentSessionId??'chief',taskId:scope.taskId,scopeRef:coord.projectId});
        const polGoals=cpSnap?.pack?.active_policy?.allowed_goals;
        if(Array.isArray(polGoals)&&polGoals.length===1&&typeof polGoals[0]==='string'&&polGoals[0]){
         goalId=polGoals[0];
        }
       }catch{}
      }
      const taskId=capturedDispatchEntry?.taskId??(typeof e.input?.task_id==='string'&&e.input.task_id?e.input.task_id:scope.taskId);
      const candidateRef=typeof e.input?.candidate_ref==='string'&&e.input.candidate_ref?e.input.candidate_ref:null;
      const item={
       rawText,rawEvidencePath,parentSessionId,childId,
       dispatchId:capturedDispatchEntry?.dispatchId??null,
       attemptNo:capturedDispatchEntry?.attempt??1,
       callKey:callKey??null,goalId,taskId,candidateRef,
       rawDigest:pre.rawDigest,decisionId:pre.proposal.decision_id,
       deferred:!hostSessionCompleted,
      };
      if(!hostSessionCompleted){
       pendingDeProposals.set(childId,item);
       emit({
        kind:'dispatch_sync_result',
        projectId:coord.projectId,
        worktreeId:effWorktreeId??null,
        hostInstanceId:hostId,
        dispatchId:item.dispatchId,
        childSession:childId,
        status:'AWAITING_SESSION_COMPLETION',
        reason:'tool_returned_before_session_succeeded',
        nextAction:'await_session_execution_succeeded_before_proposal_capture',
       });
      }else{
       const {capRes,capturedProp,capOk}=finalizeDeProposalCapture(item);
       if(capOk&&capturedProp?.proposal_id&&e.result){
        const footer=`\n[ThinkTank Proposal Captured | proposal_id=${capturedProp.proposal_id} | decision_id=${capturedProp.decision_id}@r${capturedProp.requested_revision} | status=${capRes.status} | dispatch_id=${capturedProp.dispatch_id??'none'} | submit=tt coord decision-ref submit --project ${coord.projectId} --proposal-id ${capturedProp.proposal_id} --submitter-session ${parentSessionId}]`;
        if(typeof e.result.content==='string'){
         e.result={...e.result,content:e.result.content+footer};
        }else if(Array.isArray(e.result.content)){
         e.result={...e.result,content:[...e.result.content,{type:'text',text:footer}]};
        }
       }
      }
     }
    }
   }
  }
  if(e.status!=='completed'||!Object.hasOwn(config.output,e.tool))return;
  const limit=config.output[e.tool], c=e.result?.content;
  const isPureTextArr=Array.isArray(c)&&c.every(x=>x?.type==='text'&&typeof x.text==='string');
  const hasAnyTextArr=Array.isArray(c)&&c.some(x=>x?.type==='text'&&typeof x.text==='string');
  const texts=typeof c==='string'?[c]:(isPureTextArr||hasAnyTextArr)
   ?c.filter(x=>x?.type==='text'&&typeof x.text==='string').map(x=>x.text):null;
  if(!texts){emit({kind:'output_unsupported',tool:e.tool});return;}
  const s=texts.join('\n'), size=bytes(s);
  if(size<=limit)return;
  emit({kind:'output_oversize',tool:e.tool,bytes:size,limit});
  if(mode!=='enforce')return;
  let ref, missingEvidence;
  // Short-circuit BEFORE JSON.stringify when quota is already exhausted or plain text alone exceeds remaining quota.
  if(stored>=quota||stored+size>quota){
   missingEvidence='quota_exceeded';
   emit({kind:'quota_exceeded',tool:e.tool});
  }else{
   const raw=JSON.stringify(c), rawSize=bytes(raw);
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
  }
  if(missingEvidence&&overflowPolicy==='passthrough')return;
  const clipped=preview(s,limit,missingEvidence??ref,{saved:!missingEvidence});
  if(bytes(clipped)>limit)throw Error('preview exceeds limit');
  if(typeof c==='string'){
   e.result={...e.result,content:clipped};
  }else if(isPureTextArr){
   e.result={...e.result,content:[{type:'text',text:clipped}]};
  }else{
   // Mixed array (e.g. huge text + image): clip text blocks while preserving non-text blocks intact.
   const nonText=c.filter(x=>!(x?.type==='text'&&typeof x.text==='string'));
   e.result={...e.result,content:[{type:'text',text:clipped},...nonText]};
  }
 });
 await hook(ctx.session,'context',e=>{
  const hookT0=performance.now();
  const cliBefore=typeof coord?.cliStats==='function'?coord.cliStats():{totalCalls:0,totalMs:0};
  recordModel(e.sessionID,e);
  if(e.sessionID){
   syncAuthoritativeIdentity(e.sessionID,{
    rawAgent:e.agent??null,
    source:'session.context',
    eventType:'session.context',
    requestKind:e.kind??null,
    turnKey:e.turnID??e.turnId??null,
    status:'RUNNING',
   });
  }
  const idRec=e.sessionID?identityResolver.get(e.sessionID):null;
  const capabilityRoute=resolveCapabilityRoute({
   sessionId:e.sessionID??null,
   role:idRec?.role??e.agent??'UNKNOWN',
   roleRevision:idRec?.roleRevision??0,
   identityStatus:idRec?.status??'PENDING',
   hostInstanceId:hostId,
   advertisedTools:e.tools,
   envSnap:envSnapshot,
   trustedMcpVerified:Boolean(trustedMcpVerified),
   chiefMode,
  });
  emit({
   kind:'capability_route_resolved',
   projectId:coord?.projectId??null,
   worktreeId:effWorktreeId??null,
   session:e.sessionID??null,
   hostInstanceId:hostId,
   role:capabilityRoute.role,
   roleRevision:capabilityRoute.role_revision,
   identityStatus:capabilityRoute.identity_status,
   toolInventoryKnown:capabilityRoute.tool_inventory_known,
   rawToolShape:capabilityRoute.raw_tool_shape,
   advertisedToolCount:capabilityRoute.advertised_tools.length,
   deniedToolCount:capabilityRoute.denied_tools.length,
   subagentAvailable:capabilityRoute.subagent_available,
   decisionSubmitRoute:capabilityRoute.decision_submit_route,
   reasonCode:capabilityRoute.reason_code,
   permissionState:capabilityRoute.permission_state,
  });
  const explorationHint=e.sessionID?explorationController.consumeAdvisory(e.sessionID):null;
  const expStats=e.sessionID?explorationController.stats(e.sessionID):null;
  if(mode==='enforce'&&streamHealthy){
   e.system.push({type:'text',text:'Use bounded logical write units; delegate substantial implementation to Builder; read only relevant evidence. Do not repeat identical failed operations.'});
  }
  if(coord?.enabled&&e.sessionID){
   const scope=sessionScopeFor(e.sessionID);
   const goalId=scope.goalId??e.goalID??e.goal_id??null;
   const taskId=scope.taskId??e.taskID??e.task_id??null;
   const cpRes=coord.queryContextPack({recipient:e.sessionID,goalId,taskId,scopeRef:goalId??coord.projectId});
   const pack=cpRes?.pack??null;
   let inboxMsgs=[];
   if(chiefMode!=='monitor'){
    // v1.6.2: Reuse pending_inbox_preview bundled inside context_pack (read-only, autoAcked=false) to save 1 Python CLI spawn per turn!
    if(Array.isArray(pack?.pending_inbox_preview)){
     inboxMsgs=pack.pending_inbox_preview;
    }else if(typeof coord.mailInbox==='function'){
     const ib=coord.mailInbox(e.sessionID,{pendingOnly:true,limit:5});
     if(Array.isArray(ib?.messages))inboxMsgs=ib.messages;
    }
   }
   const omittedCats=Array.isArray(pack?.omitted_categories)?pack.omitted_categories:[];
   const nextCursors=pack?.pagination?Object.fromEntries(
    Object.entries(pack.pagination).filter(([,v])=>v&&v.has_more).map(([k,v])=>[k,v.next_offset??v.next_cursor??true])
   ):{};
   const totalDecs=pack?.pagination?.approved_decisions?.total??0;
   const returnedDecs=(pack?.approved_decisions??[]).length;
   const renderedDecs=Math.min(returnedDecs,5);
   const requiredDecisionsTruncated=Boolean(pack&&(pack.budget_insufficient_for_required||totalDecs>renderedDecs));
   if(requiredDecisionsTruncated){
    sessionDecisionContextBlocked.set(e.sessionID,{totalDecisions:totalDecs,renderedDecisions:renderedDecs,
     budgetInsufficient:Boolean(pack?.budget_insufficient_for_required),packId:cpRes?.pack_id??null});
   }else{
    sessionDecisionContextBlocked.delete(e.sessionID);
   }
   if(mode==='enforce'&&streamHealthy&&pack){
    const note=renderEnvironmentContextPrompt({
     envSnap:envSnapshot,
     identityRec:idRec,
     capabilityRoute,
     pack,
     packId:cpRes?.pack_id??null,
     goalId,
     taskId,
     inboxMsgs,
     requiredDecisionsTruncated,
     renderedDecs,
     totalDecs,
     omittedCats,
     nextCursors,
     explorationHint,
    });
    e.system.push({type:'text',text:note});
   }
   const cliAfter=typeof coord?.cliStats==='function'?coord.cliStats():{totalCalls:0,totalMs:0};
   const contextHookMs=Number((performance.now()-hookT0).toFixed(2));
   const pythonCliCalls=Math.max(0,cliAfter.totalCalls-cliBefore.totalCalls);
   const pythonCliMs=Number(Math.max(0,cliAfter.totalMs-cliBefore.totalMs).toFixed(2));
   emit({
    kind:'coord_context_pack',
    session:e.sessionID,
    projectId:coord.projectId,
    goalId,
    taskId,
    status:cpRes?.status??'DEGRADED',
    degraded:Boolean(cpRes?.degraded),
    packId:cpRes?.pack_id??null,
    cacheHit:Boolean(cpRes?.cache_hit),
    blockingCount:pack?.blocking_count??null,
    approvedDecisions:totalDecs,
    renderedDecisions:renderedDecs,
    requiredDecisionsTruncated,
    unreadCritical:pack?.pagination?.unread_critical_messages?.total??null,
    pendingInboxPreviewCount:inboxMsgs.length,
    autoAcked:false,
    budgetInsufficient:Boolean(pack?.budget_insufficient_for_required),
    omittedCategories:omittedCats,
    nextCursors,
    serializedBytes:cpRes?.serialized_bytes??null,
    contextHookMs,
    pythonCliCalls,
    pythonCliMs,
    explorationStats:expStats,
    unit:'bytes_not_tokens',
   });
   emit({kind:'context_preflight',session:e.sessionID,agent:e.agent,serializedBytes:bytes(JSON.stringify([e.system,e.messages,e.tools])),
    contextHookMs,pythonCliCalls,pythonCliMs,unit:'bytes_not_tokens'});
  }else{
   if(mode==='enforce'&&streamHealthy){
    const note=renderEnvironmentContextPrompt({
     envSnap:envSnapshot,
     identityRec:idRec,
     capabilityRoute,
     pack:null,
     explorationHint,
    });
    e.system.push({type:'text',text:note});
   }
   const contextHookMs=Number((performance.now()-hookT0).toFixed(2));
   emit({kind:'context_preflight',session:e.sessionID,agent:e.agent,serializedBytes:bytes(JSON.stringify([e.system,e.messages,e.tools])),
    contextHookMs,pythonCliCalls:0,pythonCliMs:0,unit:'bytes_not_tokens'});
  }
 });
 await hook(ctx.session,'compaction',e=>{
  let cpMeta=null;
  if(coord?.enabled&&e.sessionID){
   const scope=sessionScopeFor(e.sessionID);
   const goalId=scope.goalId??e.goalID??e.goal_id??null;
   const taskId=scope.taskId??e.taskID??e.task_id??null;
   const cpRes=coord.queryContextPack({recipient:e.sessionID,goalId,taskId,scopeRef:goalId??coord.projectId});
   cpMeta={packId:cpRes?.pack_id??null,goalId,taskId,blockingCount:cpRes?.pack?.blocking_count??null,
    approvedDecisions:cpRes?.pack?.pagination?.approved_decisions?.total??null,
    budgetInsufficient:Boolean(cpRes?.pack?.budget_insufficient_for_required),
    status:cpRes?.status??'DEGRADED'};
  }
  emit({kind:'compaction_request',session:e.sessionID,coord:cpMeta});
 });
 await hook(ctx.session,'prompt',e=>{
  let reg=null,pendingMail=null,pendingIds=[];
  if(coord?.enabled&&e.sessionID){
   const synced=syncAuthoritativeIdentity(e.sessionID,{
    rawAgent:e.agent??null,
    source:'session.prompt',
    eventType:'session.prompt',
    requestKind:e.kind??null,
    turnKey:e.turnID??e.turnId??null,
    modeOverride:chiefMode,
    status:'IDLE',
    forceRegister:true,
   });
   reg=synced?.reg??null;
   if(chiefMode!=='monitor'){
    const ib=coord.mailInbox(e.sessionID,{pendingOnly:true,limit:5});
    if(Array.isArray(ib?.messages)){
     pendingMail=ib.messages.length;
     pendingIds=ib.messages.map(m=>m.message_id);
    }
   }
  }
  emit({kind:'prompt_admission',session:e.sessionID,agent:e.agent??'UNKNOWN',chiefMode,
   worktreeId:effWorktreeId,coordEnabled:Boolean(coord?.enabled),
   coordStatus:reg?.status??null,coordError:reg?.error??null,pendingInboxCount:pendingMail,pendingMessageIds:pendingIds,autoAcked:false});
 });
 await hook(ctx.session,'model.request',e=>{
  const sid=typeof e.sessionID==='string'&&e.sessionID?e.sessionID:null;
  recordModel(sid,e);
  let count=null;
  if(sid){
   count=(requestAttempts.get(sid)??0)+1;
   requestAttempts.set(sid,count);
   requestStartedAt.set(sid,now());
  }
  emit({kind:'model_request',session:sid??'unknown',requestKind:e.kind,actualAttempts:count});
 });
 await hook(ctx.session,'retry',async e=>{
  const sid=typeof e.sessionID==='string'&&e.sessionID?e.sessionID:null;
  recordModel(sid,e);
  const observed=sid?(requestAttempts.get(sid)??0):0;
  const started=sid?requestStartedAt.get(sid):null;
  const elapsedMs=Number.isFinite(started)?Math.max(0,now()-started):null;
  const {key:profKey,profile:activeProf}=activeProfileFor(sid);
  const r=decide(e,rp,{random,now,actualAttempts:observed||null,modelProfile:activeProf,elapsedMs,proxyActive:textStreamActive});
  emit({
   kind:'retry',
   session:sid??'unknown',
   modelProfile:profKey,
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
  if(mode==='enforce'&&r.decision){
   // Protocol errors are routed exclusively to Transport Adapter's retry hook when transport is enabled,
   // so network retry and semantic protocol correction stay cleanly separated with zero multiplication.
   if(!(transportEnabled&&r.category==='PROTOCOL_ERROR')){
    e.decision=r.decision;
   }
  }
  if(r.retryExhausted){
   emit({kind:'session_recovery_triggered',session:sid??'unknown',category:r.category,
    actualAttempts:r.actualAttempts??observed,mode,recoveryMode:effRecoveryMode});
   if(effRecoveryMode==='observe'){
    emit({kind:'recovery_decision',session:sid??'unknown',recoveryMode:effRecoveryMode,action:'OBSERVE_ONLY',reason:r.reason});
   }else if(effRecoveryMode==='manual'){
    const scopeBind=sessionScopeFor(sid);
    // V15R-02/03: Resolve authoritative claimed task & owner_epoch >= 1 from SQLite (never hardcode ownerEpoch=0!).
    const authTask=(coord?.enabled&&sid&&typeof coord.lookupActiveTaskForSession==='function')
     ?coord.lookupActiveTaskForSession(sid):null;
    const goalId=authTask?.goal_id??scopeBind.goalId;
    const taskId=authTask?.task_id??scopeBind.taskId;
    const ownerEpoch=Number.isInteger(authTask?.owner_epoch)?authTask.owner_epoch:0;
    const reqWorktreeId=authTask?.worktree_id??effWorktreeId;
    const idemRid=sid
     ?`rec_${createHash('sha256').update(JSON.stringify([hostId,sid,taskId??'',ownerEpoch,r.category??'',r.actualAttempts??observed])).digest('hex').slice(0,12)}`
     :null;
    let persisted=null;
    if(coord?.enabled&&sid&&typeof coord.createRecoveryRequest==='function'){
     persisted=coord.createRecoveryRequest({
      sessionId:sid,
      failureCategory:r.category??'PROVIDER_TRANSPORT_ERROR',
      recoveryMode:'manual',
      goalId,
      taskId,
      ownerEpoch,
      worktreeId:reqWorktreeId,
      recoveryId:idemRid,
     });
    }
    const durableStatus=persisted?.status??(coord?.enabled?'DEGRADED':'UNAVAILABLE');
    const persistedOk=['WAIT_APPROVAL','IDEMPOTENT_REPLAY'].includes(durableStatus);
    const durableAction=persistedOk?'WAIT_APPROVAL':(coord?.enabled?'BLOCKED':'WAIT_APPROVAL');
    emit({kind:'recovery_decision',session:sid??'unknown',recoveryMode:effRecoveryMode,
     action:durableAction,reason:r.reason,category:r.category??null,durableRequestRequired:true,
     recoveryId:persisted?.recovery?.recovery_id??idemRid,taskId,goalId,ownerEpoch,
     durableStatus,persistedInCoord:persistedOk});
   }else if(effRecoveryMode==='auto'){
    const fencingEnforced=effOwnershipMode==='enforce'&&Boolean(ownership);
    if(!(mode==='enforce'&&fencingEnforced&&recovery?.available)){
     emit({kind:'recovery_decision',session:sid??'unknown',recoveryMode:effRecoveryMode,action:'BLOCKED',
      reason:!fencingEnforced?'MISSING_OWNERSHIP_FENCING':!recovery?.available?'MISSING_VERIFIED_RECOVERY_BRIDGE':'RUNTIME_NOT_ENFORCE'});
    }
    if(mode==='enforce'&&fencingEnforced&&recovery&&sid){
     await enqueueRecovery('request',{
      session:sid,reason:r.reason,category:r.category,actualAttempts:r.actualAttempts??observed,
     });
     const eventId=terminalEvents.get(sid);
     if(eventId)enqueueRecovery('terminal',{session:sid,eventId});
    }
   }
  }
 });
 // Omit unconsumed high-frequency session.usage.updated to keep event stream lean.
 const types=['session.step.ended','session.step.failed','session.execution.started','session.execution.succeeded','session.execution.failed','session.execution.interrupted','session.created','session.deleted','session.compaction.ended','session.compaction.failed'];
 const stream=ctx.event.subscribe({types,signal:abort.signal});
 void (async()=>{
  try{
   for await(const e of stream){
    if(abort.signal.aborted)break;
    if(typeof e.id!=='string'||seen.has(e.id))continue;
    seen.add(e.id);
    if(seen.size>MAX_SEEN_EVENTS){seen.delete(seen.values().next().value);}
    const d=e.data??{},session=d.sessionID??d.info?.id;
    if(typeof session!=='string'){emit({kind:'event_schema_unknown',type:e.type,keys:Object.keys(d)});continue;}
    emit({kind:'host_event',type:e.type,session,id:e.id});
    if(e.type==='session.created'){
     const parentID=d.parentID??d.info?.parentID??null;
     if(parentID)sessionParents.set(session,parentID);
     const role=d.agent??d.info?.agent;
     const regMode=(!parentID&&chiefMode==='monitor')?'monitor':'execution';
     syncAuthoritativeIdentity(session,{
      rawAgent:role??null,source:'session.created',eventType:e.type,eventId:e.id,
      parentID,modeOverride:regMode,status:'IDLE',forceRegister:true,
     });
     if(ownership){
      try{
       const candidates=parentID&&role&&dispatches?dispatches.list().filter(rec=>
        rec.parent_session_id===parentID&&rec.agent===role
        &&['DISPATCHING','DISPATCH_UNKNOWN'].includes(rec.state)
        &&!rec.child_session_id):[];
       // Strict dispatch enforce mode requires an explicit host dispatchID receipt;
       // in observe dispatch mode (e.g. OpenCode 2.5.0 synchronous subagent where session.created lacks dispatchID),
       // bind cleanly only when there is a single unambiguous in-flight DISPATCHING attempt for (parentID, role).
       const bound=candidates.find(rec=>d.dispatchID===rec.dispatch_id)
        ??(effDispatchMode==='observe'&&candidates.length===1&&candidates[0].state==='DISPATCHING'?candidates[0]:null);
       if(bound){
        ownership.bindOwner(bound.task_id,{parentSession:parentID,session,role,dispatchId:bound.dispatch_id});
        dispatches.transition(bound.dispatch_id,'RUNNING',{childSessionId:session});
       }else if(tasks){
        const reg=tasks.registerSession(session,{parentID,agent:role??'unknown',goalID:d.goalID??null,eventID:e.id});
        emit({kind:'task_session_registered',...reg});
       }
      }catch{emit({kind:'task_guard_error',code:'STATE_UNAVAILABLE',session});}
     }
    }
    if(e.type==='session.execution.failed'||e.type==='session.execution.interrupted'){
     terminalEvents.set(session,e.id);
     requestAttempts.set(session,0);
     failedSessions.add(session);completedSessions.delete(session);
     if(pendingDeProposals.has(session)){
      const dropped=pendingDeProposals.get(session);
      pendingDeProposals.delete(session);
      emit({kind:'decision_proposal_captured',projectId:coord?.projectId??null,worktreeId:effWorktreeId??null,
       hostInstanceId:hostId,parentSession:dropped.parentSessionId,childSession:session,
       dispatchId:dropped.dispatchId,status:'REJECTED',reasonCode:'DE_FAILED_BEFORE_COMPLETION',
       nextAction:'inspect_de_failure_do_not_activate'});
     }
     sendHeartbeat(session,'BLOCKED',{force:true});
     ingestEventsIfNeeded({force:true});
     // Backfill dispatch ledger when session fails and no automatic recovery is active
     if(!recovery?.available)syncDispatchLifecycle(session,'DISPATCH_FAILED',e.type);
     // terminal() already handles both oldSession advancement and newSession failure confirmation.
     enqueueRecovery('terminal',{session,eventId:e.id});
    }
    if(e.type==='session.execution.started'){
     terminalEvents.delete(session);
     completedSessions.delete(session);failedSessions.delete(session);
     stepActiveStart.set(session,now());
     if(d.agent??d.info?.agent){
      syncAuthoritativeIdentity(session,{
       rawAgent:d.agent??d.info?.agent,source:'session.execution.started',eventType:e.type,eventId:e.id,status:'RUNNING',
      });
     }
     sendHeartbeat(session,'RUNNING',{role:d.agent??d.info?.agent??null});
     syncDispatchLifecycle(session,'RUNNING',e.type);
     enqueueRecovery('reconcile',{session});
    }
    if(e.type==='session.execution.succeeded'){
     terminalEvents.delete(session);
     requestAttempts.set(session,0);
     completedSessions.add(session);failedSessions.delete(session);
     identityResolver.markTurnClosed(session);
     sendHeartbeat(session,'IDLE');
     ingestEventsIfNeeded();
     syncDispatchLifecycle(session,'COMPLETED',e.type);
     if(pendingDeProposals.has(session)){
      const pendProp=pendingDeProposals.get(session);
      pendingDeProposals.delete(session);
      try{finalizeDeProposalCapture(pendProp);}catch{}
     }
     enqueueRecovery('reconcile',{session});
    }
    if(e.type==='session.step.ended'){
     recordModel(session,d);
     const n=usage(d.tokens,cp.usageMode);
     emit({kind:'context',session,input:n,usageMode:cp.usageMode,action:classify(n,d.agent,cp)});
     if(d.agent){
      syncAuthoritativeIdentity(session,{
       rawAgent:d.agent,source:'session.step.ended',eventType:e.type,eventId:e.id,status:'IDLE',
      });
     }
     identityResolver.markTurnClosed(session);
     sendHeartbeat(session,'IDLE',{role:d.agent??null});
     ingestEventsIfNeeded();
     const startedAt=stepActiveStart.get(session)??requestStartedAt.get(session)??null;
     stepActiveStart.delete(session);
     // Cap per-step active credit at 300s and track PER-SCOPE so distinct Goals never mix timers!
     const activeStepSec=Number.isFinite(startedAt)?Math.min(300,Math.max(1,Math.round((now()-startedAt)/1000))):0;
     const stepScopeKey=sessionScopeFor(session).scopeKey;
     if(activeStepSec>0)reviewActiveByScope.set(stepScopeKey,(reviewActiveByScope.get(stepScopeKey)??0)+activeStepSec);
     const scopeAccum=reviewActiveByScope.get(stepScopeKey)??0;
     if(scopeAccum>0&&chiefMode!=='monitor'&&effReviewMode!=='off'&&coord?.enabled){
      const tickRes=triggerReviewEvaluation({
       session,
       scopeKeyOverride:stepScopeKey,
       trigger:'PERIODIC',
       activeDeltaSeconds:scopeAccum,
       evidenceDigest:createHash('sha256').update(JSON.stringify({session,scopeKey:stepScopeKey,eventId:e.id,input:n})).digest('hex').slice(0,16),
      });
      // Only reset accumulated active credit when tick actually succeeded (preserve across transient failures!).
      if(tickRes&&!['DISABLED','DEGRADED','BLOCKED','BLOCKED_UNVERIFIED_BRIDGE'].includes(tickRes.status)){
       reviewActiveByScope.set(stepScopeKey,0);
      }
     }
     failures.set(session,0);
     requestAttempts.set(session,0);
     requestStartedAt.delete(session);
     transportCleanup?.onSessionReset?.(session);
    }
    if(e.type==='session.step.failed'){
     // Always reset per-step attempt counter so a failed step never poisons the next turn into 0-retry exhaustion.
     requestAttempts.set(session,0);
     requestStartedAt.delete(session);
     stepActiveStart.delete(session);
     if(d.error?.type==='provider.transport'){
      const n=(failures.get(session)??0)+1;
      failures.set(session,n);
      emit({kind:'failure',code:'PROVIDER_TRANSPORT_ERROR',session,count:n,
       action:n>=config.failure.stop_after?'STOP_REVIEW':n>=config.failure.review_after?'CHANGE_STRATEGY':'CHECK_STATE'});
      if(n>=2){
       triggerReviewEvaluation({
        session,
        trigger:'FAILURE',
        issueId:`failure:${session}:provider.transport`,
        evidenceDigest:createHash('sha256').update(JSON.stringify({session,type:'provider.transport',count:n})).digest('hex').slice(0,16),
        force:true,
       });
      }
     }
    }
    if(e.type==='session.deleted'){
     if(autoCoordClaim&&coord?.enabled&&sessionCoordClaims.has(session)){
      const cl=sessionCoordClaims.get(session);
      sessionCoordClaims.delete(session);
      const rel=coord.transitionCoordTask({
       taskId:cl.taskId,nextState:'READY',ownerEpoch:cl.ownerEpoch,ownerSession:cl.ownerSession,
      });
      emit({kind:'coord_task_claim',action:'release_on_delete',taskId:cl.taskId,childSession:session,status:rel?.status??'DEGRADED'});
     }
     sendHeartbeat(session,'EXITED',{force:true});
     identityResolver.delete(session);
     explorationController.delete(session);
     ingestEventsIfNeeded({force:true});
     failures.delete(session);requestAttempts.delete(session);requestStartedAt.delete(session);
     stepActiveStart.delete(session);sessionDecisionContextBlocked.delete(session);
     sessionModels.delete(session);terminalEvents.delete(session);
     completedSessions.delete(session);failedSessions.delete(session);
     transportCleanup?.onSessionDeleted?.(session);
     syncDispatchLifecycle(session,'DISPATCH_FAILED',e.type);
    }
   }
  }catch{if(!abort.signal.aborted)emit({kind:'event_stream_failed'});}
  finally{streamHealthy=false;}
 })();
 if(transportEnabled){
  transportCleanup=await setupTransportAdapter(ctx,{
   env:transportEnv,
   policyDefaults:config.transport_adapter,
   proxyActive:isProxyActive,
   report,
   onAuditEvent:emit,
   now,
   ...transportOverrides,
  });
 }
 startupReconcile=enqueueRecovery('reconcile',{});
 emit({kind:'loaded',mode,taskMode:strict?taskMode:'disabled',strictOrchestration:strict,
  launchId:process.env.TT_LAUNCH_ID||null,
  ownershipMode:effOwnershipMode,dispatchGuardMode:effDispatchMode,recoveryMode:effRecoveryMode,
  reviewMode:effReviewMode,chiefMode,codeMode:cmPolicy.mode,hostInstanceId:hostId,worktreeId:effWorktreeId,runtimeDir:dir,
  environmentContext:envSnapshot,
  extraAgents:resolvedExtraAgents,
  unboundPolicy:tasks?.policy.unbound_policy??'disabled',
  maxRetries:rp.max_retries,version:ctx.app.version,recoveryExecutor:recovery?.available===true,
  coordEnabled:Boolean(coord?.enabled),coordProject:coord?.projectId??null,
  modelProfiles:Object.keys(mp).length,proxyActive:isProxyActive,
  transportEnabled,
  transportEngine:transportEnabled?transportCfg.engine:'disabled',
  transportStreamingMode:transportEnabled?transportCfg.streamingMode:'native',
  transportSseEndContract:transportEnabled?transportCfg.sseEndContract:null,
  transportProtocolRecovery:transportCfg.protocolRecovery,
  transportProfiles:transportEnabled?transportCfg.profiles.map(p=>({provider:p.provider,model:p.model,mode:p.mode,codec:p.codec,engine:p.engine,streamingMode:p.streamingMode})):[],
  transportWasmLoaded:isWasmLoaded(),
  transportWasmHandles:getActiveWasmHandles()});
 cleanup.transportDiagnostics=()=>transportCleanup?.diagnostics?.()??{enabled:false,activeCount:0,registeredSlots:0,hostReqIds:0,wasmHandles:getActiveWasmHandles(),wasmLoaded:isWasmLoaded()};
 return cleanup;
 }catch(e){await cleanup();throw e;}
}
