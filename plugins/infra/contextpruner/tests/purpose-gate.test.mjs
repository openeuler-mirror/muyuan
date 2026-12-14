import {sessionFixture} from './helpers/opencode-session.mjs';
import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,writeFile,readFile,rm} from 'node:fs/promises';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {pathToFileURL,fileURLToPath} from 'node:url';

const group=fileURLToPath(new URL('../',import.meta.url)).replace(/\/$/,'');
const adapter=group+'/opencode/';
const {setupPruning}=await import(pathToFileURL(adapter+'server.mjs'));
const {PURPOSE_GATE_TASK,parsePurposeGate}=await import(pathToFileURL(group+'/runtime/gate.mjs'));

const python=process.env.CONTEXTPRUNER_PYTHON??'python3';
const tokenizer=process.env.CONTEXTPRUNER_TEST_TOKENIZER??group+'/tests/fixtures/tokenizer.json';
const source='def target(x):\n    return x+1\n\n'+Array.from({length:15},(_,i)=>
  `def unrelated_${i}(items):\n    total = 0\n    for item in items:\n        total += item * ${i+1}\n    return total\n\n`).join('');
class TextPage {constructor(value){Object.assign(this,value);}}

async function fixture(t,{answer={prune:true},gateError=false,enabled=true,task='Understand target',proxySchema=false}={}) {
  const root=await mkdtemp(join(tmpdir(),'purpose-gate-test-'));await writeFile(join(root,'sample.py'),source);
  await writeFile(join(root,'TASK.md'),'Task document. '.repeat(200));
  const hooks={},gatePayloads=[],nativeCalls=[],selectorCalls=[];let lastNative;
  const tools=['read','shell','bash'].map(name=>({id:name,name,description:'Native '+name,
    input:{type:'object',additionalProperties:false,required:[name==='read'?'path':'command'],
      properties:name==='read'?{path:{type:'string'},offset:{type:'integer'},limit:{type:'integer'}}:
        {command:{type:'string'},workdir:{type:'string'},timeout:{type:'integer'},background:{type:'boolean'}}},
    execute:async input=>{
      nativeCalls.push({name,input});
      if(input.path==='missing.py')throw new Error('File missing');
      if(name==='read') {
        const data=await readFile(join(root,input.path),'utf8');const all=data.trimEnd().split('\n');
        const offset=input.offset??1,lines=all.slice(offset-1,input.limit?offset-1+input.limit:undefined);
        lastNative={output:new TextPage({type:'text-page',offset,content:lines.join('\n'),truncated:false}),
          content:[{type:'text',text:`Read file ${input.path}, lines ${offset}-${offset+lines.length-1}\n`+
            lines.map((s,i)=>`${i+offset}: ${s}`).join('\n')}]};
      } else {
        const value=input.command.startsWith('printf')?'done':await readFile(join(root,'sample.py'),'utf8');
        lastNative={output:{output:value,status:'completed',exit:0,truncated:false},content:[{type:'text',text:value}]};
      }
      return lastNative;
    }}));
  const before=structuredClone(tools.map(({name,input,description})=>({name,input,description})));
  if(proxySchema)for(const tool of tools)tool.input=new Proxy(tool.input,{});
  const session=sessionFixture({hooks,tools,enabled});
  const ctx={app:{version:'2.2.7'},location:{directory:root},
    tool:{hook:session.hook,transform:fn=>fn({list:()=>tools,update:(id,fn)=>fn(tools.find(t=>t.id===id))})},
    session:{hook:(name,fn)=>{hooks[name]=fn;}}};
  const gateFetch=async(_url,options)=>{
    const payload=JSON.parse(options.body);gatePayloads.push(payload);
    if(gateError)throw new Error('Offline failure');
    if(typeof answer==='function')await new Promise(r=>setTimeout(r,5));
    return Response.json({model:'fixture-model',choices:[{finish_reason:'stop',message:{content:JSON.stringify(typeof answer==='function'?answer(payload):answer)}}],
      usage:{prompt_tokens:100,completion_tokens:5,total_tokens:105}});
  };
  const runtime={streamSimple(_model,context){
    const p=JSON.parse(context.messages[0].content[0].text);selectorCalls.push(p);
    assert.equal(p.task,task);assert.ok(context.systemPrompt.includes('Use question as the primary focus'));
    return {result:async()=>({stopReason:'stop',content:[{type:'text',text:JSON.stringify({query_entity_ids:p.candidates.filter(x=>x.qualified==='target').map(x=>x.id)})}],
      usage:{input:10,output:5,totalTokens:15}})};
  }};
  const close=await setupPruning(ctx,{enabled,activationProtocol:'contextpruner-gate-v1',
    backendRoot:group,auditRoot:join(root,'audit'),
    python,tokenizer,selector:{modelId:'fixture-selector'},
    preselection:{enabled:true,minRemovableTokens:120,allSeedCoverage:true},
    gate:{baseUrl:'http://fixture/gate/v1',modelId:'fixture-model'}},{runtime,gateFetch,activation:session.activation});
  t.after(async()=>{await close();await rm(root,{recursive:true,force:true});});
  await session.context('one',task);
  const invoke=session.invoke;
  return {root,tools:session.modelTools,before,hooks,invoke,gatePayloads,nativeCalls,selectorCalls,getNative:()=>lastNative,
    events:async()=>(await readFile(join(root,'audit/opencode-integration.jsonl'),'utf8')).trim().split('\n').map(JSON.parse)};
}

