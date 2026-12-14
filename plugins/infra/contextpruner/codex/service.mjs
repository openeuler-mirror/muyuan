import { bridgeTimeoutMs } from '../runtime/defaults.mjs';
import { readJsonMessage } from '../runtime/json-stream.mjs';
import { createServer, createConnection } from 'node:net';
import { readFile, writeFile, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
import {
  capture,
  transcript,
  sourceResult,
  readWindow,
  deliverable,
  successfulOutput,
} from './native.mjs';

const read = (stream) => readJsonMessage(stream, { newline: true, maxBytes: 4 * 1024 * 1024 });
export async function rpc(record, message, timeoutMs = record.rpcTimeoutMs ?? bridgeTimeoutMs({})) {
  const socket = createConnection(record.socket);
  let timer;
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => reject(Error('ContextPruner timeout')), timeoutMs);
  });
  const exchange = async () => {
    await new Promise((ok, fail) => {
      socket.once('connect', ok);
      socket.once('error', fail);
    });
    socket.write(JSON.stringify(message) + '\n');
    const result = await read(socket);
    if (result.error) throw Error(result.error);
    return result.value;
  };
  try {
    return await Promise.race([exchange(), deadline]);
  } finally {
    clearTimeout(timer);
    socket.destroy();
  }
}
export function sessionHandler(pruner, lease, loadTranscript = transcript) {
  const pending = new Map();
  let task = '',
    turn = '',
    turnController = new AbortController();
  const clearTurn = () => {
    turnController.abort();
    turnController = new AbortController();
    pending.clear();
  };
  return async (e, signal) => {
    let value = null;
    if (e.hook_event_name === 'UserPromptSubmit') {
      clearTurn();
      task = typeof e.prompt === 'string' ? e.prompt : '';
      turn = e.turn_id;
    } else if (e.hook_event_name === 'PreToolUse' && task && turn === e.turn_id) {
      const capturedTask = task,
        capturedTurn = turn,
        controller = turnController;
      const input = capture(await loadTranscript(e.transcript_path), e);
      if (input && !controller.signal.aborted) {
        const prepared = await pruner.prepare(
          'bash',
          input.args,
          e.tool_use_id,
          capturedTask,
          controller.signal,
        );
        if (!controller.signal.aborted)
          pending.set(e.tool_use_id, {
            ...prepared,
            purpose: input.purpose,
            turn: capturedTurn,
            controller,
          });
      }
    } else if (e.hook_event_name === 'PostToolUse') {
      const saved = pending.get(e.tool_use_id);
      pending.delete(e.tool_use_id);
      if (
        saved &&
        !saved.controller.signal.aborted &&
        saved.turn === e.turn_id &&
        typeof e.tool_response === 'string'
      ) {
        // A streamed continuation's original call id is reused by the host;
        // skip it if write_stdin has occurred since that original call.
        const history = await loadTranscript(e.transcript_path);
        const rows = history
          .filter((r) => r?.type === 'response_item' && r.payload)
          .map((r) => r.payload);
        const index = rows.findLastIndex(
          (r) => r.call_id === e.tool_use_id && r.type === 'function_call',
        );
        if (
          successfulOutput(history, e) &&
          index >= 0 &&
          !rows.slice(index + 1).some((r) => r.type === 'function_call' && r.name === 'write_stdin')
        ) {
          const selected = await pruner.finish(
            {
              ...saved,
              call: {
                ...saved.call,
                signal: AbortSignal.any([lease.controller.signal, signal, saved.controller.signal]),
              },
            },
            { text: e.tool_response },
          );
          const text = selected?.content?.[0]?.text;
          if (
            !lease.controller.signal.aborted &&
            !saved.controller.signal.aborted &&
            deliverable(text)
          )
            value = { continue: false, stopReason: text };
        }
      }
    } else if (e.hook_event_name === 'Stop' || e.hook_event_name === 'Interrupt') {
      clearTurn();
      task = '';
      turn = '';
    }
    return value;
  };
}
export async function serve(configPath, statePath, event) {
  const { loadConfiguration } = await import('../runtime/configuration.mjs');
  const { createHostPruner } = await import('../runtime/host-pruning.mjs');
  const config = await loadConfiguration(configPath, event.cwd);
  if (!config.enabled) throw Error('ContextPruner disabled');
  const lease = { id: randomUUID(), controller: new AbortController() };
  const pruner = await createHostPruner(config, {
    cwd: event.cwd,
    sessionID: event.session_id,
    lease,
    host: 'codex',
    sourceResult,
    readWindow,
    canDeliver: deliverable,
  });
  const dir = await mkdtemp(join(tmpdir(), 'contextpruner-codex-'));
  const record = {
      socket: join(dir, 'bridge.sock'),
      activation: lease.id,
      rpcTimeoutMs: bridgeTimeoutMs(config),
    },
    dispatch = sessionHandler(pruner, lease);
  let stopping = false,
    last = Date.now();
  const stop = async () => {
    if (stopping) return;
    stopping = true;
    lease.controller.abort();
    await pruner.close().catch(() => {});
    const saved = JSON.parse(await readFile(statePath, 'utf8').catch(() => 'null'));
    if (saved?.activation === lease.id) await rm(statePath, { force: true });
    server.close();
    await rm(dir, { recursive: true, force: true });
    process.exit(0);
  };
  const server = createServer(async (socket) => {
    const interrupted = new AbortController();
    socket.once('close', () => interrupted.abort());
    socket.setTimeout(record.rpcTimeoutMs, () => socket.destroy());
    try {
      const e = await read(socket);
      last = Date.now();
      let value = null;
      if (e.action === 'status') value = true;
      else if (e.action === 'stop') {
        socket.end('{"value":false}\n');
        await stop();
        return;
      } else value = await dispatch(e, interrupted.signal);
      if (!socket.destroyed) socket.end(JSON.stringify({ value }) + '\n');
    } catch (error) {
      if (!socket.destroyed) socket.end(JSON.stringify({ error: error.message }) + '\n');
    }
  });
  try {
    await new Promise((ok, fail) => {
      server.once('error', fail);
      server.listen(record.socket, ok);
    });
    await writeFile(statePath, JSON.stringify(record), { mode: 0o600 });
  } catch (error) {
    server.close();
    await pruner.close().catch(() => {});
    await rm(dir, { recursive: true, force: true });
    throw error;
  }
  process.once('SIGTERM', stop);
  process.once('SIGINT', stop);
  // SessionEnd is best effort; avoid retaining a parser indefinitely after crashes.
  setInterval(() => {
    if (Date.now() - last > 8 * 3600000) void stop();
  }, 60000).unref();
  return record;
}

