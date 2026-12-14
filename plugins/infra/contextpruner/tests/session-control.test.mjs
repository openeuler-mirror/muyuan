import test from 'node:test';
import assert from 'node:assert/strict';
import * as Schema from 'effect/Schema';
import {mkdtemp,writeFile,readFile,rm,readdir} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {createPlugin} from '../opencode/plugin.mjs';

const deferred=()=>{let resolve;const promise=new Promise(r=>{resolve=r;});return {promise,resolve};};
async function fixture(t,{gateWait,nativeWait,settings=true,effectInput=false,eventSubscription}={}) {
  const root=await mkdtemp(join(tmpdir(),'prune-switch-'));
  t.after(()=>rm(root,{recursive:true,force:true}));
  const source='def target(x):\n    return x+1\n\n'+Array.from({length:30},(_,i)=>`def unused_${i}(x):\n    return x+${i}\n\n`).join('');
  await writeFile(join(root,'sample.py'),source);
  const config=join(root,'config.json');
  if(settings)await writeFile(config,JSON.stringify({schemaVersion:1,python:'unused',tokenizer:'unused',auditRoot:join(root,'audit'),
    selector:{baseUrl:'http://fixture/v1',modelId:'fixture',apiKey:'local-test'}}));
  const hooks={session:new Map(),tool:new Map()},commands=new Map(),nativeCalls=[],paid=[],backends=[],notifications=[];
  let rpcDisposed=0;
  const toolInput={type:'object',properties:{path:{type:'string'}},required:['path'],additionalProperties:false};
  const original={output:{type:'text-page',offset:1,content:source.trimEnd()},content:[{type:'text',text:'Read file sample.py\n'+source.trimEnd().split('\n').map((l,i)=>`${i+1}: ${l}`).join('\n')}]};
  const tools=['read','shell'].map(name=>({id:name,name,description:'Native '+name,input:name==='read'?structuredClone(toolInput):
    {type:'object',properties:{command:{type:'string'}},required:['command']},execute:async(input,call)=>{
      assert.equal(input.purpose,undefined);
      nativeCalls.push({input,call});await nativeWait?.promise;return original;
    }}));
  if(effectInput)tools[0].input=effectInput===true?Schema.Struct({path:Schema.String.check(Schema.makeFilter(value=>value==='sample.py'))}):effectInput;
  const native=tools.map(x=>({...x}));
  function hook(kind,name,fn) {
    const set=hooks[kind].get(name)??new Set();hooks[kind].set(name,set);set.add(fn);
    return {dispose:()=>set.delete(fn)};
  }
  async function emit(kind,name,event) {for(const fn of [...(hooks[kind].get(name)??[])])await fn(event);return event;}
  const ctx={location:{directory:root},event:eventSubscription?{subscribe:eventSubscription}:undefined,
    rpc:{register:async()=>({dispose:()=>{rpcDisposed++;},events:{emit:async(name,data)=>notifications.push({name,...data})}})},
    command:{transform:fn=>{fn({add:command=>commands.set(command.name,command)});return {dispose:()=>commands.clear()};}},
    tool:{hook:(name,fn)=>hook('tool',name,fn),transform:fn=>{
      const before=tools.map(x=>({...x}));
      fn({list:()=>tools,update:(id,update)=>update(tools.find(x=>x.id===id))});
      return {dispose:()=>{for(let i=0;i<tools.length;i++)Object.assign(tools[i],before[i]);}};
    }},
    session:{hook:(name,fn)=>hook('session',name,fn)}};
  const dispose=await createPlugin(config,{
    gateFetch:async(_url,{signal})=>{
      paid.push(signal);
      if(gateWait)await Promise.race([gateWait.promise,new Promise((_,reject)=>signal.addEventListener('abort',()=>reject(signal.reason),{once:true}))]);
      return Response.json({choices:[{finish_reason:'stop',message:{content:'{"prune":true}'}}]});
    },
    createBackend:options=>{
      const state={preflights:0,prunes:0,closed:0,options};backends.push(state);
      return {preflightCaptured:async()=>{state.preflights++;return {eligible:true,candidate_count:30,unit_count:30,removable_tokens:500};},
        pruneCaptured:async()=>{state.prunes++;throw Error('Fixture keeps native output');},close:async()=>{state.closed++;}};
    },
  }).setup(ctx);
  t.after(()=>dispose?.());
  let count=0;
  return {root,commands,tools,native,paid,backends,nativeCalls,original,dispose,emit,notifications,rpcDisposed:()=>rpcDisposed,
    command:(mode,sessionID='a')=>commands.get('prune').execute({sessionID,prompt:{text:mode}}),
    context:async(sessionID='a')=>emit('session','context',{sessionID,system:[],messages:[{id:'user-1',role:'user',content:'Inspect target'}],
      tools:Object.fromEntries(tools.map(x=>[x.name,{description:x.description,input:structuredClone(x.input)}]))}),
    invoke:async(input={path:'sample.py'},sessionID='a')=>{
      // OpenCode decodes with its registered schema before execute.before.
      const decoded=Object.fromEntries(Object.entries(input).filter(([key])=>Object.hasOwn(tools[0].input.properties,key)));
      const event={tool:'read',sessionID,id:'call-'+(++count),input:decoded};
      await emit('tool','execute.before',event);
      // The optional wire field must never reach the original implementation.
      try {return await tools[0].execute(event.input,{sessionID,id:event.id,signal:new AbortController().signal});}
      finally {await emit('tool','execute.after',event);}
    },
  };
}

