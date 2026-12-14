import assert from 'node:assert/strict';
import {test} from 'node:test';
import {readFile,writeFile} from 'node:fs/promises';
import {join} from 'node:path';
import {prepareBashMapping,mapBashOutput} from '../runtime/bash-source-map.mjs';
import {source,fixture,mapped} from './helpers/bash-mapping.mjs';
const cases = [
  ['cat a.py', 1, 80], ['/bin/cat a.py', 1, 80], ['cat -n a.py', 1, 80], ['nl -ba a.py', 1, 80],
  ["sed -n '11,30p' a.py", 11, 20], ['head -n 20 a.py', 1, 20], ['tail -n 20 a.py', 61, 20],
  ['cat a.py | head -n 20', 1, 20], ["cat a.py | sed -n '11,30p'", 11, 20], ['cat < a.py', 1, 80],
  ['f=a.py; cat "$f"', 1, 80], ["bash -lc 'cat a.py'", 1, 80],
  ["grep -n -A 9 '^value_21 ' a.py", 21, 10], ["grep -n -B 9 '^value_30 ' a.py", 21, 10],
  ["rg -n -A 9 '^value_21 ' a.py", 21, 10], ["rg -n -C 4 '^value_25 ' a.py | head -n 7", 21, 7],
  ["rg -n -C 4 '^value_25 ' .", 21, 9], ["rg -n -C 4 '^value_25 ' a.py sub/'space name.py'", 21, 9],
  ["cd sub && sed -n '11,30p' 'space name.py'", 11, 20],
  ["printf 'BEFORE\n'; cat a.py; printf 'AFTER\n'", 1, 80],
];
for (const [command, first, count] of cases) test(`maps exact source and offsets: ${command}`, async t => {
  const result = await mapped(command, await fixture(t));
  assert.equal(result.windows.length, 1, JSON.stringify(result.diagnostics));
  assert.equal(result.windows[0].start, first); assert.equal(result.windows[0].lines, count);
});
test('discontinuous grep windows and separators remain distinct', async t => {
  const result = await mapped("grep -n -A 3 -e '^value_10 ' -e '^value_40 ' a.py", await fixture(t));
  assert.deepEqual(result.windows.map(window => [window.start, window.lines]), [[10, 4], [40, 4]]);
});
test('identical files stay ambiguous unless output provides a path', async t => {
  const root = await fixture(t); await writeFile(join(root, 'b.py'), source);
  assert.equal((await mapped('cat a.py b.py', root)).windows.length, 0);
  const named = await mapped("grep -Hn -A 3 '^value_10 ' a.py b.py", root);
  assert.deepEqual(named.windows.map(window => [window.actualPath, window.start, window.lines]),
    [[join(root, 'a.py'), 10, 4], [join(root, 'b.py'), 10, 4]]);
});
test('changed files, transformed text and numeric command output are not attributed to source', async t => {
  const root = await fixture(t);
  for (const command of ['cat a.py | wc -l', "sed 's/value_/renamed_/g' a.py", "cat a.py; sed -i 's/value_/changed_/g' a.py"])
    assert.equal((await mapped(command, root)).windows.length, 0, command);
});
test('dynamic substitution is never evaluated by preparation', async t => {
  const root = await fixture(t);
  const prepared = await prepareBashMapping('cat "$(touch marker; echo a.py)"', root);
  await assert.rejects(readFile(join(root, 'marker')));
  assert.ok(prepared.plan.diagnostics.some(item => item.reason === 'dynamic_word'));
});


test('Bash mapping drops all candidates when any resource budget is exceeded',async t=>{
  const root=await fixture(t);await writeFile(join(root,'b.py'),source+'# other\n');
  for(const limits of [{maxFiles:1},{maxFileBytes:10},{maxTotalBytes:10}]) {
    const prepared=await prepareBashMapping('cat *.py',root,{limits});
    assert.equal(prepared.disabled,true);assert.equal(prepared.snapshots.size,0);
    const mapped=await mapBashOutput(source,prepared);assert.equal(mapped.windows.length,0);
    assert.match(mapped.diagnostics.at(-1).reason,/mapping_(candidate|byte)_limit/);
  }
});

test('search-discovered snapshots use the same limits and cancellation does not return partial mappings',async t=>{
  const root=await fixture(t);
  const prepared=await prepareBashMapping('rg -n value .',root,{limits:{maxFileBytes:10}});
  const mapped=await mapBashOutput('a.py:1:value_1 = 1\n',prepared);
  assert.equal(mapped.windows.length,0);assert.equal(mapped.diagnostics[0].reason,'mapping_byte_limit');
  const normal=await prepareBashMapping('cat a.py',root),controller=new AbortController();controller.abort();
  assert.equal((await mapBashOutput(source,normal,{signal:controller.signal})).windows.length,0);
});

test('snapshot deadlines reject unfinished work without waiting for its completion',async()=>{
  const {SnapshotBudget}=await import('../runtime/snapshot-budget.mjs');
  const budget=new SnapshotBudget({timeoutMs:20});budget.phase();
  await assert.rejects(budget.wait(new Promise(()=>{})),/mapping_timeout/);
});

test('already-cancelled budget observes rejection from an operation already started',async()=>{
  const {SnapshotBudget}=await import('../runtime/snapshot-budget.mjs');
  const controller=new AbortController();controller.abort();
  const budget=new SnapshotBudget();budget.phase(controller.signal);
  await assert.rejects(budget.wait(Promise.reject(Error('late filesystem failure'))),{name:'AbortError'});
  await new Promise(resolve=>setImmediate(resolve));
});
