import { open } from 'node:fs/promises';

// Only direct native calls have a corresponding function_call in the transcript.
// Nested code-mode calls intentionally fall back: their JS return value cannot
// be replaced by Codex's PostToolUse feedback API.
export function capture(rows, event) {
  const items = rows
    .filter((r) => r?.type === 'response_item' && r.payload && typeof r.payload === 'object')
    .map((r) => r.payload);
  const i = items.findLastIndex(
    (x) => x.type === 'function_call' && x.call_id === event.tool_use_id,
  );
  if (i < 0) return null;
  const call = items[i];
  if (!['exec_command', 'shell_command', 'shell'].includes(call.name)) return null;
  let args;
  try {
    args = JSON.parse(call.arguments);
  } catch {
    return null;
  }
  if (!args || typeof args !== 'object') return null;
  const command = args.cmd ?? args.command;
  if (typeof command !== 'string' || command !== event.tool_input?.command) return null;
  let purpose = typeof args.justification === 'string' ? args.justification.trim() : '';
  for (let j = i - 1; !purpose && j >= 0; j--) {
    const row = items[j];
    if (row.type !== 'message' || row.role !== 'assistant') break;
    purpose = (row.content ?? [])
      .filter((x) => x.type === 'output_text')
      .map((x) => x.text)
      .join('\n')
      .trim();
  }
  if (!purpose) return null;
  return {
    purpose,
    args: { command, workdir: args.workdir ?? event.tool_cwd ?? event.cwd },
    nativeName: call.name,
  };
}
export async function transcript(path) {
  if (!path) return [];
  const file = await open(path, 'r');
  try {
    const { size } = await file.stat(),
      start = Math.max(0, size - 2 * 1024 * 1024),
      buffer = Buffer.alloc(size - start);
    await file.read(buffer, 0, buffer.length, start);
    const lines = buffer.toString('utf8').split('\n');
    if (start) lines.shift();
    return lines.flatMap((line) => {
      try {
        return [JSON.parse(line)];
      } catch {
        return [];
      }
    });
  } finally {
    await file.close();
  }
}
export function sourceResult(_tool, _args, result) {
  if (typeof result.text !== 'string') return null;
  return {
    content: [{ type: 'text', text: result.text }],
    output: { output: result.text, exit: 0 },
  };
}
export const readWindow = () => null;
export const commandMode = (prompt) =>
  typeof prompt === 'string'
    ? /^\/prune(?:\/|\s+)(on|off|status)\s*$/.exec(prompt.trim())?.[1]
    : undefined;
// Feedback over 2,500 host tokens is spilled to a file. A conservative UTF-8
// byte bound avoids a second host truncation after our own token-budget check.
export const deliverable = (text) =>
  typeof text === 'string' && Buffer.byteLength(text, 'utf8') <= 2000;

export function successfulOutput(rows, event) {
  const completed = rows.findLast(
    (r) =>
      r?.type === 'event_msg' &&
      r.payload?.type === 'item_completed' &&
      r.payload.turn_id === event.turn_id &&
      r.payload.item?.type === 'CommandExecution' &&
      r.payload.item.id === event.tool_use_id,
  )?.payload.item;
  return (
    completed?.status === 'completed' &&
    completed.exit_code === 0 &&
    completed.source === 'unified_exec_startup' &&
    typeof event.tool_response === 'string' &&
    completed.aggregated_output === event.tool_response
  );
}
