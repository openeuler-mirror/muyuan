import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,writeFile,rm,readdir,mkdir,readFile} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {createServer} from 'node:net';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {capture,commandMode,deliverable,successfulOutput} from '../codex/native.mjs';
import {handle} from '../codex/hook.mjs';
import {createPiPruner} from '../pi/pruning.mjs';
const row=payload=>({type:'response_item',payload});
const call={type:'function_call',name:'exec_command',call_id:'call',arguments:JSON.stringify({cmd:'cat sample.py',workdir:'/project'})};
const event={tool_use_id:'call',cwd:'/other',tool_input:{command:'cat sample.py'}};
const plan=row({type:'message',role:'assistant',content:[{type:'output_text',text:'Inspect dependencies'}]});

test('Codex compact preserves the active service and state; other lifecycle events reset them', async t => {
  const root = await mkdtemp(join(tmpdir(), 'codex-compact-'));
  t.after(() => rm(root, {recursive:true, force:true}));
  const socket = join(root, 'service.sock'), requests = [];
  const server = createServer(connection => connection.on('data', data => {
    requests.push(JSON.parse(data.toString()));
    connection.end(JSON.stringify({value:true}) + '\n');
  }));
  await new Promise(resolve => server.listen(socket, resolve));
  t.after(() => new Promise(resolve => server.close(resolve)));
  const session_id = 'one';
  const path = join(root, 'state', createHash('sha256').update(session_id).digest('hex') + '.json');
  await mkdir(join(root, 'state'));
  const record = JSON.stringify({socket});
  await writeFile(path, record);
  const send = event => handle(root, {session_id, ...event});
  await send({hook_event_name:'SessionStart', source:'compact'});
  assert.equal(await readFile(path, 'utf8'), record);
  assert.deepEqual(requests, []); // The service retaining the ledger was never stopped.
  assert.match((await send({hook_event_name:'UserPromptSubmit', prompt:'/prune/status'})).reason, /ON/);
  for (const source of ['startup', 'resume', 'clear', 'fork']) {
    await writeFile(path, record);
    await send({hook_event_name:'SessionStart', source});
    assert.equal(requests.at(-1).action, 'stop');
    await assert.rejects(readFile(path), {code:'ENOENT'});
  }
  await send({hook_event_name:'SessionStart', source:'compact'});
  assert.match((await send({hook_event_name:'UserPromptSubmit', prompt:'/prune/status'})).reason, /OFF/);
  await assert.rejects(readFile(path), {code:'ENOENT'});
});

