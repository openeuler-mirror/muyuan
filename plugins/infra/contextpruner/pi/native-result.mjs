const text = (result) =>
  Array.isArray(result.content) && result.content.length === 1 && result.content[0].type === 'text'
    ? result.content[0].text
    : null;

/** An internal envelope for the shared source router; never returned to Pi. */
export function sourceResult(tool, args, result) {
  const raw = text(result);
  if (result.isError || raw === null) return null;
  if (tool === 'read') return { ...result, output: { type: 'pi-read', args } };
  if (result.details?.truncation?.truncated || result.details?.fullOutputPath) return null;
  return { ...result, output: { output: raw, exit: 0 } };
}

/** Verify the bytes Pi actually displayed, including its native continuation footer. */
export function readWindow(result, source, diagnostic = {}) {
  const reject = (reason) => {
    diagnostic.reason = reason;
    return null;
  };
  const raw = text(result),
    args = result.output?.args;
  if (raw === null || !args) return reject('unsupported_native_output');
  const start = args.offset === undefined ? 1 : Math.max(1, args.offset);
  if (
    !Number.isInteger(start) ||
    (args.limit !== undefined && (!Number.isInteger(args.limit) || args.limit < 1))
  )
    return reject('unsupported_native_range');
  const lines = source.toString('utf8').split('\n'),
    truncation = result.details?.truncation;
  let count,
    body,
    footer = '';
  if (truncation?.truncated) {
    if (
      truncation.firstLineExceedsLimit ||
      !Number.isInteger(truncation.outputLines) ||
      truncation.outputLines < 1
    )
      return reject('partial_native_line');
    count = truncation.outputLines;
    body = truncation.content;
    if (typeof body !== 'string' || !raw.startsWith(body))
      return reject('unsupported_native_truncation');
    footer = raw.slice(body.length);
    const expected = new RegExp(
      '^\\n\\n\\[Showing lines ' +
        start +
        '-' +
        (start + count - 1) +
        ' of ' +
        lines.length +
        '(?: \\([^\\]\\n]+ limit\\))?\\. Use offset=' +
        (start + count) +
        ' to continue\\.\\]$',
    );
    if (!expected.test(footer)) return reject('unsupported_native_footer');
  } else {
    count = Math.min(args.limit ?? lines.length, lines.length - start + 1);
    body = lines.slice(start - 1, start - 1 + count).join('\n');
    if (start - 1 + count < lines.length)
      footer =
        '\n\n[' +
        (lines.length - start + 1 - count) +
        ' more lines in file. Use offset=' +
        (start + count) +
        ' to continue.]';
  }
  if (
    count < 1 ||
    lines.slice(start - 1, start - 1 + count).join('\n') !== body ||
    raw !== body + footer
  )
    return reject('source_window_mismatch');
  return { prefix: '', body, displayBody: body, start, lineCount: count, footer };
}
