// Opt-in legacy hook adapter. No provider calls, permissions changes or DB writes.
import {mkdir,writeFile,appendFile} from 'node:fs/promises';
import {join} from 'node:path';
import {randomUUID} from 'node:crypto';
export function bounded(text,limit,reference){
 const b=Buffer.from(text); if(b.length<=limit)return text;
 const marker=`\n[guard: ${b.length} bytes; evidence ${reference}]\n`;
 const n=Math.max(0,Math.floor((limit-Buffer.byteLength(marker)-8)/2));
 return b.subarray(0,n).toString('utf8').replace(/\uFFFD$/,'')+marker+b.subarray(b.length-n).toString('utf8').replace(/^\uFFFD/,'');
}
export const RuntimeGuard=async ({directory})=>{
 const mode=process.env.THINKTANK_GUARD_MODE;
 if(!['observe','enforce'].includes(mode))return {};
 const root=join(directory,'.thinktank','runtime-local');
 await mkdir(root,{recursive:true,mode:0o700});
 const log=async data=>appendFile(join(root,'events.jsonl'),JSON.stringify({at:new Date().toISOString(),...data})+'\n',{mode:0o600});
 await log({kind:'loaded',mode});
 return {'tool.execute.after':async(input,output)=>{
   if(!['shell','bash','read','grep','glob'].includes(input.tool)||typeof output.output!=='string')return;
   const limit=input.tool==='read'?8192:4096;const bytes=Buffer.byteLength(output.output);
   if(bytes<=limit)return;
   if(mode==='observe'){await log({kind:'oversize',tool:input.tool,session:input.sessionID,bytes,limit});return;}
   const name=randomUUID()+'.log';
   await writeFile(join(root,name),output.output,{flag:'wx',mode:0o600});
   const clipped=bounded(output.output,limit,`.thinktank/runtime-local/${name}`);
   if(Buffer.byteLength(clipped)>limit)throw Error('guard output budget exceeded');
   await log({kind:'clipped',tool:input.tool,session:input.sessionID,bytes,limit,reference:name});
   output.output=clipped;
 }};
};
