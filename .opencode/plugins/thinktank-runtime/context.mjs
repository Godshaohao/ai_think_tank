// Advisory controller: never aborts, compacts or creates sessions from an event callback.
export const defaults={capacity:600000,reserve:32000,usageMode:'unverified',profiles:{chief:[64000,100000,128000],builder:[100000,128000,160000],'decision-expert':[64000,80000,100000],challenger:[64000,80000,100000],verifier:[64000,100000,128000],default:[100000,128000,160000]},risk:180000};
const valid=n=>Number.isSafeInteger(n)&&n>=0;
export function policy(raw={}) {
 const p={...defaults,...raw,profiles:{...defaults.profiles,...raw.profiles}};
 if(!valid(p.capacity)||!valid(p.reserve)||p.reserve>=p.capacity||!valid(p.risk)||!p.risk||p.risk>=p.capacity-p.reserve||!['unverified','inclusive','exclusive'].includes(p.usageMode))throw Error('invalid policy');
 for(const a of Object.values(p.profiles))if(!Array.isArray(a)||a.length!==3||!a.every(valid)||!(0<a[0]&&a[0]<a[1]&&a[1]<a[2]&&a[2]<p.risk))throw Error('invalid profile');
 return p;
}
export function usage(t,mode){
 if(!t||typeof t!=='object')return null;
 if(mode==='exclusive'){
  if(!valid(t.input)||!valid(t.cache?.read))return null;
  const write=t.cache?.write===undefined?0:t.cache.write;
  if(!valid(write))return null;
  const n=t.input+t.cache.read+write;
  return valid(n)&&n>0?n:null;
 }
 if(!valid(t.input)||t.input===0)return null;
 return t.input;
}
export function classify(n,agent,p=policy()){
 if(!valid(n)||!n)return 'UNKNOWN';
 const [warn,checkpoint,compact]=(typeof agent==='string'&&Object.hasOwn(p.profiles,agent))?p.profiles[agent]:p.profiles.default;
 if(n>=p.capacity-p.reserve)return 'CAPACITY_REVIEW';
 if(n>=p.risk)return 'RISK_REVIEW';
 return n>=compact?'COMPACT_AT_BOUNDARY':n>=checkpoint?'CHECKPOINT_AT_BOUNDARY':n>=warn?'OBSERVE':'CONTINUE';
}
