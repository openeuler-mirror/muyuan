import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,writeFile,readFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';

async function fixture(t,{rpc,disabled=false,conflict=false,readyTimeout}={}) {
  const dir=await mkdtemp(join(tmpdir(),'claude-mod-test-'));t.after(()=>rm(dir,{recursive:true,force:true}));
  await writeFile(join(dir,'mod.mjs'),await readFile(new URL('../claude/mod.mjs',import.meta.url)));
  await writeFile(join(dir,'installation.mjs'),'export const installation={node:"node",bridge:"bridge",configPath:"config",rpcTimeoutMs:132000};');
  const mod=await import(pathToFileURL(join(dir,'mod.mjs'))),handlers=[],notices=[],calls=[],closed=[],runs=[];
  let opened=0;
  const rows=[{role:'assistant',text:'Inspect target and dependencies',toolUses:[{tool_use_id:'a'}]}];
  const $={env:{get:async()=>disabled?'0':undefined},ui:{log:s=>notices.push(s),toast:()=>{}},
    command:{register:async()=>{if(conflict)throw Error('Command exists');}},
    session:{cwd:async()=>'/fixture',id:async()=>'session-a',messages:async()=>rows},
    tool:{register:()=>assert.fail('No new tools'),call:()=>assert.fail('Native execution must use next exactly once')},
    process:{open:async()=>({token:'child-'+(++opened)}),read:async()=>({stream:'stdout',text:JSON.stringify({socket:'/private/socket',rpcTimeoutMs:readyTimeout})+'\n'}),
      close:async({token})=>closed.push(token),run:async(_argv,{stdin,timeoutMs})=>{
        runs.push({argv:_argv,timeoutMs});
        const message=JSON.parse(stdin);calls.push(message);
        const value=rpc?await rpc(message):message.action==='finish'?{content:[{type:'text',text:'selected'}]}:true;
        return {exitCode:0,stdout:JSON.stringify({value})};
      }}};
  const on=(name,matcher,handler)=>handlers.push({name,matcher:handler?matcher:{},handler:handler??matcher});
  mod.register(on);
  async function emit(name,event={},next=async e=>e) {
    next.signal??=new AbortController().signal;
    const item=handlers.find(h=>h.name===name&&Object.entries(h.matcher).every(([k,v])=>Array.isArray(v)?v.includes(event[k]):v===event[k]));
    return item?item.handler($,event,next):next(event);
  }
  t.after(()=>emit('session.end'));
  await emit('session.start').catch(()=>{});
  const command=mode=>emit('command.run',{command:'prune',args:mode});
  const prompt=text=>emit('session.append',{door:'prompt',origin:{kind:'composer'},message:{role:'user',content:[{type:'text',text}]}});
  const call=(id='a',extra={})=>({tool:'Read',file_path:'/fixture/x.py',tool_use_id:id,...extra});
  const result=(id='a',extra={})=>({door:'tool-result',message:{type:'user',role:'user',content:[{type:'tool_result',tool_use_id:id,content:'native',...extra}]}});
  return {emit,command,prompt,call,result,notices,calls,closed,runs,rows,mod,opened:()=>opened};
}

test('Claude is inert by default; status/off load no config or helper and preserve native events',async t=>{
  const f=await fixture(t);await f.command('status');await f.command('off');
  let executed=0;const event=f.call(),native={native:true};
  assert.equal(await f.emit('tool.call',event,async actual=>{assert.equal(actual,event);executed++;return native;}),native);
  const result=f.result();assert.equal(await f.emit('session.append',result),result);
  assert.equal(executed,1);assert.equal(f.opened(),0);assert.equal(f.calls.length,0);
  assert.ok(f.notices.every(x=>x.includes('OFF')));
});

