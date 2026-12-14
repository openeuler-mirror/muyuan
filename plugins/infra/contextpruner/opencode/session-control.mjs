/** Explicit, in-memory activation for one native session. No model messages. */
import { randomUUID } from 'node:crypto';
import { pruneRPC } from './prune-rpc.mjs';

export async function registerPruneCommand(ctx, start) {
  if (typeof ctx.rpc?.register !== 'function' || typeof ctx.command?.transform !== 'function')
    throw new Error('ContextPruner requires OpenCode plugin RPC and command.transform APIs');
  const sessions = new Map();
  const activation = { capture: (id) => sessions.get(id) };
  let backend,
    eventsAbort,
    queue = Promise.resolve(),
    disposed = false;
  const serialized = (action) => {
    const result = queue.then(action);
    queue = result.catch(() => {});
    return result;
  };
  const deactivate = async (id) => {
    const previous = sessions.get(id);
    if (!previous) return;
    sessions.delete(id);
    previous.controller.abort(new Error('Pruning disabled for this session'));
    try {
      await backend?.closeSession?.(id);
    } finally {
      if (sessions.size === 0) {
        eventsAbort?.abort();
        eventsAbort = undefined;
        const close = backend;
        backend = undefined;
        await close?.();
      }
    }
  };
  const watchSessions = () => {
    if (typeof ctx.event?.subscribe !== 'function' || eventsAbort) return;
    const controller = new AbortController();
    eventsAbort = controller;
    // Lifecycle events are optional capabilities, never an exact-version check.
    void (async () => {
      try {
        const events = await ctx.event.subscribe({
          types: ['session.deleted'],
          signal: controller.signal,
        });
        for await (const event of events) {
          if (controller.signal.aborted) break;
          const id = event?.type === 'session.deleted' && event.data?.sessionID;
          if (typeof id === 'string') await serialized(() => deactivate(id));
        }
      } catch {
        // A host unloading its event stream must not break the native session.
      } finally {
        if (eventsAbort === controller) eventsAbort = undefined;
      }
    })();
  };
  const rpc = await ctx.rpc.register(pruneRPC, {});
  let command;
  try {
    command = await ctx.command.transform((editor) =>
      editor.add({
        name: 'prune',
        description: 'Session pruning: /prune on | /prune off | /prune status (default: off)',
        execute: (invocation) =>
          serialized(async () => {
            if (disposed) throw new Error('ContextPruner has been unloaded');
            const mode = invocation.prompt?.text?.trim();
            if (!['on', 'off', 'status'].includes(mode))
              throw new Error(
                'Usage: /prune on | /prune off | /prune status. New sessions default to off.',
              );
            const id = invocation.sessionID;
            if (typeof id !== 'string' || !id)
              throw new Error('The prune command requires a session');
            if (mode === 'on') {
              if (!sessions.has(id)) {
                backend ??= await start(activation);
                sessions.set(id, { id: randomUUID(), controller: new AbortController() });
                watchSessions();
              }
            } else if (mode === 'off') await deactivate(id);
            await rpc.events.emit('status', { sessionID: id, enabled: sessions.has(id) });
          }),
      }),
    );
  } catch (error) {
    await rpc.dispose();
    throw error;
  }
  return () =>
    serialized(async () => {
      if (disposed) return;
      disposed = true;
      eventsAbort?.abort();
      eventsAbort = undefined;
      for (const state of sessions.values())
        state.controller.abort(new Error('ContextPruner unloaded'));
      sessions.clear();
      try {
        await command?.dispose();
        await backend?.();
      } finally {
        backend = undefined;
        await rpc.dispose();
      }
    });
}
