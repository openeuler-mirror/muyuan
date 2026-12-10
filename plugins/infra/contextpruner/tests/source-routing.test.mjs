import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp, writeFile, readFile, readdir, rm, open} from 'node:fs/promises';
import {join, resolve} from 'node:path';
import {tmpdir} from 'node:os';
import {fileURLToPath} from 'node:url';
import {createSourceRouter} from '../runtime/source-routing.mjs';
import {readSnapshot} from '../runtime/snapshot-budget.mjs';
import {createReadPruner} from '../runtime/read-pruning.mjs';
import {sha256, linesWithEnds} from '../runtime/entity-prune-core.mjs';
import {readWindow} from '../opencode/server.mjs';

async function directory(t) {
  const root = await mkdtemp(join(tmpdir(), 'source-routing-'));
  t.after(() => rm(root, {recursive:true, force:true}));
  return root;
}

test('short native reads never open the source; eligible reads obey the byte limit', async t => {
  const root = await directory(t), path = join(root, 'large.py');
  await writeFile(path, Buffer.alloc(5 * 1024 * 1024, ' '));
  let mapped = 0, parsed = 0;
  const router = createSourceRouter({root, mapping:{}, minimumChars:500, log:async () => {},
    mappingLimits:{maxFileBytes:1024}, getSession:() => {
      parsed++; throw Error('Ineligible output must not reach the parser');
    }, readWindow:(...args) => { mapped++; return readWindow(...args); }});
  const inspect = (name, content) => router.preflight('read', {path:name}, {id:'call'},
    {content:[{type:'text', text:content}], output:{type:'text-page', offset:1, content}}, undefined, 'Inspect');
  for (const name of ['large.py', 'does-not-exist.py']) {
    const proof = await inspect(name, 'x=1');
    assert.equal(proof.eligible, false);
    assert.deepEqual(proof.reasons, ['short_output']);
  }
  const proof = await inspect('large.py', 'x'.repeat(600));
  assert.equal(proof.eligible, false);
  assert.deepEqual(proof.reasons, ['mapping_byte_limit']);
  assert.equal(mapped, 0);
  assert.equal(parsed, 0);
});

test('bounded snapshots detect growth after stat and respect cancellation', async t => {
  const root = await directory(t), path = join(root, 'growing.py');
  await writeFile(path, 'x'.repeat(32));
  const file = await open(path);
  const prototype = Object.getPrototypeOf(file), stat = prototype.stat;
  await file.close();
  t.mock.method(prototype, 'stat', async function (...args) {
    const info = await stat.apply(this, args);
    await writeFile(path, 'x'.repeat(256));
    return info;
  });
  await assert.rejects(readSnapshot(path, {limits:{maxFileBytes:64}}), /mapping_byte_limit/);
  const controller = new AbortController(); controller.abort();
  await assert.rejects(readSnapshot(path, {signal:controller.signal}), {name:'AbortError'});
});

function backend(t, root, choose, mapping) {
  let calls = 0;
  const prompts = [];
  const runtime = {streamSimple(_model, context) {
    calls++;
    const payload = JSON.parse(context.messages[0].content[0].text);
    prompts.push(payload);
    return {result:async () => ({stopReason:'stop', content:[{type:'text', text:JSON.stringify({
      query_entity_ids:await choose(payload),
    })}], usage:{input:1, output:1, totalTokens:2}})};
  }};
  const pruner = createReadPruner({runtime, model:{id:'fixture'}, output:join(root, 'audit'),
    python:process.env.CONTEXTPRUNER_PYTHON, mapping,
    tokenizerPath:fileURLToPath(new URL('./fixtures/tokenizer.json', import.meta.url))});
  t.after(() => pruner.close());
  return {pruner, prompts, calls:() => calls};
}
const definition = name => `def ${name}():\n` +
  Array.from({length:70}, (_, n) => `    value_${n} = ${n}\n`).join('') + '    return 1\n\n';

