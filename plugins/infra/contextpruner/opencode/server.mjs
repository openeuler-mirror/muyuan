/** OpenCode native result handling and adapter entry. */
import { setupOpenCode } from './adapter.mjs';
const textOf = (content) =>
  typeof content === 'string'
    ? content
    : Array.isArray(content) && content.every((p) => p.type === 'text')
      ? content.map((p) => p.text).join('\n')
      : null;

export const withOutputContent = (output, content) => {
  const prototype = output && Object.getPrototypeOf(output);
  if (!prototype || prototype === Object.prototype) return { ...output, content };
  return new output.constructor({ ...output, content });
};
/** Native output is authoritative, including negative offsets and fallback tail pages. */
export function readWindow(result, source, diagnostic = {}) {
  const reject = (reason) => {
    diagnostic.reason = reason;
    return null;
  };
  const out = result.output,
    raw = textOf(result.content);
  if (
    !out ||
    raw === null ||
    !['file', 'text-page'].includes(out.type) ||
    out.encoding === 'base64'
  )
    return reject('unsupported_native_output');
  const start = out.type === 'text-page' ? out.offset : 1;
  if (!Number.isInteger(start) || start < 1 || typeof out.content !== 'string' || !out.content)
    return reject('invalid_native_window');
  const nativeBody = out.type === 'file' ? out.content.replace(/\n$/, '') : out.content;
  const lines = nativeBody.split('\n');
  const sourceLines = source.toString('utf8').split('\n');
  const sourceWindow = sourceLines.slice(start - 1, start - 1 + lines.length);
  // OpenCode normalizes CRLF in text pages, but the graph must receive original bytes.
  const comparable =
    out.type === 'text-page'
      ? sourceWindow.map((line) => (line.endsWith('\r') ? line.slice(0, -1) : line))
      : sourceWindow;
  if (sourceWindow.length !== lines.length || comparable.join('\n') !== nativeBody)
    return reject('source_window_mismatch');
  const display = lines.map((line, i) => `${start + i}: ${line}`).join('\n');
  const first = raw.indexOf('\n') + 1;
  if (!first || raw.slice(first, first + display.length) !== display)
    return reject('numbered_output_mismatch');
  const footer = raw.slice(first + display.length);
  if (footer && !/^\n\[Output truncated\./.test(footer)) return reject('unsupported_native_footer');
  let body = sourceWindow.join('\n');
  // Retain the physical terminator of a selected blank line, never invent an EOF line.
  if (['', '\r'].includes(sourceWindow.at(-1)) && start - 1 + lines.length < sourceLines.length)
    body += '\n';
  return {
    prefix: raw.slice(0, first),
    body,
    lineCount: lines.length,
    displayBody: display,
    start,
    footer,
  };
}

export async function setupPruning(ctx, config, injected = {}) {
  if (config.enabled === false) return () => {};
  if (config.activationProtocol !== 'contextpruner-gate-v1')
    throw new Error('Unsupported ContextPruner activation protocol');
  return setupOpenCode(ctx, config, injected, { readWindow, withOutputContent });
}
