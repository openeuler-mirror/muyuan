import { readJsonMessage } from '../runtime/json-stream.mjs';
import { createServer, createConnection } from 'node:net';
import { mkdtemp, rm, chmod } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
import { bridgeTimeoutMs } from '../runtime/defaults.mjs';
import { loadConfiguration } from '../runtime/configuration.mjs';
import { createHostPruner } from '../runtime/host-pruning.mjs';
import { readWindow, sourceResult } from './native-result.mjs';

const read = (stream) => readJsonMessage(stream, { newline: true, maxBytes: 3 * 1024 * 1024 });

async function serve(configPath, cwd, sessionID) {
  const config = await loadConfiguration(configPath, cwd);
  if (!config.enabled) throw Error('ContextPruner is disabled');
  const lease = { id: randomUUID(), controller: new AbortController() },
    pending = new Map();
  const pruner = await createHostPruner(config, {
    cwd,
    sessionID,
    lease,
    host: 'claude',
    readWindow,
    sourceResult,
  });
  const directory = await mkdtemp(join(tmpdir(), 'contextpruner-claude-'));
  await chmod(directory, 0o700);
  const path = join(directory, 'bridge.sock');
  const server = createServer({ allowHalfOpen: true }, async (socket) => {
    const interrupted = new AbortController();
    socket.once('close', () => interrupted.abort());
    socket.setTimeout(bridgeTimeoutMs(config), () => socket.destroy());
    try {
      const message = await read(socket);
      let value = null;
      if (message.action === 'prepare') {
        const { callID, tool, args, task, purpose } = message;
        if (
          !['read', 'bash'].includes(tool) ||
          typeof task !== 'string' ||
          !task.trim() ||
          typeof purpose !== 'string' ||
          !purpose.trim()
        )
          throw Error('Missing native task or purpose');
        pending.set(callID, { ...(await pruner.prepare(tool, args, callID, task)), purpose });
        value = true;
      } else if (message.action === 'finish') {
        const captured = pending.get(message.callID);
        pending.delete(message.callID);
        if (captured)
          value =
            (await pruner.finish(
              {
                ...captured,
                call: {
                  ...captured.call,
                  signal: AbortSignal.any([captured.call.signal, interrupted.signal]),
                },
              },
              message.native,
            )) ?? null;
      } else if (message.action === 'clear') pending.clear();
      else if (message.action === 'status') value = true;
      else throw Error('Unknown bridge action');
      socket.end(JSON.stringify({ value }) + '\n');
    } catch (error) {
      if (!socket.destroyed) socket.end(JSON.stringify({ error: error.message }) + '\n');
    }
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(path, resolve);
  });
  let stopping = false;
  const stop = async () => {
    if (stopping) return;
    stopping = true;
    lease.controller.abort();
    await pruner.close().catch(() => {});
    server.close();
    await rm(directory, { recursive: true, force: true });
    process.exit(0);
  };
  process.once('SIGTERM', stop);
  process.once('SIGINT', stop);
  process.stdin.resume();
  process.stdin.once('end', stop);
  process.stdout.write(
    JSON.stringify({ socket: path, rpcTimeoutMs: bridgeTimeoutMs(config) }) + '\n',
  );
}

async function client(path, timeoutMs) {
  timeoutMs = Number(timeoutMs);
  if (!Number.isSafeInteger(timeoutMs) || timeoutMs < 1) throw Error('Invalid bridge timeout');
  const input = await read(process.stdin),
    socket = createConnection(path);
  await new Promise((resolve, reject) => {
    socket.once('connect', resolve);
    socket.once('error', reject);
  });
  socket.setTimeout(timeoutMs, () => socket.destroy(Error('Bridge timed out')));
  socket.write(JSON.stringify(input) + '\n');
  try {
    process.stdout.write(JSON.stringify(await read(socket)) + '\n');
  } finally {
    socket.destroy();
  }
}

try {
  const [mode, ...args] = process.argv.slice(2);
  if (mode === 'serve') await serve(...args);
  else if (mode === 'client') await client(...args);
  else throw Error('Expected serve or client');
} catch (error) {
  process.stderr.write(error.message + '\n');
  process.exitCode = 1;
}
