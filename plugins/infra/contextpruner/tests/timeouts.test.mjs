import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { createPiPruner } from '../pi/pruning.mjs';
import { selectEntityResponse } from '../runtime/slice-selector.mjs';
import { resourceConfiguration, bridgeTimeoutMs } from '../runtime/defaults.mjs';

const untilAborted = signal => new Promise((_, reject) => {
  if (signal.aborted) reject(signal.reason);
  else signal.addEventListener('abort', () => reject(signal.reason), { once: true });
});

test('resource budgets reject invalid input and transport deadline includes mapping', () => {
  for (const value of [0, -1, 1.5, '100', null, Infinity, 3600001])
    assert.throws(() => resourceConfiguration('timeouts', { selectorMs: value }));
  assert.throws(() => resourceConfiguration('mapping', { unknown: 1 }));
  assert.equal(bridgeTimeoutMs({ timeouts: { pruningMs: 3000 }, mapping: { timeoutMs: 200 } }), 13200);
});

test('selector deadline aborts an unfinished model request', async t => {
  const root = await mkdtemp(join(tmpdir(), 'selector-deadline-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const keepAlive = setTimeout(() => {}, 3000); t.after(() => clearTimeout(keepAlive));
  let signal;
  const runtime = { streamSimple(_model, _context, options) {
    signal = options.signal;
    return { result: () => untilAborted(signal) };
  } };
  await assert.rejects(selectEntityResponse({ runtime, model: { id: 'fixture' }, system: '',
    prompt: '', phase: 'selection', output: root, timeoutMs: 30 }), { name: 'TimeoutError' });
  assert.equal(signal.aborted, true);
});

test('overall deadline covers Gate work, starts after native execution, and preserves native output', async t => {
  const root = await mkdtemp(join(tmpdir(), 'pruning-deadline-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const source = 'def target():\n    return 1\n\n' + Array.from({ length: 35 }, (_, i) =>
    `def unused_${i}():\n    return ${i}\n\n`).join('');
  await writeFile(join(root, 'sample.py'), source);
  const keepAlive = setTimeout(() => {}, 3000); t.after(() => clearTimeout(keepAlive));
  let gateSignal, backendConfig;
  const pruner = await createPiPruner({ auditRoot: join(root, 'audit'),
    selector: { modelId: 'fixture' }, gate: { baseUrl: 'http://fixture/v1', modelId: 'fixture' },
    timeouts: { pruningMs: 150, selectorMs: 80 } },
    { cwd: root, sessionID: 'a', lease: { id: 'a', controller: new AbortController() } }, {
      gateFetch: async (_url, { signal }) => { gateSignal = signal; return untilAborted(signal); },
      createBackend: config => {
        backendConfig = config;
        return { preflightCaptured: async () => ({ eligible: true }), close: async () => {} };
      },
    });
  t.after(() => pruner.close());
  const captured = { ...await pruner.prepare('read', { path: 'sample.py' }, 'call', 'Inspect target'), purpose: 'Inspect target' };
  await new Promise(resolve => setTimeout(resolve, 170));
  assert.equal(captured.call.signal.aborted, false);
  const native = { content: [{ type: 'text', text: source }], details: { native: true } };
  const before = structuredClone(native);
  assert.equal(await pruner.finish(captured, native), undefined);
  assert.equal(gateSignal.aborted, true);
  assert.deepEqual(native, before);
  assert.deepEqual(backendConfig.timeouts, { selectorMs: 80, pruningMs: 150 });
});