test('default off does not load configuration, register pruning hooks, mutate tools, or create audit',async t=>{
  const f=await fixture(t,{settings:false});
  await f.command('status');await f.command('off');
  assert.deepEqual(f.notifications,[{name:'status',sessionID:'a',enabled:false},{name:'status',sessionID:'a',enabled:false}]);
  assert.deepEqual([...f.commands.keys()],['prune']);
  assert.deepEqual(f.tools,f.native);
  const context=await f.context();assert.deepEqual(context.system,[]);
  assert.equal(context.tools.read.input.properties.purpose,undefined);
  assert.equal(await f.invoke(),f.original);
  assert.equal(f.backends.length,0);assert.equal(f.paid.length,0);
  assert.deepEqual((await readdir(f.root)).sort(),['sample.py']);
  await assert.rejects(f.command('on'),/ENOENT/);
  await f.command('status');assert.equal(f.notifications.length,3);assert.equal(f.notifications.at(-1).enabled,false);
  assert.deepEqual(f.tools,f.native);assert.deepEqual((await f.context()).system,[]);
});

test('status reports the actual session state after every command, including idempotent switches',async t=>{
  const f=await fixture(t);
  const cases=[['status','a',false],['on','a',true],['status','a',true],['on','a',true],
    ['status','b',false],['off','b',false],['off','a',false],['status','a',false],['off','a',false]];
  for(const [mode,sessionID,enabled] of cases) {
    const count=f.notifications.length;
    await f.command(mode,sessionID);
    assert.equal(f.notifications.length,count+1);
    assert.deepEqual(f.notifications.at(-1),{name:'status',sessionID,enabled});
  }
  assert.equal(f.backends.length,0);assert.equal(f.paid.length,0);
  await f.dispose();assert.equal(f.rpcDisposed(),1);
});

test('on/off is session-local, idempotent, preserves native validation and restores all hooks when last session stops',async t=>{
  const f=await fixture(t);const off=await f.context();
  await f.command('on');await f.command('on');
  assert.ok(f.tools.every(x=>!x.input.required.includes('purpose')));
  assert.deepEqual(f.tools[0].input.properties.purpose,{});
  const on=await f.context();assert.equal(on.system.length,1);assert.ok(on.tools.read.input.required.includes('purpose'));
  assert.deepEqual(await f.context('b'),{...off,sessionID:'b'});
  assert.equal(await f.invoke({path:'sample.py'},'b'),f.original);assert.equal(f.paid.length,0);
  await assert.rejects(f.invoke({path:'sample.py'}),/purpose is required/);
  await f.invoke({path:'sample.py',purpose:'Check target'});assert.equal(f.paid.length,1);
  await f.command('on','b');await f.context('b');
  await f.command('off');await f.command('off');
  assert.deepEqual(await f.context(),off);
  assert.ok((await f.context('b')).tools.read.input.required.includes('purpose'));
  assert.equal(await f.invoke(),f.original);assert.equal(f.paid.length,1);
  await f.command('off','b');assert.deepEqual(f.tools,f.native);
  assert.deepEqual(await f.context(),off);
  assert.ok(f.backends.every(x=>x.closed===1));
  await f.command('on');assert.equal((await f.context()).system.length,1);
  await f.invoke({path:'sample.py',purpose:'Check target again'});assert.equal(f.paid.length,2);
});

test('off aborts an in-flight gate, preserves native execution and does not prune after re-enable',async t=>{
  const wait=deferred();const f=await fixture(t,{gateWait:wait});
  await f.command('on');await f.context();
  const pending=f.invoke({path:'sample.py',purpose:'Check target'});
  while(!f.paid.length)await new Promise(r=>setTimeout(r,1));
  await f.command('off');await f.command('on');
  assert.ok(f.paid[0].aborted);wait.resolve();
  assert.equal(await pending,f.original);assert.equal(f.nativeCalls.length,1);
  assert.equal(f.backends[0].prunes,0);assert.equal(f.backends[0].closed,1);
});


test('failed activation rolls back hooks and leaves the native tools usable',async t=>{
  const f=await fixture(t);const config=join(f.root,'config.json');
  const settings=JSON.parse(await readFile(config,'utf8'));settings.schemaVersion=999;
  await writeFile(config,JSON.stringify(settings));
  await assert.rejects(f.command('on'),/Unsupported ContextPruner configuration/);
  assert.deepEqual(f.tools,f.native);assert.deepEqual((await f.context()).system,[]);
  assert.equal(await f.invoke(),f.original);assert.equal(f.paid.length,0);
});
