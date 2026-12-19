// Post-generation argument guard. No model or permission mutation.
const KiB=1024;
export const defaults=Object.freeze({write:[8,16,32],edit:[8,16,32],apply_patch:[16,32,64],shell:[4,8,16],bash:[4,8,16]});
export function policy(raw={}){
 if(!raw||typeof raw!=='object'||Array.isArray(raw))throw Error('invalid policy');
 const p={};for(const k of Object.keys(raw))if(!Object.hasOwn(defaults,k))throw Error('unknown tool '+k);
 for(const [k,v] of Object.entries(defaults)){const a=raw[k]??v;if(!Array.isArray(a)||a.length!==3||!a.every(n=>Number.isSafeInteger(n)&&n>0&&n<=1024)||!(a[0]<a[1]&&a[1]<a[2]))throw Error('invalid budget '+k);p[k]=a.map(n=>n*KiB);}return p;
}
const size=s=>typeof s==='string'?Buffer.byteLength(s,'utf8'):null;
function safeSerializeBytes(args){
 try{
  const serialized=JSON.stringify(args??{});
  return typeof serialized==='string'?Buffer.byteLength(serialized,'utf8'):0;
 }catch{
  return Buffer.byteLength(String(args),'utf8');
 }
}
export function assess(tool,args,p=policy()){
 if(!Object.hasOwn(p,tool))return null;
 const bytes=safeSerializeBytes(args);
 const [observe,split,limit]=p[tool];
 const contentBytes=size(tool==='write'?args?.content:tool==='edit'?args?.newString:tool==='apply_patch'?args?.patchText:args?.command);
 return {tool,bytes,contentBytes,oldBytes:tool==='edit'?size(args?.oldString):null,observe,split,limit,allowed:bytes<=limit,action:bytes>limit?'BLOCK':bytes>=split?'SPLIT_RECOMMENDED':bytes>=observe?'OBSERVE':'CONTINUE'};
}
