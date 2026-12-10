import assert from 'node:assert/strict';
import { test } from 'node:test';
import {parseSelectorResponse} from '../runtime/slice-selector.mjs';

test('prose arrays cannot invalidate one complete JSON fenced decision', () => {
  const cases = ['Max[x, 2]', '[self.key, *self.fallback_keys]', 'Permutation([[0,1],[0,1]])'];
  for (const prose of cases) assert.deepEqual(parseSelectorResponse(prose+'\n```json\n{"query_entity_ids":["a"]}\n```').decision,{query_entity_ids:['a']});
});
test('multiple selection fences and contradictory outside decisions are rejected', () => {
  for (const text of ['```json\n{"keep_all":true}\n```\n```json\n{"keep_entity_ids":[]}\n```',
    '{"keep_all":true}\n```json\n{"keep_entity_ids":[]}\n```']) assert.throws(()=>parseSelectorResponse(text),/exactly one/);
});
test('bad JSON and array-valued responses stay invalid', () => {
  for (const text of ['Explanation\n```json\n{"keep_all":true,}\n```','Explanation\n```json\n[{"keep_all":true}]\n```'])
    assert.throws(()=>parseSelectorResponse(text));
});
test('pure JSON, pure fenced JSON and original prose-wrapped objects remain supported', () => {
  for (const text of ['{"keep_all":true}','```json\n{"keep_all":true}\n```','Answer: {"keep_all":true}'])
    assert.deepEqual(parseSelectorResponse(text).decision,{keep_all:true});
});
test('Python examples preceding a unique unfenced decision are not parsed as JSON', () => {
  const response = "format_value returns `['']`.\n```python\nreturn [str(v) if v is not None else '' for v in value]\n```\n" +
    '{"keep_entity_ids":[86,89]}';
  assert.deepEqual(parseSelectorResponse(response).decision, { keep_entity_ids: [86, 89] });
  assert.throws(() => parseSelectorResponse(response + '\n{"keep_all":true}'), /exactly one/);
  assert.throws(() => parseSelectorResponse("Example `['']`\n{\"keep_entity_ids\":[86,]}"));
});
