// Optional legacy OpenCode hook; no provider or permission mutation.
export function assess(tool,args,limit=4096){
 if(!['write','edit','apply_patch','bash','shell'].includes(tool))return null;
 const bytes=Buffer.byteLength(JSON.stringify(args??{}),'utf8');
 return {tool,bytes,limit,allowed:bytes<=limit};
}
export const GenerationGuard=async()=>{
 const mode=process.env.THINKTANK_GENERATION_MODE;
 if(!['observe','enforce'].includes(mode))return {};
 return {'tool.execute.before':async(input,output)=>{
  const result=assess(input.tool,output.args);
  if(!result||result.allowed)return;
  const message=`Generation guard: ${result.tool} arguments ${result.bytes} bytes exceed ${result.limit}. Split into independently verifiable operations; do not retry identical arguments.`;
  if(mode==='enforce')throw new Error(message);
  console.error(message);
 }};
};
