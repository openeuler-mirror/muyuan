import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,writeFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {EntityEngine} from '../runtime/entity-engine.mjs';
const delay=ms=>new Promise(r=>setTimeout(r,ms));
const bounded=promise=>Promise.race([promise,new Promise((_,reject)=>{const timer=setTimeout(()=>reject(Error('Test deadline exceeded')),1500);timer.unref();})]);
async function fixture(t,{startupHang=false}={}) {
  const root=await mkdtemp(join(tmpdir(),'contextpruner-worker-test-')),python=join(root,'worker');
  const code=`#!/usr/bin/env node
${startupHang?'setInterval(()=>{},1000);':`
console.log(JSON.stringify({type:'ready',metadata:{},budget_tokenizer:{}}));
const {createInterface}=require('node:readline');
createInterface({input:process.stdin}).on('line',line=>{
 const input=JSON.parse(line);
 if(input.op==='hang')return;
 if(input.op==='die'){process.exit(2);return;}
 if(input.op==='malformed'){console.log('broken protocol');return;}
 if(input.op==='select'){console.log(JSON.stringify({type:'model_request',id:input.id,phase:'seed'}));return;}
 console.log(JSON.stringify({type:'result',id:input.id,result:{counts:[7]}}));
});`}`;
  await writeFile(python,code,{mode:0o700});
  const engine=new EntityEngine({python,root,index:join(root,'index'),output:join(root,'audit'),tokenizerPath:'fixture'});
  t.after(async()=>{await engine.close();await rm(root,{recursive:true,force:true});});
  return engine;
}
async function active(engine) {
  const deadline=Date.now()+1500;while(!engine.worker?.active){if(Date.now()>deadline)throw Error('Worker did not become active');await delay(1);}
}
test('cancelling during worker startup rejects promptly',async t=>{
  const engine=await fixture(t,{startupHang:true}),controller=new AbortController();
  const request=assert.rejects(engine.request('count_tokens',{},undefined,controller.signal));
  await delay(20);controller.abort();await bounded(request);assert.equal(engine.child,null);
});
test('active cancellation releases the worker queue and a new generation succeeds',async t=>{
  const engine=await fixture(t),controller=new AbortController();
  const request=assert.rejects(engine.request('hang',{},undefined,controller.signal));
  await active(engine);controller.abort();await bounded(request);
  assert.deepEqual(await bounded(engine.request('count_tokens',{})),{counts:[7]});
});
test('cancelling a queued request does not terminate another active request',async t=>{
  const engine=await fixture(t),first=new AbortController(),queued=new AbortController();
  const pending=assert.rejects(engine.request('hang',{},undefined,first.signal));
  await active(engine);const child=engine.child;
  const cancelled=assert.rejects(engine.request('count_tokens',{},undefined,queued.signal));
  queued.abort();await bounded(cancelled);assert.equal(engine.child,child);
  first.abort();await bounded(pending);
  assert.deepEqual(await bounded(engine.request('count_tokens',{})),{counts:[7]});
});
for(const op of ['die','malformed'])test('worker '+op+' fails once and next request restarts',async t=>{
  const engine=await fixture(t);
  await bounded(assert.rejects(engine.request(op,{})));
  assert.equal(engine.child,null);
  assert.deepEqual(await bounded(engine.request('count_tokens',{})),{counts:[7]});
});
test('a late model response cannot be written to a replacement worker',async t=>{
  const engine=await fixture(t),controller=new AbortController();let reply,started;
  const modelStarted=new Promise(r=>{started=r;});
  const request=assert.rejects(engine.request('select',{},()=>{started();return new Promise(r=>{reply=r;});},controller.signal));
  await bounded(modelStarted);controller.abort();await bounded(request);
  assert.deepEqual(await bounded(engine.request('count_tokens',{})),{counts:[7]});
  reply({keep_all:true});await delay(10);
  assert.deepEqual(await bounded(engine.request('count_tokens',{})),{counts:[7]});
});

test('worker failure cancels the outstanding selector request',async t=>{
 const engine=await fixture(t);let started;
 const ready=new Promise(resolve=>{started=resolve;});
 let modelSignal;
 const request=assert.rejects(engine.request('select',{},(_message,signal)=>{
   modelSignal=signal;started();return new Promise((_resolve,reject)=>signal.addEventListener('abort',()=>reject(signal.reason),{once:true}));
 }));
 await bounded(ready);engine.child.kill('SIGKILL');await bounded(request);
 assert.ok(modelSignal.aborted);
 assert.deepEqual(await bounded(engine.request('count_tokens',{})),{counts:[7]});
});

test('aborting after a completed request cannot cancel the next queued request', async () => {
  const engine = new EntityEngine({});
  const worker = {ready: Promise.resolve(), failed: false, controller: new AbortController(), reject() {}};
  engine.worker = worker;
  engine.send = (_worker, value) => queueMicrotask(() => engine.receive(worker,
    {type: 'result', id: value.id, result: value.op}));
  const controller = new AbortController();
  const first = engine.request('first', {}, undefined, controller.signal);
  const second = engine.request('second', {});
  await first;
  controller.abort(new Error('Completed request cancelled'));
  assert.equal(await second, 'second');
  assert.equal(worker.failed, false);
  await engine.close();
});