test('Codex extracts native call purpose and cwd without adding arguments or crossing previous results',()=>{
  assert.deepEqual(capture([plan,row(call)],event),{purpose:'Inspect dependencies',args:{command:'cat sample.py',workdir:'/project'},nativeName:'exec_command'});
  assert.equal(capture([plan,row({type:'function_call_output'}),row(call)],event),null);
  assert.equal(capture([row(call)],event),null);
  assert.equal(capture([plan,row({...call,type:'custom_tool_call',name:'exec'})],event),null);
  assert.equal(capture([plan,row(call)],{...event,tool_input:{command:'cat different.py'}}),null);
});
test('Codex controls are exact commands and feedback respects the host byte bound',()=>{
  for(const mode of ['on','off','status'])assert.equal(commandMode('/prune/'+mode),mode);
  assert.equal(commandMode('/prune on'),'on');assert.equal(commandMode('/prune/on and do work'),undefined);
  assert.ok(deliverable('a'.repeat(2000)));assert.equal(deliverable('汉'.repeat(1000)),false);
});
test('Codex default off and status touch no connection config, parsers or audit and skip subagents',async t=>{
  const dir=await mkdtemp(join(tmpdir(),'codex-off-'));t.after(()=>rm(dir,{recursive:true,force:true}));
  for(const hook_event_name of ['SessionStart','PreToolUse','PostToolUse','Stop','SessionEnd'])
    assert.equal(await handle(dir,{session_id:'one',hook_event_name}),null);
  for(const mode of ['off','status'])assert.ok((await handle(dir,{session_id:'one',hook_event_name:'UserPromptSubmit',prompt:'/prune/'+mode})).reason.includes('OFF'));
  assert.equal(await handle(dir,{session_id:'one',agent_id:'child',hook_event_name:'UserPromptSubmit',prompt:'/prune/on'}),null);
  assert.deepEqual(await readdir(dir),[]);
});
test('Rejected host delivery does not protect omissions in subsequent reads',async t=>{
  const root=await mkdtemp(join(tmpdir(),'codex-budget-'));t.after(()=>rm(root,{recursive:true,force:true}));
  const source='def target():\n    return 1\n\n'+Array.from({length:35},(_,i)=>`def unused_${i}():\n    return ${i}\n\n`).join('');
  await writeFile(join(root,'sample.py'),source);
  let allow=false;const protectedRanges=[];
  const pruner=await createPiPruner({auditRoot:join(root,'audit'),selector:{modelId:'fixture'},gate:{baseUrl:'http://fixture/v1',modelId:'fixture'},preselection:{enabled:true}},
    {cwd:root,sessionID:'one',lease:{id:'a',controller:new AbortController()},canDeliver:()=>allow},{
      gateFetch:async()=>Response.json({choices:[{finish_reason:'stop',message:{content:'{"prune":true}'}}]}),
      createBackend:()=>({preflightCaptured:async()=>({eligible:true}),pruneCaptured:async(_id,_args,captured)=>{
        protectedRanges.push(captured.protectedRanges);return {content:[{type:'text',text:'selected'}],details:{entity_selection:{},pruning:{selectorCalls:1,omittedRanges:[[4,6]],reason:'pruned'}}};},close:async()=>{}})});
  t.after(()=>pruner.close());
  const captured={...await pruner.prepare('read',{path:'sample.py'},'call','task'),purpose:'Inspect'};
  const native={content:[{type:'text',text:source}]};
  assert.equal(await pruner.finish(captured,native),undefined);allow=true;
  assert.ok(await pruner.finish(captured,native));assert.deepEqual(protectedRanges,[[],[]]);
});

test('Codex accepts only successful, complete, non-streamed native output',()=>{
  const event={turn_id:'turn',tool_use_id:'call',tool_response:'source'};
  const item={type:'CommandExecution',id:'call',status:'completed',exit_code:0,source:'unified_exec_startup',aggregated_output:'source'};
  const history=patch=>[{type:'event_msg',payload:{type:'item_completed',turn_id:'turn',item:{...item,...patch}}}];
  assert.equal(successfulOutput(history({}),event),true);
  for(const patch of [{exit_code:7},{status:'inProgress'},{source:'unified_exec_interaction'},{aggregated_output:'complete source'}])
    assert.equal(successfulOutput(history(patch),event),false);
  assert.equal(successfulOutput([],event),false);
});

// Exercise the same dispatch used by the socket server, with slow native captures
// and slow auxiliary work rather than a second model of the adapter logic.
test('Codex interrupt cancels running pruning and clears task state before later native tools',async()=>{
  const {sessionHandler}=await import('../codex/service.mjs');
  const controller=new AbortController(),signals=[];let entered,release;
  const started=new Promise(r=>entered=r),held=new Promise(r=>release=r);
  const e={...event,turn_id:'turn',tool_response:'source'};
  const history=[plan,row(call),{type:'event_msg',payload:{type:'item_completed',turn_id:'turn',
    item:{type:'CommandExecution',id:'call',status:'completed',exit_code:0,source:'unified_exec_startup',aggregated_output:'source'}}}];
  let preparations=0;
  const dispatch=sessionHandler({prepare:async()=>{preparations++;return {call:{}};},
    finish:async saved=>{signals.push(saved.call.signal);entered();await held;return {content:[{type:'text',text:'selected'}]};}},
    {controller},async()=>history);
  const send=(hook_event_name,extra={})=>dispatch({...e,hook_event_name,...extra},controller.signal);
  await send('UserPromptSubmit',{prompt:'Task'});await send('PreToolUse');
  const result=send('PostToolUse');await started;await send('Interrupt');
  assert.equal(signals[0].aborted,true);release();assert.equal(await result,null);
  await send('PreToolUse');assert.equal(preparations,1);
});