test('partial then whole-file reads retain protected methods and their class through delivery', async t => {
  const root = await directory(t), path = join(root, 'sample.py');
  const methods = ['first', 'second', 'third'].map(definition).join('').replace(/^(.+)$/gm, '    $1');
  const source = 'class Widget:\n' + methods + definition('outside') + definition('unused');
  await writeFile(path, source);
  const fixture = backend(t, root, payload => payload.candidates.filter(c =>
    c.qualified === (payload.question === 'first' ? 'Widget.first' : 'outside')).map(c => c.id));
  const router = createSourceRouter({root, mapping:{}, minimumChars:500, log:async () => {},
    getSession:() => fixture.pruner, readWindow,
    withOutputContent:(output, content) => ({...output, content})});
  let number = 0;
  const read = async (body, start, question) => {
    const lines = body.trimEnd().split('\n');
    const native = {output:{type:'text-page', offset:start, content:lines.join('\n')},
      content:[{type:'text', text:'Read sample.py\n' + lines.map((line, i) => `${start + i}: ${line}`).join('\n')}]};
    const args = {path:'sample.py', question}, call = {id:'call-' + (++number), sessionID:'one'};
    const proof = await router.preflight('read', args, call, native, undefined, 'Inspect source');
    assert.equal(proof.eligible, true, JSON.stringify(proof.reasons));
    return (await router.execute('read', args, call, native, proof.captured)).content[0].text;
  };
  const first = await read(methods, 2, 'first');
  assert.match(first, /def first/);
  assert.doesNotMatch(first, /def second|def third/);
  const second = await read(source, 1, 'outside');
  assert.match(second, /class Widget:/);
  assert.match(second, /def second/);
  assert.match(second, /def third/);
  assert.doesNotMatch(second, /def first/);
  const changed = source + '# changed snapshot\n';
  await writeFile(path, changed);
  assert.doesNotMatch(await read(changed, 1, 'outside'), /class Widget:/);
  assert.equal(fixture.calls(), 3);
});

test('shell audit references one shared snapshot and preserves grouped selection and caching', async t => {
  const root = await directory(t), path = join(root, 'windows.py'), windows = [];
  let source = '', line = 1;
  for (let i = 0; i < 3; i++) {
    const body = definition('wanted_' + i) + definition('unused_' + i);
    windows.push({start:line, end:line + linesWithEnds(body).length - 1, body_text:body});
    source += body;
    line += linesWithEnds(body).length;
  }
  await writeFile(path, source);
  const fixture = backend(t, root, payload => payload.candidates
    .filter(c => c.qualified.startsWith('wanted_')).map(c => c.id));
  const before = structuredClone(windows);
  for (const [i, window] of windows.entries()) {
    const result = await fixture.pruner.pruneCaptured('shell-1', {path, question:'Inspect wanted functions'},
      {source:Buffer.from(source), actualPath:path, body:window.body_text, start:window.start, kind:'shell',
        original:{content:[{type:'text', text:window.body_text}]}, task:'Inspect source',
        groupWindows:windows, selectionGroup:'shell-1'}, undefined, {cwd:root});
    assert.equal(result.details.pruning.reason, 'entities_pruned');
    const auditDir = join(root, 'audit', 'reads', String(i + 1).padStart(4, '0'));
    const input = JSON.parse(await readFile(join(auditDir, 'input.json'), 'utf8'));
    assert.equal(input.group_windows.length, windows.length);
    for (const [j, metadata] of input.group_windows.entries()) {
      assert.equal(Object.hasOwn(metadata, 'body_text'), false);
      const snapshot = await readFile(resolve(auditDir, metadata.sourceArtifact), 'utf8');
      const body = linesWithEnds(snapshot).slice(metadata.start - 1, metadata.end).join('');
      assert.equal(body, windows[j].body_text);
      assert.equal(sha256(body), metadata.sha256);
    }
  }
  assert.deepEqual(windows, before);
  assert.equal(fixture.calls(), 1);
  assert.deepEqual(fixture.prompts[0].windows, windows);
  assert.equal((await readdir(join(root, 'audit', 'sources'))).length, 1);
});

test('post-selection consistency reads enforce the configured snapshot limit', async t => {
  const root = await directory(t), path = join(root, 'source.py');
  const source = definition('wanted') + definition('unused');
  await writeFile(path, source);
  const fixture = backend(t, root, async payload => {
    await writeFile(path, source + ' '.repeat(100000));
    return payload.candidates.filter(c => c.qualified === 'wanted').map(c => c.id);
  }, {maxFileBytes:Buffer.byteLength(source) + 10});
  const native = {content:[{type:'text', text:source}]};
  const result = await fixture.pruner.pruneCaptured('read-1', {path, question:'Inspect wanted'},
    {source:Buffer.from(source), actualPath:path, body:source, original:native}, undefined, {cwd:root});
  assert.equal(fixture.calls(), 1);
  assert.deepEqual(result.content, native.content);
  assert.equal(result.details.pruning.reason, 'fallback_error');
  assert.equal(result.details.entity_selection, undefined);
});
