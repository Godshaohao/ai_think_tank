import assert from 'node:assert/strict';import {classify,createController,ContextController} from '../tools/context-controller.mjs';
for(const [n,a] of [[undefined,'UNKNOWN'],[31999,'CONTINUE'],[32000,'WARN'],[48000,'CHECKPOINT'],[64000,'PAUSE']])assert.equal(classify(n),a);
const calls=[],logs=[];const h=createController({mode:'enforce',abort:async id=>calls.push(id),report:x=>logs.push(x)});
const e=(id,n,s='a',time=1)=>({type:'message.updated',properties:{info:{role:'assistant',id,sessionID:s,time:{completed:time},tokens:{input:n}}}});
await h(e('1',64000));await h(e('1',64000));await h(e('2',70000,'a',2));await h(e('3',70000,'b'));assert.deepEqual(calls,['a','b']);await h(e('4',0,'c'));assert.equal(logs.at(-1).kind,'usage_unknown');await h(e('5',1000,'a',3));await h(e('6',64000,'a',4));assert.deepEqual(calls,['a','b','a']);
const o=createController({abort:async()=>assert.fail('observe abort')});await o(e('1',64000));delete process.env.THINKTANK_CONTEXT_MODE;assert.deepEqual(await ContextController({}),{});console.log('PASS context thresholds, dedup, session isolation, rearm, unknown, observe, disabled');
