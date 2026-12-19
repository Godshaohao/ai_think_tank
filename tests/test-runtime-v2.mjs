import assert from 'node:assert/strict';import {mkdtempSync,readFileSync,readdirSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';import {setupRuntime} from '../.opencode/plugins/thinktank-runtime/runtime.mjs';
const root=mkdtempSync(join(tmpdir(),'tt-v2-'));let hooks={},disposed=0,events=[];const domain={hook:async(n,f)=>{hooks[n]=f;return {dispose:async()=>{disposed++}}}};const ctx={app:{version:'2.5.0'},location:{directory:root},tool:domain,session:domain,event:{async *subscribe(){yield {id:'1',type:'session.step.ended',data:{sessionID:'s',agent:'chief',tokens:{input:128000}}};yield {id:'1',type:'session.step.ended',data:{sessionID:'s',tokens:{input:128000}}};}}};
try{assert.equal(await setupRuntime(ctx,{mode:'disabled'}),undefined);let stop=await setupRuntime(ctx,{mode:'observe',report:x=>events.push(x)});let e={tool:'write',input:{content:'x'.repeat(40000)}};await hooks['execute.before'](e);assert(events.some(x=>x.action==='BLOCK'));await stop();assert.equal(disposed,7);hooks={};stop=await setupRuntime(ctx,{mode:'enforce',report:x=>events.push(x)});await hooks['execute.before']({tool:'write',input:{content:'x'.repeat(5000)}});await assert.rejects(async()=>hooks['execute.before'](e),/split/);let raw='中'.repeat(14000)+'END';let out={tool:'bash',status:'completed',result:{content:[{type:'text',text:raw}],metadata:{exit:7}}};await hooks['execute.after'](out);assert(Buffer.byteLength(out.result.content[0].text)<=4096);assert(out.result.content[0].text.endsWith('END'));assert.equal(out.result.metadata.exit,7);let dir=join(root,'.thinktank/runtime-v2');assert.equal(JSON.parse(readFileSync(join(dir,readdirSync(dir)[0]),'utf8'))[0].text,raw);let mixed={tool:'read',status:'completed',result:{content:[{type:'file',uri:'file:///x'}]}};await hooks['execute.after'](mixed);assert.equal(mixed.result.content[0].type,'file');let retry={attempt:3,error:{status:503},decision:{retry:true,delay:1}};await hooks.retry(retry);assert.equal(retry.decision.retry,false);await stop();assert(events.some(x=>x.action==='COMPACT_AT_BOUNDARY'));assert.equal(events.filter(x=>x.kind==='context').length,2);await assert.rejects(()=>setupRuntime({...ctx,app:{version:'1.0'}},{mode:'observe'}),/version/);console.log('PASS: disabled, observe, enforce, V2 registration, dedup, UTF8 evidence, metadata, retry, cleanup, version');}finally{rmSync(root,{recursive:true,force:true});}

async function checkOverflow(options, reason, kind, policy) {
  const workspace = mkdtempSync(join(tmpdir(), 'tt-v2-overflow-'));
  const reports = [];
  const config = JSON.parse(readFileSync(
    new URL('../.opencode/plugins/thinktank-runtime/policy.json', import.meta.url), 'utf8',
  ));
  if (policy) config.output_overflow_policy = policy;
  let cleanup;
  try {
    cleanup = await setupRuntime({...ctx, location: {directory: workspace}}, {
      mode: 'enforce', config, report: event => reports.push(event), ...options,
    });
    const raw = 'START' + '中'.repeat(5000) + 'END';
    const event = {tool: 'bash', status: 'completed', result: {content: raw, metadata: {exit: 7}}};
    await hooks['execute.after'](event);
    const {content, metadata} = event.result;
    assert(reports.some(report => report.kind === kind));
    if (policy === 'passthrough') {
      assert.equal(content, raw);
    } else {
      assert(Buffer.byteLength(content) <= config.output.bash);
      assert(content.startsWith('START'));
      assert(content.endsWith('END'));
      assert(content.includes(`[omitted; evidence_not_saved: ${reason}]`));
    }
    assert.equal(metadata.exit, 7);
    assert.deepEqual(readdirSync(join(workspace, '.thinktank/runtime-v2')), []);
  } finally {
    await cleanup?.();
    rmSync(workspace, {recursive: true, force: true});
  }
}

await checkOverflow({quota: 10}, 'quota_exceeded', 'quota_exceeded');
await checkOverflow({
  writeEvidence() {
    throw Object.assign(new Error('read-only filesystem'), {code: 'EROFS'});
  },
}, 'write_failed', 'output_preservation_failed');
await checkOverflow({quota: 10}, 'quota_exceeded', 'quota_exceeded', 'passthrough');
console.log('PASS: quota exhaustion, read-only evidence failure, explicit passthrough');
