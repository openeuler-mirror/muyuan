import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp, writeFile, rm, readFile} from 'node:fs/promises';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {loadConfiguration} from '../runtime/configuration.mjs';

async function fixture(t) {
  const root = await mkdtemp(join(tmpdir(), 'contextpruner-plugin-'));
  t.after(() => rm(root, {recursive:true, force:true}));
  const config = join(root, 'config.json');
  await writeFile(config, JSON.stringify({schemaVersion:1, python:'/usr/bin/python3',
    tokenizer:'tokenizer.json', auditRoot:'audit', selector:{baseUrl:'http://localhost:1234/v1',modelId:'fixture'}}));
  return {root, config};
}

test('standalone preserves policies and isolates audit directories by project', async t => {
  const f = await fixture(t);
  const env = {CONTEXTPRUNER_API_KEY:'test-only'};
  const a = await loadConfiguration(f.config, f.root, env);
  const b = await loadConfiguration(f.config, join(f.root,'other'), env);
  assert.equal(a.taskSource, undefined);
  assert.equal(a.task, undefined);
  assert.equal(a.preselection.minRemovableTokens, 300);
  assert.equal(a.preselection.minRemovableUnits, 2);
  assert.equal(a.preselection.parseErrorScope, 'entity');
  assert.equal(a.selection, undefined);
  assert.deepEqual(a.delivery, {namedOmissions:true,maxNames:6});
  assert.equal(a.gate.timeoutMs, 30000);
  assert.equal(a.gate.apiKey, 'test-only');
  assert.notEqual(a.auditRoot, b.auditRoot);

  assert.ok(!(await readFile(f.config, 'utf8')).includes('test-only'));
});

test('stored connection keys work without environment configuration and env can override them', async t => {
  const f = await fixture(t);
  const settings = JSON.parse(await readFile(f.config,'utf8'));
  settings.selector.apiKey='stored-selector';
  settings.gate = {modelId:'judge',apiKey:'stored-gate',apiKeyEnv:'JUDGE_KEY'};
  await writeFile(f.config,JSON.stringify(settings));
  const config = await loadConfiguration(f.config, f.root, {});
  assert.equal(config.selector.apiKey,'stored-selector');
  assert.equal(config.gate.apiKey,'stored-gate');
  assert.equal(config.gate.modelId,'judge');
  const overridden = await loadConfiguration(f.config, f.root, {CONTEXTPRUNER_API_KEY:'selector-env',JUDGE_KEY:'judge-env'});
  assert.equal(overridden.selector.apiKey,'selector-env');
  assert.equal(overridden.gate.apiKey,'judge-env');
  settings.gate = {apiKeyEnv:'SEPARATE_GATE_KEY'};
  await writeFile(f.config,JSON.stringify(settings));
  await assert.rejects(loadConfiguration(f.config,f.root,{}),/SEPARATE_GATE_KEY/);
  const separate = await loadConfiguration(f.config,f.root,{SEPARATE_GATE_KEY:'separate-key'});
  assert.equal(separate.selector.apiKey,'stored-selector');
  assert.equal(separate.gate.apiKey,'separate-key');
  assert.deepEqual(await loadConfiguration(f.config,f.root,{CONTEXTPRUNER_ENABLED:'0'}),{enabled:false});
});

test('configuration schema errors explain how to regenerate the installed settings',async t=>{
  const f=await fixture(t),settings=JSON.parse(await readFile(f.config,'utf8'));
  for(const value of [undefined,2,'1']) {
    settings.schemaVersion=value;await writeFile(f.config,JSON.stringify(settings));
    await assert.rejects(loadConfiguration(f.config,f.root,{}),/run install.sh to update/);
  }
});
