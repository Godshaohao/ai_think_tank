// Legacy event adapter candidate. No DB writes. Usage is retrospective, not preflight.
export function classify(tokens) {
  if (!Number.isSafeInteger(tokens) || tokens < 0) return 'UNKNOWN';
  return tokens >= 64000 ? 'PAUSE' : tokens >= 48000 ? 'CHECKPOINT' : tokens >= 32000 ? 'WARN' : 'CONTINUE';
}
export function createController({mode='observe', abort, report=()=>{}}={}) {
  const states=new Map();
  return async function handle(event) {
    if(event?.type==='session.deleted'){states.delete(event.properties?.info?.id);return;}
    if(event?.type!=='message.updated')return;
    const m=event.properties?.info;
    if(m?.role!=='assistant'||!m.sessionID||!m.id||!m.time?.completed||m.error)return;
    const t=m.tokens?.input;
    if(!Number.isSafeInteger(t)||t<=0){report({kind:'usage_unknown',session:m.sessionID});return;}
    const old=states.get(m.sessionID);
    if(old?.id===m.id || (old && m.time.completed<old.completed))return;
    const action=classify(t);
    states.set(m.sessionID,{id:m.id,completed:m.time.completed,action});
    report({kind:'context',session:m.sessionID,message:m.id,input:t,action});
    if(mode==='enforce'&&action==='PAUSE'&&old?.action!=='PAUSE'){
      try {if(!abort)throw Error('abort unavailable');await abort(m.sessionID);report({kind:'abort_requested',session:m.sessionID});}
      catch {report({kind:'abort_failed',session:m.sessionID});}
    }
  };
}
export const ContextController=async ({client})=>{
  const mode=process.env.THINKTANK_CONTEXT_MODE;
  if(!['observe','enforce'].includes(mode))return {};
  const report=x=>console.error('[thinktank-context]',JSON.stringify(x));
  const abort=typeof client?.session?.abort==='function'?async id=>{const r=await client.session.abort({path:{id}});if(r?.error||r?.data===false)throw Error('abort rejected');}:undefined;
  report({kind:'loaded',mode,abortAvailable:!!abort});
  const handle=createController({mode,abort,report});
  return {event:async ({event})=>handle(event)};
};
