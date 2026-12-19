// Legacy event adapter candidate. Counts surfaced errors, not hidden provider retries.
export function isTransport(error){
  const s=[error?.name,error?.data?.message,error?.message,error?.data?.code].filter(x=>typeof x==='string').join(' ');
  return /ECONNRESET|socket connection was closed unexpectedly|connection lost while reading the response/i.test(s);
}
export function createBreaker({mode='observe',abort,report=()=>{},threshold=3}={}){
  const states=new Map();
  return async function handle(event){
    if(event?.type==='session.deleted'){states.delete(event.properties?.info?.id);return;}
    // Only completed assistant messages have stable IDs. session.error is telemetry only.
    if(event?.type==='session.error'){if(isTransport(event.properties?.error))report({kind:'unattributed_transport',session:event.properties?.sessionID});return;}
    if(event?.type!=='message.updated')return;
    const m=event.properties?.info;
    if(m?.role!=='assistant'||!m.sessionID||!m.id||!m.time?.completed)return;
    let s=states.get(m.sessionID);
    if(!s){s={seen:new Set(),count:0,open:false,last:0};states.set(m.sessionID,s);}
    if(s.seen.has(m.id)||m.time.completed<s.last)return;
    s.seen.add(m.id);s.last=m.time.completed;
    if(!m.error){if(m.finish==='stop'||m.finish==='tool-calls'){s.count=0;s.open=false;report({kind:'reset',session:m.sessionID});}return;}
    if(!isTransport(m.error))return;
    s.count++;report({kind:'failure',session:m.sessionID,count:s.count,action:s.count>=threshold?'STOP':s.count===2?'CHANGE_STRATEGY':'CHECK_STATE'});
    if(s.count>=threshold&&!s.open){s.open=true;if(mode==='enforce'){
      try{if(!abort)throw Error('abort unavailable');await abort(m.sessionID);report({kind:'abort_requested',session:m.sessionID});}
      catch{report({kind:'abort_failed',session:m.sessionID});}
    }}
  };
}
export const FailureBreaker=async ({client})=>{
  const mode=process.env.THINKTANK_FAILURE_MODE;
  if(!['observe','enforce'].includes(mode))return {};
  const report=x=>console.error('[thinktank-failure]',JSON.stringify(x));
  const abort=typeof client?.session?.abort==='function'?async id=>{const r=await client.session.abort({path:{id}});if(r?.error||r?.data===false)throw Error('abort rejected');}:undefined;
  report({kind:'loaded',mode,abortAvailable:!!abort});
  const handle=createBreaker({mode,abort,report});return {event:async ({event})=>handle(event)};
};
