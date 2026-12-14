import { readJsonMessage } from '../runtime/json-stream.mjs';
import { readFile, mkdir, rm } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawn } from 'node:child_process';
import { rpc } from './service.mjs';
import { commandMode } from './native.mjs';

export async function launchService(configPath, statePath, { cwd, session_id }, timeoutMs = 10000) {
  const child = spawn(
    process.execPath,
    [fileURLToPath(new URL('./service.mjs', import.meta.url)), 'serve', configPath, statePath],
    { detached: true, stdio: ['ignore', 'ignore', 'ignore', 'ipc'] },
  );
  try {
    return await new Promise((resolve, reject) => {
      const finish = (error, record) => {
        clearTimeout(timer);
        child.removeListener('message', message);
        child.removeListener('error', failed);
        child.removeListener('exit', exited);
        error ? reject(error) : resolve(record);
      };
      const failed = (error) => finish(error);
      const exited = (code, signal) => finish(Error('裁剪进程启动失败：' + (signal ?? code)));
      const message = (value) =>
        value?.record?.socket
          ? finish(null, value.record)
          : finish(Error(value?.error ?? 'Invalid startup response'));
      const timer = setTimeout(() => finish(Error('裁剪进程启动超时')), timeoutMs);
      child.once('message', message);
      child.once('error', failed);
      child.once('exit', exited);
      child.send({ cwd, session_id }, (error) => {
        if (error) failed(error);
      });
    });
  } catch (error) {
    child.kill('SIGTERM');
    throw error;
  } finally {
    if (child.connected) child.disconnect();
    child.unref();
  }
}

export async function handle(prefix, event) {
  if (process.env.CONTEXTPRUNER_ENABLED === '0' || event.agent_id || !event.session_id) return null;
  const statePath = join(
    prefix,
    'state',
    createHash('sha256').update(event.session_id).digest('hex') + '.json',
  );
  const saved = () =>
    readFile(statePath, 'utf8')
      .then(JSON.parse)
      .catch(() => null);
  const current = async () => {
    const record = await saved();
    if (record)
      try {
        await rpc(record, { action: 'status' }, 1000);
        return record;
      } catch {}
    return null;
  };
  const mode = event.hook_event_name === 'UserPromptSubmit' ? commandMode(event.prompt) : null;
  // Compaction continues the same session, including its omission ledger.
  if (event.hook_event_name === 'SessionStart' && event.source === 'compact') return null;
  if (['SessionStart', 'SessionEnd'].includes(event.hook_event_name) || mode === 'off') {
    const record = await saved();
    if (record) await rpc(record, { action: 'stop' }, 3000).catch(() => {});
    await rm(statePath, { force: true });
    if (!mode) return null;
  }
  if (mode) {
    let record = await current();
    try {
      if (mode === 'on' && !record) {
        await mkdir(dirname(statePath), { recursive: true, mode: 0o700 });
        record = await launchService(
          process.env.CONTEXTPRUNER_CONFIG || join(prefix, 'config.json'),
          statePath,
          { cwd: event.cwd, session_id: event.session_id },
        );
      }
      const text = record ? '当前会话裁剪：已开启（ON）' : '当前会话裁剪：已关闭（OFF）';
      return { decision: 'block', reason: text, systemMessage: text };
    } catch (error) {
      return { decision: 'block', reason: '裁剪开启失败（OFF）：' + error.message };
    }
  }
  const record = await saved();
  if (record) return await rpc(record, event).catch(() => null);
  return null;
}
if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try {
    const input = await readJsonMessage(process.stdin);
    const output = await handle(process.argv[2], input);
    if (output) process.stdout.write(JSON.stringify(output) + '\n');
  } catch {
    /* Native tool execution/output always wins on an adapter failure. */
  }
}
