import assert from 'node:assert/strict';
import {assess,GenerationGuard} from '../tools/generation-guard.mjs';
assert.equal(assess('read',{}),null);
assert.equal(assess('write',{content:'中'.repeat(2000)}).allowed,false);
assert.equal(assess('edit',{newString:'x'}).allowed,true);
for(const tool of ['write','edit','apply_patch','bash','shell'])assert.equal(assess(tool,{payload:'x'.repeat(5000)}).allowed,false);
delete process.env.THINKTANK_GENERATION_MODE;assert.deepEqual(await GenerationGuard(),{});
process.env.THINKTANK_GENERATION_MODE='observe';let h=await GenerationGuard();await h['tool.execute.before']({tool:'write'},{args:{content:'x'.repeat(5000)}});
process.env.THINKTANK_GENERATION_MODE='enforce';h=await GenerationGuard();await assert.rejects(()=>h['tool.execute.before']({tool:'write'},{args:{content:'x'.repeat(5000)}}),/exceed/);await h['tool.execute.before']({tool:'write'},{args:{content:'ok'}});console.log('PASS: assessment, disabled, observe, enforce');
