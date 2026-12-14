import assert from 'node:assert/strict';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {mkdir,mkdtemp,readFile,rm,writeFile} from 'node:fs/promises';
import {join} from 'node:path';
import {tmpdir} from 'node:os';
import {prepareBashMapping,mapBashOutput} from '../../runtime/bash-source-map.mjs';
const exec = promisify(execFile);
export const source = Array.from({ length: 80 }, (_, i) => `value_${i + 1} = "source line ${i + 1} 文本"\n`).join('');
export async function fixture(t) {
  const root = await mkdtemp(join(tmpdir(), 'contextpruner-map-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  await mkdir(join(root, 'sub'));
  await writeFile(join(root, 'a.py'), source);
  await writeFile(join(root, 'sub', 'space name.py'), source.replaceAll('value_', 'other_'));
  return root;
}
export async function mapped(command, root) {
  const prepared = await prepareBashMapping(command, root);
  const { stdout } = await exec('bash', ['-c', command], { cwd: root });
  const result = await mapBashOutput(stdout, prepared);
  for (const window of result.windows) {
    assert.equal(stdout.slice(window.left, window.right), window.displayBody);
    const actual = (await readFile(window.actualPath, 'utf8')).split(/(?<=\n)/).slice(window.start - 1, window.start - 1 + window.lines).join('');
    assert.equal(window.body, actual);
  }
  return { ...result, stdout, prepared };
}
