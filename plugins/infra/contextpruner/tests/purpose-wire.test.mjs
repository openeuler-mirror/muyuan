import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp, rm} from 'node:fs/promises';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {ensurePurposeToolDescriptions} from '../opencode/purpose-wire.mjs';
import {setupPruning} from '../opencode/server.mjs';
import {sessionFixture} from './helpers/opencode-session.mjs';

const formats = {
  chat: parameters => ({tools:[{type:'function', function:{name:'read', parameters}}]}),
  responses: parameters => ({tools:[{type:'function', name:'read', parameters}]}),
  anthropic: input_schema => ({tools:[{name:'read', input_schema}]}),
  google: parameters => ({tools:[{functionDeclarations:[{name:'read', parameters}]}]}),
  googleJson: parametersJsonSchema => ({tools:[{functionDeclarations:[{name:'read', parametersJsonSchema}]}]}),
};
const schema = valid => ({type:'object', properties:{path:{type:'string'},
  ...(valid ? {purpose:{type:'string'}} : {})}, required:valid ? ['path','purpose'] : ['path']});
const event = payload => ({sessionID:'one', request:new Request('http://fixture.invalid/model', {
  method:'POST', headers:{'content-type':'application/json'}, body:JSON.stringify(payload),
})});

for (const [name, payload] of Object.entries(formats)) {
  test(`${name} verifies purpose without changing the outgoing request`, async () => {
    for (const valid of [true, false]) {
      const input = payload(schema(valid)), request = event(input);
      assert.equal(await ensurePurposeToolDescriptions(request), valid);
      assert.deepEqual(await request.request.json(), input);
    }
    const optional = schema(true); optional.required = ['path'];
    assert.equal(await ensurePurposeToolDescriptions(event(payload(optional))), false);
  });
  test(`${name} missing purpose falls back to an executable native read`, async t => {
    const root = await mkdtemp(join(tmpdir(), 'purpose-wire-'));
    t.after(() => rm(root, {recursive:true, force:true}));
    const hooks = {}, calls = [];
    const tools = ['read', 'shell'].map(name => ({id:name, name, description:'Native', input:schema(false),
      execute:async input => { calls.push(input); return {content:[{type:'text', text:'native'}]}; }}));
    const session = sessionFixture({hooks, tools});
    const ctx = {location:{directory:root}, tool:{hook:session.hook,
      transform:fn => fn({list:() => tools, update:(id, change) => change(tools.find(t => t.id === id))})},
      session:{hook:(name, fn) => { hooks[name] = fn; }}};
    const close = await setupPruning(ctx, {activationProtocol:'contextpruner-gate-v1', auditRoot:root,
      gate:{baseUrl:'http://fixture.invalid/v1', modelId:'fixture'}, selector:{modelId:'fixture'}},
      {activation:session.activation});
    t.after(close);
    await session.context('one', 'Inspect source');
    await hooks['http.request'](event(payload(schema(false))));
    const result = await session.invoke('read', {input:{path:'sample.py'}});
    assert.equal(result.content[0].text, 'native');
    assert.deepEqual(calls, [{path:'sample.py'}]);
    // A later verified model request can resume purpose enforcement.
    await session.context('one', 'Inspect source');
    await hooks['http.request'](event(payload(schema(true))));
    await assert.rejects(session.invoke('read', {input:{path:'sample.py'}}), /purpose is required/);
  });
}

test('unknown, absent and mixed invalid declarations cannot pass verification', async () => {
  for (const payload of [{}, {tools:null}, {tools:[]}, {tools:[null]},
    {tools:[{customTool:{name:'read'}}]}, {tools:[{name:'unrelated', parameters:schema(true)}]},
    {tools:[...formats.chat(schema(true)).tools, ...formats.anthropic(schema(false)).tools]}])
    assert.equal(await ensurePurposeToolDescriptions(event(payload)), false);
});
