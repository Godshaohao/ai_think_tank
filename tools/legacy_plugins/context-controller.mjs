// Advisory controller: never aborts, compacts or creates sessions from an event callback.
export const defaults={capacity:600000,reserve:32000,usageMode:'unverified',profiles:{chief:[64000,100000,128000],builder:[100000,128000,160000],'decision-expert':[64000,80000,100000],verifier:[64000,100000,128000],default:[100000,128000,160000]},risk:180000};
const valid=n=>Number.isSafeInteger(n)&&n>=0;
export function policy(raw={}) {
 const p={...defaults,...raw,profiles:{...defaults.profiles,...raw.profiles}};
 if(!valid(p.capacity)||!valid(p.reserve)||p.reserve>=p.capacity||!valid(p.risk)||!p.risk||!['unverified','inclusive','exclusive'].includes(p.usageMode))throw Error('invalid policy');
 for(const a of Object.values(p.profiles))if(!Array.isArray(a)||a.length!==3||!a.every(valid)||!(0<a[0]&&a[0]<a[1]&&a[1]<a[2]))throw Error('invalid profile');
 return p;
}
export function usage(t,mode){
 if(!valid(t?.input)||t.input===0)return null;
 if(mode==='exclusive'){if(!valid(t.cache?.read)||!valid(t.cache?.write))return null;const n=t.input+t.cache.read+t.cache.write;return valid(n)?n:null;}
 return t.input;
}
export function classify(n,agent,p=policy()){
 if(!valid(n)||!n)return 'UNKNOWN';
 const [warn,checkpoint,compact]=p.profiles[agent]??p.profiles.default;
 if(n>=p.capacity-p.reserve)return 'CAPACITY_REVIEW';
 if(n>=p.risk)return 'RISK_REVIEW';
 return n>=compact?'COMPACT_AT_BOUNDARY':n>=checkpoint?'CHECKPOINT_AT_BOUNDARY':n>=warn?'OBSERVE':'CONTINUE';
}
export function createController({config={},report=()=>{}}={}){
 const p=policy(config),states=new Map();
 return async event=>{
  if(event?.type==='session.deleted'){states.delete(event.properties?.info?.id);return;}
  if(event?.type!=='message.updated')return;
  const m=event.properties?.info;
  if(m?.role!=='assistant'||!m.sessionID||!m.id||!valid(m.time?.completed)||!m.time.completed||m.error)return;
  let s=states.get(m.sessionID);if(!s){s={seen:new Set(),latest:0,recordedInput:0,unknown:0};states.set(m.sessionID,s);}
  if(s.seen.has(m.id))return;s.seen.add(m.id);
  const n=usage(m.tokens,p.usageMode);
  if(n===null)s.unknown++;else s.recordedInput+=n;
  const stale=m.time.completed<s.latest;
  if(!stale)s.latest=m.time.completed;
  report({kind:'context',session:m.sessionID,message:m.id,agent:m.agent??'unknown',input:n,usageMode:p.usageMode,recordedInput:s.recordedInput,unknown:s.unknown,stale,action:stale?'HISTORY_ONLY':classify(n,m.agent,p),automaticAction:false});
 };
}
export const ContextController=async()=>{
 const mode=process.env.THINKTANK_CONTEXT_MODE;
 if(!['observe','enforce'].includes(mode))return {};
 const report=x=>console.error('[thinktank-context-v2]',JSON.stringify(x));
 // Old enforce setting intentionally downgraded; no SDK mutation.
 const config=JSON.parse(process.env.THINKTANK_CONTEXT_POLICY||'{}');
 const handle=createController({config,report});
 report({kind:'loaded',mode:'observe',requestedMode:mode});
 return {event:async({event})=>handle(event)};
};
