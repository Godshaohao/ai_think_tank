import assert from 'node:assert/strict';import {mkdtemp,readFile,readdir,rm} from 'node:fs/promises';import {tmpdir} from 'node:os';import {join} from 'node:path';import {RuntimeGuard} from '../tools/legacy_plugins/runtime-guard.mjs';
const directory=await mkdtemp(join(tmpdir(),'guard-'));try{
 const input={tool:'shell',sessionID:'test'};const original='中'.repeat(20000)+'END';
 delete process.env.THINKTANK_GUARD_MODE;assert.deepEqual(await RuntimeGuard({directory}),{});
 for(const mode of ['observe','enforce']){process.env.THINKTANK_GUARD_MODE=mode;const hooks=await RuntimeGuard({directory});const output={output:original};await hooks['tool.execute.after'](input,output);if(mode==='observe')assert.equal(output.output,original);else{assert(Buffer.byteLength(output.output)<=4096);assert(output.output.endsWith('END'));const root=join(directory,'.thinktank/runtime-local');const file=(await readdir(root)).find(x=>x.endsWith('.log'));assert.equal(await readFile(join(root,file),'utf8'),original);}}
 console.log('PASS: disabled, observe, enforce, evidence preservation');
}finally{await rm(directory,{recursive:true,force:true});}