test('gate no returns exact native output; history and output never enter request',async t=>{
  const f=await fixture(t,{answer:{prune:false}});
  await f.hooks.context({sessionID:'one',messages:[{role:'user',content:'HISTORY_SECRET'}],system:[]});
  const result=await f.invoke();assert.equal(result,f.getNative());assert.equal(f.selectorCalls.length,0);
  const p=f.gatePayloads[0];assert.equal(p.messages.length,2);assert.equal(p.messages[0].content,PURPOSE_GATE_TASK);
  assert.equal(p.model,'fixture-model');assert.equal(p.tools,undefined);assert.equal(p.reasoning_effort,undefined);
  assert.equal(p.max_tokens,64);assert.deepEqual(p.thinking,{type:'disabled'});
  assert.deepEqual(p.chat_template_kwargs,{enable_thinking:false});assert.equal(p.temperature,0);assert.equal(p.tool_choice,undefined);
  assert.ok(!JSON.stringify(p).includes('HISTORY_SECRET'));assert.ok(!JSON.stringify(p).includes('def unrelated_'));
  const input=JSON.parse(p.messages[1].content);assert.equal(input.task,'Understand target');
  assert.equal(input.tool_call.purpose,'Understand target and its dependencies');assert.deepEqual(input.tool_call.arguments,{path:'sample.py'});
  assert.equal(input.read_metadata.source_mapped,true);assert.ok(input.read_metadata.windows[0].removable_tokens>120);
});
test('yes uses purpose verbatim in existing selector and strips it before native execution',async t=>{
  const f=await fixture(t);const purpose='  Understand target and its dependencies.  ';
  const result=await f.invoke('read',{purpose});assert.ok(result.content[0].text.includes('[omitted'));
  assert.ok(result.output instanceof TextPage);assert.equal(f.nativeCalls.length,1);
  assert.deepEqual(f.nativeCalls[0].input,{path:'sample.py'});assert.equal(f.selectorCalls[0].question,purpose);
  assert.equal(result.metadata.contextPruner.questionSource,'tool_purpose');
});
test('recovery protection avoids repeat pruning and avoids both auxiliary calls',async t=>{
  const f=await fixture(t);assert.ok((await f.invoke()).content[0].text.includes('[omitted'));
  assert.ok(!(await f.invoke('read',{purpose:'Recover the omitted range to verify complete control flow'})).content[0].text.includes('[omitted'));
  assert.equal(f.gatePayloads.length,1);assert.equal(f.selectorCalls.length,1);
  assert.equal((await f.events()).at(-1).reason,'preselection_skip');
});
test('missing, blank, non-string purpose and legacy control parameters fail BEFORE execution',async t=>{
  const f=await fixture(t);
  for(const input of [{command:'touch sentinel'}, {command:'touch sentinel',purpose:'  '},
      {command:'touch sentinel',purpose:null},{command:'touch sentinel',purpose:3},
      {command:'touch sentinel',purpose:'Check',view:'full'},{command:'touch sentinel',purpose:'Check',question:'x'}])
    await assert.rejects(f.invoke('shell',{input}),TypeError);
  assert.equal(f.nativeCalls.length,0);assert.equal(f.gatePayloads.length,0);assert.equal(f.selectorCalls.length,0);
});
test('documents, command output, and a short read bypass gate locally',async t=>{
  const f=await fixture(t);
  for(const [tool,input] of [['read',{path:'TASK.md',purpose:'Confirm task scope'}],
      ['shell',{command:"printf 'done'",purpose:'Verify the command runs'}],
      ['read',{path:'sample.py',offset:1,limit:2,purpose:'Verify target signature'}]]) {
    const result=await f.invoke(tool,{input});assert.equal(result,f.getNative());
  }
  assert.equal(f.gatePayloads.length,0);assert.equal(f.selectorCalls.length,0);
});
test('gate failure or invalid decision returns original once, without selector or retry',async t=>{
  for(const options of [{answer:{prune:true,guidance:'unexpected'}},{gateError:true}]) {
    const f=await fixture(t,options);assert.equal(await f.invoke(),f.getNative());
    assert.equal(f.nativeCalls.length,1);assert.equal(f.gatePayloads.length,1);assert.equal(f.selectorCalls.length,0);
    assert.equal((await f.events()).at(-1).reason,'gate_fallback');
  }
});
test('native failure is propagated without gate',async t=>{
  const f=await fixture(t);await assert.rejects(f.invoke('read',{input:{path:'missing.py',purpose:'Read implementation'}}),/File missing/);
  assert.equal(f.gatePayloads.length,0);assert.equal((await f.events()).at(-1).reason,'native_error');
});
test('decision parser accepts only one complete boolean decision',()=>{
  const wrap=v=>({choices:[{finish_reason:'stop',message:{content:JSON.stringify(v)}}]});
  for(const v of [null,[],{}, {prune:'yes'},{prune:true,guidance:''},{prune:false,reason:'x'}])assert.throws(()=>parsePurposeGate(wrap(v)));
  for(const prune of [false,true])assert.deepEqual(parsePurposeGate(wrap({prune})),{prune});
  assert.throws(()=>parsePurposeGate({choices:[{finish_reason:'length',message:{content:'{}'}}]}));
  assert.throws(()=>parsePurposeGate({choices:[{finish_reason:'stop',message:{content:'{"prune":true}',tool_calls:[{}]}}]}));
});


test('normalized wire constraints preserve pruning; a lost contract disarms only its own context',async t=>{
  const f=await fixture(t);
  const request=payload=>new Request('http://fixture/agent/v1/chat/completions',{
    method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(payload)});
  const payload={tools:f.tools.map(tool=>({type:'function',function:{name:tool.name,parameters:structuredClone(tool.input)}}))};
  for(const item of payload.tools){delete item.function.parameters.properties.purpose.pattern;delete item.function.parameters.properties.purpose.minLength;delete item.function.parameters.properties.purpose.description;}
  await f.hooks['http.request']({sessionID:'one',request:request(payload)});
  assert.ok((await f.invoke()).content[0].text.includes('[omitted'));
  await f.hooks.context({sessionID:'two',messages:[{id:'two-task',role:'user',content:'Understand target'}],system:[]});
  delete payload.tools[0].function.parameters.properties.purpose;
  await f.hooks['http.request']({sessionID:'one',request:request(payload)});
  const calls=f.gatePayloads.length;
  assert.equal(await f.invoke('read',{input:{path:'sample.py'}}),f.getNative());
  assert.equal(f.gatePayloads.length,calls);
  assert.ok((await f.invoke('read',{session:'two'})).content[0].text.includes('[omitted'));
});
