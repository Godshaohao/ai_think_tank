import assert from 'node:assert/strict';
import {assess,policy,GenerationGuard} from '../tools/legacy_plugins/generation-guard.mjs';
assert.equal(assess('read',{}),null);
assert.equal(assess('write',{content:'x'.repeat(5000)}).allowed,true);
assert.equal(assess('write',{content:'中'.repeat(3000)}).contentBytes,9000);
assert.equal(assess('write',{content:'x'.repeat(9000)}).action,'OBSERVE');
assert.equal(assess('write',{content:'x'.repeat(17000)}).action,'SPLIT_RECOMMENDED');
assert.equal(assess('write',{content:'x'.repeat(33000)}).allowed,false);
assert.equal(assess('edit',{oldString:'x'.repeat(10000),newString:'y'.repeat(10000)}).allowed,true);
assert.equal(assess('apply_patch',{patchText:'x'.repeat(41046)}).allowed,true);
assert.equal(assess('shell',{command:'x'.repeat(17000)}).allowed,false);
assert.equal(assess('write',{content:'x'.repeat(1024)},policy({write:[1,2,3]})).action,'OBSERVE');
assert.throws(()=>policy({write:[4,2,8]}));assert.throws(()=>policy({foo:[1,2,3]}));
for(const tool of Object.keys(policy())){const cap=policy()[tool][2];const overhead=Buffer.byteLength(JSON.stringify({content:''}));assert.equal(assess(tool,{content:'x'.repeat(cap-overhead)}).allowed,true);assert.equal(assess(tool,{content:'x'.repeat(cap-overhead+1)}).allowed,false);}
delete process.env.THINKTANK_GENERATION_MODE;assert.deepEqual(await GenerationGuard(),{});
delete process.env.THINKTANK_GENERATION_POLICY;
for(const mode of ['observe','enforce']){process.env.THINKTANK_GENERATION_MODE=mode;const h=(await GenerationGuard())['tool.execute.before'];await h({tool:'write'},{args:{content:'x'.repeat(5000)}});const call=()=>h({tool:'write'},{args:{content:'x'.repeat(33000)}});if(mode==='observe')await call();else await assert.rejects(call,/exceed/);}
console.log('PASS: thresholds, UTF-8, exact boundaries, overrides, modes');
