import { installation } from './installation.mjs';

export function purposeFor(rows, event) {
  if (event.tool === 'Bash')
    return typeof event.description === 'string' ? event.description.trim() : '';
  if (!Array.isArray(rows)) return '';
  const index = rows.findLastIndex(
    (row) =>
      row.role === 'assistant' &&
      row.toolUses?.some((call) => call.tool_use_id === event.tool_use_id),
  );
  if (index < 0) return '';
  for (let i = index; i >= 0 && rows[i].role === 'assistant'; i--) {
    if (i < index && rows[i].toolUses?.length) return '';
    if (rows[i].text?.trim()) return rows[i].text.trim();
  }
  return '';
}

const contentText = (content) =>
  typeof content === 'string'
    ? content
    : Array.isArray(content) && content.length === 1 && content[0].type === 'text'
      ? content[0].text
      : null;

// This module runs inside Claude's mods runtime: use host APIs, not Node imports.
const { node, bridge, configPath } = installation;
let active,
  commandOwned = false,
  commandEchoPending = false,
  queue = Promise.resolve();
const serialize = (fn) => {
  const result = queue.then(fn);
  queue = result.catch(() => {});
  return result;
};
const notice = ($, text) => {
  $.ui.log(text);
  $.ui.toast(text);
};
const stop = async ($) => {
  const previous = active;
  active = undefined;
  if (previous) await $.process.close({ token: previous.token }).catch(() => {});
};
const rpc = async (
  $,
  state,
  message,
  timeoutMs = state.rpcTimeoutMs ?? installation.rpcTimeoutMs,
) => {
  const reply = await $.process.run([node, bridge, 'client', state.socket, String(timeoutMs)], {
    stdin: JSON.stringify(message) + '\n',
    timeoutMs,
  });
  if (reply.exitCode !== 0 || reply.isStdoutTruncated) throw Error('裁剪进程未能完成请求');
  const value = JSON.parse(reply.stdout);
  if (value.error) throw Error(value.error);
  return value.value;
};
export const register = (on) => {
  on('session.start', async ($, e, next) => {
    commandOwned = false;
    commandEchoPending = false;
    await stop($);
    if ((await $.env.get('CONTEXTPRUNER_ENABLED')) !== '0') {
      await $.command.register({
        name: 'prune',
        description: 'Session pruning (default OFF)',
        argumentHint: 'on | off | status',
        immediate: true,
      });
      commandOwned = true;
    }
    return next(e);
  });
  on('command.run', { command: 'prune' }, ($, e, next) => {
    if (!commandOwned) return next(e);
    return serialize(async () => {
      commandEchoPending = true;
      const mode = e.args.trim();
      if (!['on', 'off', 'status'].includes(mode)) {
        notice($, '用法：/prune on | /prune off | /prune status');
        return {};
      }
      try {
        if (active && mode !== 'off') {
          try {
            await rpc($, active, { action: 'status' }, 3000);
          } catch {
            await stop($);
          }
        }
        if (mode === 'on' && !active) {
          // Mods resolves $.noun.method calls statically; unsupported host APIs
          // are rejected by its loader or the command's error handler.
          const cwd = await $.session.cwd(),
            id = await $.session.id();
          const path = (await $.env.get('CONTEXTPRUNER_CONFIG')) || configPath;
          const child = await $.process.open({ argv: [node, bridge, 'serve', path, cwd, id], cwd });
          try {
            let line = '';
            while (!line.includes('\n')) {
              const piece = await $.process.read({ token: child.token });
              if (piece.exit) throw Error('无法启动裁剪进程，请检查安装配置');
              if (piece.stream === 'stdout') line += piece.text;
              if (line.length > 4096) throw Error('无效的裁剪进程响应');
            }
            const ready = JSON.parse(line.slice(0, line.indexOf('\n')));
            if (typeof ready.socket !== 'string') throw Error('裁剪进程未就绪');
            active = {
              ...child,
              socket: ready.socket,
              rpcTimeoutMs: ready.rpcTimeoutMs,
              id,
              task: '',
              calls: new Set(),
            };
          } catch (error) {
            await $.process.close({ token: child.token }).catch(() => {});
            throw error;
          }
        } else if (mode === 'off') await stop($);
        notice($, active ? '当前会话裁剪：已开启（ON）' : '当前会话裁剪：已关闭（OFF）');
      } catch (error) {
        notice(
          $,
          '裁剪切换失败，当前会话' +
            (active ? '已开启（ON）' : '已关闭（OFF）') +
            '：' +
            error.message,
        );
      }
      // An immediate command's returned text would enter model context. UI only.
      return {};
    });
  });
  on('session.append', { door: 'command' }, ($, e, next) => {
    if (!commandOwned) return next(e);
    const text = e.message.content
      .map((block) => (block.type === 'text' ? block.text : ''))
      .join('');
    const own = text.startsWith('<command-name>/prune</command-name>');
    const caveat = commandEchoPending && text.startsWith('<local-command-caveat>');
    if (!caveat) commandEchoPending = false;
    return next(own || caveat ? { ...e, message: { ...e.message, content: [] } } : e);
  });
  on('session.append', { door: 'prompt' }, ($, e, next) => {
    if (
      active &&
      !e.agentId &&
      !e.message.isMeta &&
      e.message.role === 'user' &&
      ['composer', 'bridge', 'sdk', 'unclassified'].includes(e.origin?.kind)
    ) {
      const text = e.message.content
        .filter((block) => block.type === 'text')
        .map((block) => block.text)
        .join('\n');
      active.task = text.trim() ? text : '';
    }
    return next(e);
  });
  on('tool.call', { tool: ['Read', 'Bash'] }, async ($, e, next) => {
    const state = active;
    if (!state || e.agentId || !state.task || next.signal.aborted) return next(e);
    const task = state.task;
    try {
      const rows = e.tool === 'Read' ? await $.session.messages({ last: 64 }) : [];
      const purpose = purposeFor(rows, e);
      if (purpose && active === state) {
        const args =
          e.tool === 'Read'
            ? {
                path: e.file_path,
                ...(e.offset === undefined ? {} : { offset: e.offset }),
                ...(e.limit === undefined ? {} : { limit: e.limit }),
              }
            : {
                command: e.command,
                workdir: await $.session.cwd(),
                ...(e.run_in_background ? { background: true } : {}),
              };
        if (!args.background && !e.pages) {
          await rpc($, state, {
            action: 'prepare',
            callID: e.tool_use_id,
            tool: e.tool === 'Read' ? 'read' : 'bash',
            args,
            task,
            purpose,
          });
          if (active === state) state.calls.add(e.tool_use_id);
        }
      }
    } catch {
      /* Auxiliary preparation must never stop or repeat a native call. */
    }
    let result;
    try {
      result = await next(e);
    } catch (error) {
      state.calls.delete(e.tool_use_id);
      throw error;
    }
    if (e.tool === 'Bash' && state.calls.has(e.tool_use_id)) {
      // Native structured results retain truncation/background information that
      // the later model-facing text no longer exposes. Unknown shapes stay native.
      const output = result?.result;
      if (
        result?.deny ||
        result?.isError ||
        !output ||
        typeof output.stdout !== 'string' ||
        typeof output.stderr !== 'string' ||
        output.interrupted ||
        output.isImage ||
        output.rawOutputPath ||
        output.persistedOutputPath ||
        output.persistedOutputSize ||
        output.truncated ||
        output.backgroundTaskId ||
        output.backgroundedByUser ||
        output.timedOutAfterMs
      )
        state.calls.delete(e.tool_use_id);
    }
    return result;
  });
  on('session.append', { door: 'tool-result' }, async ($, e, next) => {
    const state = active;
    if (!state || e.agentId || next.signal.aborted) return next(e);
    const blocks = [];
    let changed = false;
    for (const block of e.message.content) {
      const raw = block.type === 'tool_result' ? contentText(block.content) : null;
      if (!state.calls.delete(block.tool_use_id) || typeof raw !== 'string' || block.is_error) {
        blocks.push(block);
        continue;
      }
      try {
        const selected = await rpc($, state, {
          action: 'finish',
          callID: block.tool_use_id,
          native: { content: [{ type: 'text', text: raw }] },
        });
        if (active === state && !next.signal.aborted && selected) {
          blocks.push({
            ...block,
            content:
              typeof block.content === 'string' ? selected.content[0].text : selected.content,
          });
          changed = true;
        } else blocks.push(block);
      } catch {
        blocks.push(block);
      }
    }
    return next(
      changed && active === state && !next.signal.aborted
        ? { ...e, message: { ...e.message, content: blocks } }
        : e,
    );
  });
  on('turn.complete', async ($, e, next) => {
    if (active && !e.agentId) {
      active.calls.clear();
      await rpc($, active, { action: 'clear' }).catch(() => {});
    }
    return next(e);
  });
  on('session.load', async ($, e, next) => {
    await stop($);
    return next(e);
  });
  on('session.end', async ($, e, next) => {
    await stop($);
    return next(e);
  });
};
