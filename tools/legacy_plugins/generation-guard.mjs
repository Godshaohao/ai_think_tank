// Post-generation argument guard. No model or permission mutation.
const KiB=1024;
export const defaults=Object.freeze({write:[8,16,32],edit:[8,16,32],apply_patch:[16,32,64],shell:[4,8,16],bash:[4,8,16]});
export function policy(raw={}){
 if(!raw||typeof raw!=='object'||Array.isArray(raw))throw Error('invalid policy');
 const p={};for(const k of Object.keys(raw))if(!Object.hasOwn(defaults,k))throw Error('unknown tool '+k);
 for(const [k,v] of Object.entries(defaults)){const a=raw[k]??v;if(!Array.isArray(a)||a.length!==3||!a.every(n=>Number.isSafeInteger(n)&&n>0&&n<=1024)||!(a[0]<a[1]&&a[1]<a[2]))throw Error('invalid budget '+k);p[k]=a.map(n=>n*KiB);}return p;
}
const size=s=>typeof s==='string'?Buffer.byteLength(s,'utf8'):null;
export function assess(tool,args,p=policy()){
 if(!Object.hasOwn(p,tool))return null;
 const bytes=Buffer.byteLength(JSON.stringify(args??{}),'utf8');
 const [observe,split,limit]=p[tool];
 const contentBytes=size(tool==='write'?args?.content:tool==='edit'?args?.newString:tool==='apply_patch'?args?.patchText:args?.command);
 return {tool,bytes,contentBytes,oldBytes:tool==='edit'?size(args?.oldString):null,observe,split,limit,allowed:bytes<=limit,action:bytes>limit?'BLOCK':bytes>=split?'SPLIT_RECOMMENDED':bytes>=observe?'OBSERVE':'CONTINUE'};
}
export const GenerationGuard=async()=>{
 const mode=process.env.THINKTANK_GENERATION_MODE;
 if(!['observe','enforce'].includes(mode))return {};
 const p=policy(JSON.parse(process.env.THINKTANK_GENERATION_POLICY||'{}'));
 console.error('[thinktank-generation-v2]',JSON.stringify({kind:'loaded',mode,policy:p}));
 return {'tool.execute.before':async(input,output)=>{
  const r=assess(input.tool,output.args,p);if(!r||r.action==='CONTINUE')return;
  console.error('[thinktank-generation-v2]',JSON.stringify({...r,session:input.sessionID??null,mode}));
  if(mode==='enforce'&&!r.allowed)throw Error(`Generation guard: ${r.tool} arguments ${r.bytes} bytes exceed ${r.limit}. Split by logical unit; do not retry identical arguments.`);
 }};
};
