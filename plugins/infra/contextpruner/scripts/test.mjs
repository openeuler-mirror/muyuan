import {existsSync, readdirSync} from 'node:fs';
import {spawnSync} from 'node:child_process';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const virtualPython = join(root, '.venv', process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const python = process.env.CONTEXTPRUNER_PYTHON
  ?? (existsSync(virtualPython) ? virtualPython : 'python3');
const env = {...process.env, CONTEXTPRUNER_PYTHON: python};
// Installed user settings must not affect these temporary test installations.
delete env.CONTEXTPRUNER_CONFIG;
delete env.CONTEXTPRUNER_ENABLED;
env.CONTEXTPRUNER_TEST_TOKENIZER = join(root, 'tests/fixtures/tokenizer.json');

function run(command, args) {
  const result = spawnSync(command, args, {cwd: root, env, stdio: 'inherit'});
  if (result.error) {
    console.error(`Cannot start ${command}: ${result.error.message}`);
    return 1;
  }
  if (result.signal) {
    console.error(`Test process terminated by ${result.signal}`);
  }
  return result.status ?? 1;
}

const nodeTests = readdirSync(join(root, 'tests'))
  .filter(name => name.endsWith('.test.mjs'))
  .sort()
  .map(name => join('tests', name));
if (!nodeTests.length) {
  console.error('No JavaScript tests found in tests/.');
  process.exit(1);
}
const nodeStatus = run(process.execPath, ['--test', '--test-concurrency=1', ...nodeTests]);
const pythonStatus = run(python, ['-m', 'unittest', 'discover', '-s', 'tests', '-p', 'test_*.py']);
process.exit(nodeStatus || pythonStatus);