// Configuration errors must not echo a malformed JSON fragment containing a key.
export function startupError(error) {
  if (error instanceof SyntaxError) return 'Invalid configuration JSON';
  if (
    /^(Missing |Unsupported ContextPruner |Set [A-Za-z_][A-Za-z0-9_]* or configure apiKey|(?:selector|gate) requires |ContextPruner disabled|Invalid .* resource budget|Unknown .* configuration field)/.test(
      error.message,
    )
  )
    return error.message;
  return 'Startup failed: ' + (error.code ?? error.name ?? 'Error');
}
if (process.argv[2] === 'serve') {
  let ready = false;
  process.once('disconnect', () => {
    if (!ready) process.exit(1);
  });
  try {
    if (!process.send) throw Error('Startup requires an IPC channel');
    const event = await new Promise((resolve) => process.once('message', resolve));
    const record = await serve(process.argv[3], process.argv[4], event);
    await new Promise((resolve, reject) =>
      process.send({ record }, (error) => (error ? reject(error) : resolve())),
    );
    ready = true;
    if (process.connected) process.disconnect();
  } catch (error) {
    if (process.connected) {
      await new Promise((resolve) => process.send({ error: startupError(error) }, resolve));
      process.disconnect();
    } else process.stderr.write(startupError(error) + '\n');
    process.exitCode = 1;
  }
}
