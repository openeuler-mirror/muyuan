import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,writeFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {createPiExtension} from '../pi/extension.mjs';
import {withPurpose} from '../pi/provider-tools.mjs';
import {readWindow,sourceResult} from '../pi/native-result.mjs';
import {createPiPruner} from '../pi/pruning.mjs';

const schema={type:'object',properties:{path:{type:'string'}},required:['path']};
const wire=()=>({tools:[{type:'function',function:{name:'read',description:'Native read',parameters:structuredClone(schema)}}]});
function fixture(t,{loadConfiguration,prepareWait}={}) {
  const handlers=new Map(),commands=new Map(),notices=[],prepared=[],completed=[],states=[];
  const tools=['read','bash'].map(name=>({name,parameters:structuredClone(schema),sourceInfo:{source:'builtin'}}));
  let loads=0;
  const pi={on:(name,fn)=>handlers.set(name,fn),registerCommand:(name,command)=>commands.set(name,command),getAllTools:()=>tools,
    registerTool:()=>assert.fail('Must never register or replace tools'),setActiveTools:()=>assert.fail('Must not change active tools')};
  const contexts=new Map();
  const context=id=>{
    if(!contexts.has(id)) {
      const branch=[{type:'message',id:'user-1',message:{role:'user',content:'Inspect target'}}];
      contexts.set(id,{cwd:'/fixture',branch,sessionManager:{getSessionId:()=>id,getBranch:()=>branch},
        ui:{notify:(message,type)=>notices.push({id,message,type})}});
    }
    return contexts.get(id);
  };
  createPiExtension('/unused',{
    loadConfiguration:async()=>{loads++;return loadConfiguration?loadConfiguration():{enabled:true};},
    createPruner:async(_config,{lease})=>{
      const state={lease,closed:0};states.push(state);
      return {prepare:async(tool,args,callID,task)=>{await prepareWait?.promise;const capture={tool,args,callID,task};prepared.push(capture);return capture;},
        finish:async(capture,result)=>{completed.push({capture,result});return {content:[{type:'text',text:'selected'}]};},
        close:async()=>{state.closed++;}};
    },
  })(pi);
  const emit=(name,event={},id='a')=>handlers.get(name)?.(event,context(id));
  t.after(()=>emit('session_shutdown'));
  return {tools,notices,prepared,completed,states,context,emit,loads:()=>loads,
    command:(mode,id='a')=>commands.get('prune').handler(mode,context(id)),
    arm:(id='a')=>emit('before_provider_request',{payload:wire()},id)};
}

test('Pi starts inert, status/off do not load configuration, tools or context are untouched',async t=>{
  const f=fixture(t);const original=structuredClone(f.tools),payload=wire();
  assert.equal(await f.emit('before_provider_request',{payload}),undefined);
  await f.command('status');await f.command('off');
  assert.equal(f.loads(),0);assert.deepEqual(f.tools,original);
  const call={toolName:'read',toolCallId:'x',input:{path:'x.py',purpose:null}};
  await f.emit('tool_call',call);assert.equal(call.input.purpose,null);
  assert.equal(await f.emit('tool_result',{...call,content:[{type:'text',text:'native'}]}),undefined);
  assert.ok(f.notices.every(x=>x.message.includes('OFF')));assert.equal(f.prepared.length,0);
});

test('Pi intercepts the original call, snapshots native user task, preserves tools and isolates sessions',async t=>{
  const f=fixture(t);const original=structuredClone(f.tools);
  await f.command('on');await f.command('on');assert.equal(f.loads(),1);
  assert.ok((await f.arm()).tools[0].function.parameters.required.includes('purpose'));
  assert.equal(await f.arm('b'),undefined);assert.deepEqual(f.tools,original);
  f.context('a').branch.push({type:'message',message:{role:'assistant',content:'Not a task'}},{type:'compaction',summary:'Not a task'});
  const call={toolName:'read',toolCallId:'same',input:{path:'x.py',purpose:'Inspect target'}};
  await f.emit('tool_call',call);assert.deepEqual(call.input,{path:'x.py'});
  f.context('a').branch.push({type:'message',message:{role:'user',content:'Next task'}});
  assert.equal(await f.emit('tool_result',{...call,content:[]},'b'),undefined);
  assert.deepEqual(await f.emit('tool_result',{...call,content:[]}),{content:[{type:'text',text:'selected'}]});
  assert.equal(f.completed[0].capture.task,'Inspect target');
  await f.command('off');await f.command('status');assert.equal(f.states[0].closed,1);
  assert.equal(await f.arm(),undefined);assert.ok(f.notices.at(-1).message.includes('OFF'));
});

