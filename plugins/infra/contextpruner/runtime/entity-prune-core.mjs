import { createHash } from 'node:crypto';

export const DELIVERY_REVISION = 'source-window-inline-gaps-v1';
export const DELIVERY_REVISION_NAMED = 'source-window-inline-gaps-named-v1';
// Named gap: the omitted complete definitions inside it, each with its file line range.
export function omissionMarker(a, b, definitions, maxNames = 6) {
  if (!definitions) return `[omitted lines ${a}-${b}]`;
  const inside = definitions
    .filter((d) => d.start >= a && d.end <= b)
    .sort((x, y) => x.start - y.start || x.end - y.end);
  if (!inside.length) return `[omitted lines ${a}-${b}]`;
  // A single definition spans the gap: its range is the marker range.
  if (inside.length === 1) return `[omitted lines ${a}-${b}: ${inside[0].name}]`;
  const shown = inside.slice(0, maxNames).map((d) => `${d.name} (${d.start}-${d.end})`);
  const more = inside.length - shown.length;
  return `[omitted lines ${a}-${b}: ${shown.join(', ')}${more > 0 ? `, +${more} more` : ''}]`;
}
export const sha256 = (value) => createHash('sha256').update(value).digest('hex');
export function linesWithEnds(text) {
  if (!text) return [];
  const parts = text.split('\n');
  const lines = parts.slice(0, -1).map((line) => line + '\n');
  if (parts.at(-1) !== '') lines.push(parts.at(-1));
  return lines;
}
export function normalizeRanges(ranges, size, allowEmpty = false) {
  if (!Array.isArray(ranges) || (!ranges.length && !allowEmpty)) throw new Error('empty_ranges');
  const sorted = ranges
    .map((r) => {
      if (
        !Array.isArray(r) ||
        r.length !== 2 ||
        !r.every(Number.isInteger) ||
        r[0] < 1 ||
        r[1] < r[0] ||
        r[1] > size
      )
        throw new Error('invalid_range');
      return [...r];
    })
    .sort((a, b) => a[0] - b[0]);
  const merged = [];
  for (const r of sorted) {
    if (merged.length && r[0] <= merged.at(-1)[1] + 1)
      merged.at(-1)[1] = Math.max(merged.at(-1)[1], r[1]);
    else merged.push(r);
  }
  return merged;
}
export function renderSelection(record, decision) {
  if (decision.raw_output_id !== record.raw_output_id) throw new Error('wrong_raw_output_id');
  if (decision.decision === 'keep_all')
    return { text: record.raw_output, ranges: null, omitted: [] };
  if (decision.decision !== 'keep_ranges') throw new Error('invalid_decision');
  const lines = linesWithEnds(record.body_text);
  const ranges = normalizeRanges(
    decision.keep_output_lines,
    lines.length,
    record.allow_empty_selection === true,
  );
  const omitted = [];
  let start = 1;
  for (const [a, b] of ranges) {
    if (a > start) omitted.push([start, a - 1]);
    start = b + 1;
  }
  if (start <= lines.length) omitted.push([start, lines.length]);
  if (!omitted.length) return { text: record.raw_output, ranges, omitted };
  const fileLine = (n) => record.source_map.first_file_line + n - 1;
  const named = Array.isArray(decision.omitted_definitions) ? decision.omitted_definitions : null;
  const maxNames =
    Number.isInteger(decision.max_names) && decision.max_names > 0 ? decision.max_names : 6;
  const marker = (a, b) => omissionMarker(fileLine(a), fileLine(b), named, maxNames);
  // Write the file/range once and mark omissions in place. Retained source stays
  // verbatim; offsets and omitted ranges preserve its original line numbering.
  let text = `[${record.source_map.path}: ${fileLine(1)}-${fileLine(lines.length)}; gaps marked]\n`;
  let cursor = 1;
  for (const [a, b] of ranges) {
    if (a > cursor) text += marker(cursor, a - 1) + '\n';
    text += lines.slice(a - 1, b).join('');
    if (!text.endsWith('\n')) text += '\n';
    cursor = b + 1;
  }
  if (cursor <= lines.length) text += marker(cursor, lines.length) + '\n';
  text += record.footer;
  return { text, ranges, omitted };
}