test('Claude captures the task and native purpose, changes only the delivered text, and never replays a tool',async t=>{
  const f=await fixture(t);await f.command('on');await f.command('on');assert.equal(f.opened(),1);
  await f.prompt('First task');
  await f.emit('session.append',{door:'prompt',origin:{kind:'plugin'},message:{role:'user',content:[{type:'text',text:'Plugin nudge'}]}});
  let executed=0;const event=f.call();
  await f.emit('tool.call',event,async actual=>{executed++;assert.equal(actual,event);return {native:true};});
  await f.prompt('Next task');
  const result=f.result(),delivered=await f.emit('session.append',result);
  assert.equal(delivered.message.content[0].content,'selected');assert.equal(result.message.content[0].content,'native');
  const prepared=f.calls.find(x=>x.action==='prepare');
  assert.equal(prepared.task,'First task');assert.equal(prepared.purpose,'Inspect target and dependencies');
  assert.equal(executed,1);
});

test('Claude preserves errors, media, missing purpose, background commands and subagents',async t=>{
  const f=await fixture(t);await f.command('on');await f.prompt('Task');
  for(const event of [f.call('unknown'),f.call('a',{agentId:'child'}),{tool:'Bash',tool_use_id:'bg',command:'cat x.py',description:'Inspect',run_in_background:true}])
    assert.equal(await f.emit('tool.call',event),event);
  assert.equal(f.calls.length,0);
  await f.emit('tool.call',f.call());const error=f.result('a',{is_error:true});
  assert.equal(await f.emit('session.append',error),error);assert.equal(f.calls.length,1);
  await f.emit('tool.call',f.call());const media=f.result('a',{content:[{type:'image',source:{}}]});
  assert.equal(await f.emit('session.append',media),media);assert.equal(f.calls.length,2);
});

test('Claude off during result processing and re-enable never deliver results from the old activation',async t=>{
  let release,started;const entered=new Promise(r=>started=r),held=new Promise(r=>release=r);
  const f=await fixture(t,{rpc:async m=>{if(m.action==='finish'){started();await held;return {content:[{type:'text',text:'old'}]};}return true;}});
  await f.command('on');await f.prompt('Task');await f.emit('tool.call',f.call());
  const event=f.result(),pending=f.emit('session.append',event);await entered;
  await f.command('off');await f.command('on');release();
  assert.equal(await pending,event);assert.deepEqual(f.closed,['child-1']);
  await f.emit('session.load',{id:'new-session'});await f.command('status');assert.ok(f.notices.at(-1).includes('OFF'));
});

test('Claude keeps commands and notifications out of context while preserving other command echoes',async t=>{
  const f=await fixture(t);await f.command('status');
  const event=text=>({door:'command',message:{type:'user',role:'user',content:[{type:'text',text}]}});
  assert.deepEqual((await f.emit('session.append',event('<local-command-caveat>native</local-command-caveat>'))).message.content,[]);
  assert.deepEqual((await f.emit('session.append',event('<command-name>/prune</command-name><command-args>status</command-args>'))).message.content,[]);
  const other=event('<command-name>/help</command-name>');assert.equal(await f.emit('session.append',other),other);
  assert.equal(f.opened(),0);
});

test('Claude Bash skips native truncation and background metadata without replaying commands',async t=>{
  for(const flags of [{persistedOutputPath:'/private/full-output'},{rawOutputPath:'/private/raw'},{truncated:true},{interrupted:true},{backgroundTaskId:'task'},{timedOutAfterMs:100}]) {
    const f=await fixture(t);await f.command('on');await f.prompt('Task');let executed=0;
    const native={result:{stdout:'native',stderr:'',interrupted:false,...flags}};
    const next=async()=>{executed++;return native;};next.signal=new AbortController().signal;
    const event={tool:'Bash',tool_use_id:'a',command:'cat sample.py',description:'Inspect target'};
    assert.equal(await f.emit('tool.call',event,next),native);
    const appended=f.result();assert.equal(await f.emit('session.append',appended),appended);
    assert.equal(executed,1);assert.equal(f.calls.filter(x=>x.action==='finish').length,0);
  }
});