test('Pi off and session transitions cancel old work and new/forked sessions default off',async t=>{
  const f=fixture(t);await f.command('on');await f.arm();
  const call={toolName:'read',toolCallId:'old',input:{path:'x.py',purpose:'Inspect target'}};
  await f.emit('tool_call',call);await f.command('off');await f.command('on');
  assert.equal(await f.emit('tool_result',{...call,content:[]}),undefined);
  assert.ok(f.states[0].lease.controller.signal.aborted);
  await f.emit('session_start',{reason:'fork'},'b');assert.equal(f.states[1].closed,1);
  await f.command('status','b');assert.ok(f.notices.at(-1).message.includes('OFF'));
});

test('Pi payload changes only existing tool schemas across Chat Completions, Responses, Anthropic and Google',()=>{
  const payloads=[wire(),{tools:[{type:'function',name:'read',parameters:structuredClone(schema)}]},
    {tools:[{name:'read',input_schema:structuredClone(schema)}]},
    {config:{tools:[{functionDeclarations:[{name:'read',parametersJsonSchema:structuredClone(schema)}]}]}}];
  for(const payload of payloads) {
    const before=structuredClone(payload),changed=withPurpose(payload);
    assert.deepEqual(payload,before);assert.deepEqual([...changed.names],['read']);
    assert.match(JSON.stringify(changed.payload),/purpose/);
  }
  const noTools={messages:[]};assert.equal(withPurpose(noTools).payload,noTools);
});

test('Pi read mapping validates full, CRLF, limited and truncated native output without losing footers',()=>{
  const source=Buffer.from('a\r\nb\r\nc\r\n');
  const result=(text,args,details)=>sourceResult('read',args,{content:[{type:'text',text}],details});
  assert.equal(readWindow(result(source.toString(),{path:'x.c'}),source).body,source.toString());
  const footer='\n\n[2 more lines in file. Use offset=3 to continue.]';
  assert.equal(readWindow(result('b\r'+footer,{offset:2,limit:1}),source).footer,footer);
  const tail='\n\n[Showing lines 1-2 of 4. Use offset=3 to continue.]';
  const win=readWindow(result('a\r\nb\r'+tail,{}, {truncation:{truncated:true,outputLines:2,content:'a\r\nb\r'}}),source);
  assert.equal(win.lineCount,2);assert.equal(win.footer,tail);
  assert.equal(readWindow(result('invented',{}),source),null);
  assert.equal(sourceResult('read',{}, {content:[{type:'image',data:'x'}]}),null);
  assert.equal(sourceResult('bash',{}, {content:[{type:'text',text:'truncated'}],details:{truncation:{truncated:true}}}),null);
  assert.equal(sourceResult('bash',{}, {content:[{type:'text',text:'error'}],isError:true}),null);
});

test('Pi unknown provider declarations and conflicting purpose leave the native request untouched',()=>{
  for(const payload of [{tools:{}},{tools:[null]},{tools:[{functionDeclarations:[null]}]},
    {tools:[{type:'function',name:'read',parameters:{type:'object',properties:'unknown'}}]},
    {tools:[{type:'function',name:'read'}]},
    {tools:[{type:'function',name:'read',parameters:{...schema,required:'path'}}]},
    {tools:[{type:'function',name:'read',parameters:{...schema,properties:{purpose:{type:'number'}}}}]}]) {
    assert.equal(withPurpose(payload).payload,payload);assert.equal(withPurpose(payload).names.size,0);
  }
});
