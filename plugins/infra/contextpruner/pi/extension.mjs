import { randomUUID } from 'node:crypto';
import { loadConfiguration } from '../runtime/configuration.mjs';
import { splitPurpose } from '../runtime/purpose.mjs';
import { supportedTools, withPurpose } from './provider-tools.mjs';
import { createPiPruner } from './pruning.mjs';

const taskFor = (ctx) => {
  for (const entry of [...ctx.sessionManager.getBranch()].reverse()) {
    if (entry.type !== 'message' || entry.message.role !== 'user') continue;
    const content = entry.message.content;
    const text = (
      typeof content === 'string'
        ? content
        : (Array.isArray(content) ? content : [])
            .filter((p) => p.type === 'text')
            .map((p) => p.text)
            .join('\n')
    ).trim();
    return text;
  }
  return '';
};

export function createPiExtension(configurationPath, injected = {}) {
  return (pi) => {
    if (process.env.CONTEXTPRUNER_ENABLED === '0') return;
    if (['on', 'registerCommand', 'getAllTools'].some((key) => typeof pi[key] !== 'function'))
      throw new Error(
        'ContextPruner requires Pi event hooks, registerCommand and getAllTools APIs',
      );
    const sessions = new Map(),
      pending = new Map();
    let queue = Promise.resolve();
    const idFor = (ctx) => ctx.sessionManager.getSessionId();
    const keyFor = (event, ctx) => JSON.stringify([idFor(ctx), event.toolCallId]);
    const serialized = (action) => {
      const result = queue.then(action);
      queue = result.catch(() => {});
      return result;
    };
    const stop = async (id) => {
      const state = sessions.get(id);
      if (!state) return;
      sessions.delete(id);
      state.lease.controller.abort(new Error('Pruning disabled'));
      for (const [key, value] of pending) if (value.state === state) pending.delete(key);
      await state.pruner.close();
    };
    pi.registerCommand('prune', {
      description: 'Session pruning: /prune on | /prune off | /prune status (default: off)',
      handler: (args, ctx) =>
        serialized(async () => {
          const mode = args.trim(),
            id = idFor(ctx);
          if (!['on', 'off', 'status'].includes(mode)) {
            ctx.ui.notify('用法：/prune on | /prune off | /prune status', 'warning');
            return;
          }
          try {
            if (mode === 'on' && !sessions.has(id)) {
              if (typeof ctx.sessionManager?.getBranch !== 'function')
                throw new Error('Pi session branch API is required');
              const tools = pi.getAllTools().filter((t) => supportedTools.has(t.name));
              if (
                !tools.length ||
                tools.some(
                  (t) =>
                    t.sourceInfo?.source !== 'builtin' ||
                    t.parameters?.type !== 'object' ||
                    !t.parameters.properties ||
                    t.parameters.additionalProperties === false ||
                    Object.hasOwn(t.parameters?.properties ?? {}, 'purpose'),
                )
              )
                throw new Error(
                  'Pi native read/bash tools are required; another tool override is incompatible',
                );
              const config = await (injected.loadConfiguration ?? loadConfiguration)(
                process.env.CONTEXTPRUNER_CONFIG ?? configurationPath,
                ctx.cwd,
              );
              if (!config.enabled)
                throw new Error('ContextPruner is disabled in its configuration');
              const lease = { id: randomUUID(), controller: new AbortController() };
              const pruner = await (injected.createPruner ?? createPiPruner)(
                config,
                { cwd: ctx.cwd, sessionID: id, lease },
                injected,
              );
              sessions.set(id, { lease, pruner, armed: new Set() });
            } else if (mode === 'off') await stop(id);
          } catch (error) {
            ctx.ui.notify(
              '裁剪切换失败，当前会话' +
                (sessions.has(id) ? '已开启（ON）' : '已关闭（OFF）') +
                '：' +
                error.message,
              'error',
            );
            return;
          }
          ctx.ui.notify(
            sessions.has(id) ? '当前会话裁剪：已开启（ON）' : '当前会话裁剪：已关闭（OFF）',
            'info',
          );
        }),
    });
    pi.on('before_provider_request', (event, ctx) => {
      const state = sessions.get(idFor(ctx));
      if (!state) return;
      state.armed = new Set();
      const changed = withPurpose(event.payload);
      state.armed = changed.names;
      return changed.payload;
    });
    pi.on('tool_call', async (event, ctx) => {
      const state = sessions.get(idFor(ctx));
      if (!state || !state.armed.has(event.toolName)) return;
      const { purpose, nativeArgs } = splitPurpose(event.input);
      delete event.input.purpose;
      const captured = await state.pruner.prepare(
        event.toolName,
        nativeArgs,
        event.toolCallId,
        taskFor(ctx),
        ctx.signal,
      );
      if (sessions.get(idFor(ctx)) === state)
        pending.set(keyFor(event, ctx), { state, captured: { ...captured, purpose } });
    });
    pi.on('tool_result', async (event, ctx) => {
      const key = keyFor(event, ctx),
        item = pending.get(key);
      pending.delete(key);
      if (!item || sessions.get(idFor(ctx)) !== item.state || event.isError) return;
      return item.state.pruner.finish(item.captured, event);
    });
    pi.on('agent_end', (_event, ctx) => {
      for (const key of pending.keys()) if (JSON.parse(key)[0] === idFor(ctx)) pending.delete(key);
    });
    pi.on('session_start', () =>
      serialized(async () => {
        for (const id of sessions.keys()) await stop(id);
      }),
    );
    pi.on('session_shutdown', () =>
      serialized(async () => {
        for (const id of sessions.keys()) await stop(id);
      }),
    );
  };
}
