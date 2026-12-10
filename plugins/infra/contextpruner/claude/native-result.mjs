const text = (result) =>
  result.content?.length === 1 && result.content[0].type === 'text' ? result.content[0].text : null;

export function sourceResult(tool, args, result) {
  const raw = text(result);
  if (result.isError || typeof raw !== 'string') return null;
  return { ...result, output: tool === 'read' ? { args } : { output: raw, exit: 0 } };
}

// Match the actual numbered result against the file; keep its original numbers.
export function readWindow(result, source, diagnostic = {}) {
  const reject = (reason) => {
    diagnostic.reason = reason;
    return null;
  };
  const raw = text(result),
    args = result.output?.args;
  if (typeof raw !== 'string' || !args) return reject('unsupported_native_output');
  const start = Math.max(1, args.offset ?? 1),
    lines = source.toString('utf8').split('\n');
  if (!Number.isInteger(start)) return reject('unsupported_native_range');
  const displayed = raw.split('\n'),
    body = [],
    visible = [];
  for (const line of displayed) {
    const match = /^\s*(\d+)(?:\t|→)(.*)$/.exec(line.replace(/\r$/, ''));
    if (!match) break;
    const index = start - 1 + body.length;
    if (Number(match[1]) !== index + 1 || match[2] !== lines[index]?.replace(/\r$/, ''))
      return reject('source_window_mismatch');
    body.push(lines[index]);
    visible.push(line);
  }
  if (!body.length) return reject('unsupported_native_output');
  let displayBody = visible.join('\n'),
    footer = raw.slice(displayBody.length);
  if (footer && !/^\n*(?:<system-reminder>[\s\S]*<\/system-reminder>\s*)?$/.test(footer))
    return reject('unsupported_native_footer');
  // Claude numbers the empty row after a final newline. Keep trailing blank
  // rows outside the selectable window so numbered/raw line counts agree.
  while (body.length && body.at(-1) === '') {
    body.pop();
    visible.pop();
  }
  if (!body.length) return reject('empty_source_window');
  displayBody = visible.join('\n');
  footer = raw.slice(displayBody.length);
  return { prefix: '', body: body.join('\n'), displayBody, start, lineCount: body.length, footer };
}
