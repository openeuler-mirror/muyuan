/** Captured native read and shell windows use the whole-definition policy. */
import { realpath } from 'node:fs/promises';
import { readSnapshot } from './snapshot-budget.mjs';
import { audit } from './audit.mjs';
import {
  preselectionConfiguration,
  deliveryConfiguration,
  resourceConfiguration,
} from './defaults.mjs';
import { join, relative } from 'node:path';
import {
  sha256,
  linesWithEnds,
  renderSelection,
  DELIVERY_REVISION,
  DELIVERY_REVISION_NAMED,
} from './entity-prune-core.mjs';
import { EntityEngine } from './entity-engine.mjs';
import { selectEntityResponse, zeroUsage, addUsage } from './slice-selector.mjs';
import { PROFILE, SELECTION_REVISION, MIN_PRUNING_CHARACTERS } from './policy.mjs';

export const textOf = (result) =>
  result.content
    .filter((block) => block.type === 'text')
    .map((block) => block.text)
    .join('\n');
export const supported = (path) => /\.(?:py|c|cc|cpp|cxx|c\+\+|h|hpp|hh|hxx|ipp|inl)$/i.test(path);
export const characterCount = (text) => Array.from(text).length;

export function createReadPruner({
  runtime,
  model,
  output,
  python = 'python3',
  tokenizerPath,
  index = join(output, 'entity-index'),
  headerLanguage,
  preselection,
  delivery,
  timeouts,
  mapping,
}) {
  timeouts = resourceConfiguration('timeouts', timeouts);
  preselection = preselectionConfiguration(preselection);
  delivery = deliveryConfiguration(delivery);
  mapping = resourceConfiguration('mapping', mapping);
  const namedOmissions = delivery.namedOmissions;
  let ordinal = 0,
    engine;
  const getEngine = (cwd) =>
    (engine ??= new EntityEngine({
      python,
      root: cwd,
      index,
      tokenizerPath,
      output,
      headerLanguage,
    }));

  const preflightCache = new Map();
  const auditSnapshots = new Map();
  async function sourceArtifact(source, hash, signal) {
    const path = join(output, 'sources', hash + '.txt');
    if (!auditSnapshots.has(hash)) {
      auditSnapshots.set(hash, audit.write(path, source, { signal }));
      while (auditSnapshots.size > 128) auditSnapshots.delete(auditSnapshots.keys().next().value);
    }
    if (!(await auditSnapshots.get(hash))) {
      auditSnapshots.delete(hash);
      return undefined;
    }
    return path;
  }
  async function unchanged(path, source, signal) {
    const current = await readSnapshot(path, { limits: mapping, signal });
    return current !== null && sha256(source) === sha256(current);
  }
  async function localPreflight(record, root, signal) {
    const key = sha256(
      JSON.stringify({
        path: record.path,
        sha: record.source_sha256,
        start: record.start,
        end: record.end,
        body: record.body_text,
        groups: record.group_windows ?? null,
        protected: record.protected_ranges ?? [],
        policy: preselection,
      }),
    );
    if (preflightCache.has(key)) return preflightCache.get(key);
    const result = await getEngine(root).request(
      'preflight',
      { record: { ...record, preselection } },
      undefined,
      signal,
    );
    if (typeof result.eligible !== 'boolean')
      throw new Error(result.error ?? 'Invalid local preselection result');
    if (result.error) return result;
    preflightCache.set(key, result);
    while (preflightCache.size > 128) preflightCache.delete(preflightCache.keys().next().value);
    return result;
  }
  async function preflightCaptured(params, capture, signal, ctx) {
    const root = await realpath(ctx.cwd),
      path = relative(root, capture.actualPath);
    if (path === '..' || path.startsWith('../') || path.startsWith('/'))
      throw new Error('Outside repository');
    const record = {
      path,
      start: capture.start,
      end: capture.start + linesWithEnds(capture.body).length - 1,
      body_text: capture.body,
      raw_output: capture.displayBody ?? capture.body,
      source_sha256: sha256(capture.source),
      source_snapshot_base64: capture.source.toString('base64'),
      question: params.question ?? '',
      task: capture.task ?? '',
      protected_ranges: capture.protectedRanges ?? [],
      group_windows: capture.groupWindows,
      tool_context: capture.toolContext,
    };
    const timeout = AbortSignal.timeout(timeouts.pruningMs);
    return localPreflight(record, root, signal ? AbortSignal.any([signal, timeout]) : timeout);
  }

  async function pruneCaptured(callId, params, capture, signal, ctx) {
    const number = ++ordinal;
    const started = Date.now(),
      id = `read-${String(number).padStart(4, '0')}`;
    const auditDir = join(output, 'reads', String(number).padStart(4, '0'));
    const {
      original,
      source,
      actualPath,
      body,
      displayBody = body,
      start = 1,
      kind = 'read',
    } = capture;
    const raw = textOf(original);
    const row = {
      kind,
      id,
      raw_output_id: id,
      callId,
      path: params.path,
      arguments: params,
      raw_output: raw,
      originalBytes: Buffer.byteLength(raw),
      returnedBytes: Buffer.byteLength(raw),
      originalCharacters: characterCount(raw),
      minimumPruningCharacters: MIN_PRUNING_CHARACTERS,
      status: 'passthrough',
      reason: null,
      selectorSeconds: 0,
      selectorUsage: zeroUsage(),
      selectorUsageComplete: true,
      selectorCalls: [],
      graphScope: 'file',
      graphSeconds: 0,
      selectionPolicy: 'definitions-and-direct-callees',
      selectionRevision: SELECTION_REVISION,
      deliveryRevision: namedOmissions ? DELIVERY_REVISION_NAMED : DELIVERY_REVISION,
      allow_empty_selection: true,
      ...(capture.provenance ? { shellCapture: capture.provenance } : {}),
    };
    let result = original;
    try {
      // Cheap input checks precede structural preselection and auxiliary requests.
      if (!params.question?.trim()) row.reason = 'missing_question';
      else if (row.originalCharacters < MIN_PRUNING_CHARACTERS) row.reason = 'short_output';
      else if (!supported(params.path)) row.reason = 'unsupported_file';
      else {
        const root = await realpath(ctx.cwd),
          path = relative(root, actualPath);
        if (path === '..' || path.startsWith('../') || path.startsWith('/'))
          throw new Error('Outside repository');
        if (
          !body ||
          !raw.startsWith(displayBody) ||
          linesWithEnds(body).length !== linesWithEnds(displayBody).length
        )
          throw new Error('Unmappable source window');
        Object.assign(row, {
          body_text: displayBody,
          footer: raw.slice(displayBody.length),
          source_sha256: sha256(source),
          source_map: { path, first_file_line: start, body_lines: linesWithEnds(body).length },
          frontendProfile: PROFILE,
        });
        const protectedRanges = capture.protectedRanges ?? [];
        if (
          !protectedRanges.every(
            ([a, b]) =>
              Number.isInteger(a) &&
              Number.isInteger(b) &&
              a >= start &&
              a <= b &&
              b < start + row.source_map.body_lines,
          )
        )
          throw new Error('Invalid protected ranges');
        row.protected_ranges = protectedRanges;
        // Model and graph consume original source; cat/nl numbering belongs to delivery.
        const record = {
          path,
          start,
          end: start + row.source_map.body_lines - 1,
          body_text: body,
          raw_output: raw,
          source_sha256: row.source_sha256,
          task: capture.task ?? '',
          question: params.question,
          source_snapshot_base64: source.toString('base64'),
          tool_context: capture.toolContext ?? { name: 'read', arguments: params },
          selection_group: capture.selectionGroup,
          group_windows: capture.groupWindows,
          protected_ranges: protectedRanges,
          parse_error_scope: preselection.parseErrorScope,
        };
        const { source_snapshot_base64, body_text, raw_output, group_windows, ...inputSummary } =
          record;
        if (group_windows?.length) {
          const artifact = await sourceArtifact(source, row.source_sha256, signal);
          inputSummary.group_windows = group_windows.map((window) => ({
            start: window.start,
            end: window.end,
            sha256: sha256(window.body_text),
            ...(artifact
              ? { sourceArtifact: relative(auditDir, artifact) }
              : { sourceUnavailable: true }),
          }));
        }
        await audit.write(
          join(auditDir, 'input.json'),
          JSON.stringify({ ...inputSummary, originalArtifact: 'original-read.txt' }, null, 2),
          { signal },
        );
        const then = Date.now(),
          combined = signal
            ? AbortSignal.any([signal, AbortSignal.timeout(timeouts.pruningMs)])
            : AbortSignal.timeout(timeouts.pruningMs);
        row.preselection = await localPreflight(record, root, combined);
        row.selection =
          row.preselection && !row.preselection.eligible
            ? {
                decision: 'keep_all',
                reason: 'preselection_' + row.preselection.reason,
                preselection: row.preselection,
              }
            : await getEngine(root).request(
                'select',
                { record },
                async (request, workerSignal) => {
                  const call = { phase: request.phase, usage: zeroUsage(), usageComplete: false };
                  row.selectorCalls.push(call);
                  try {
                    const selected = await selectEntityResponse({
                      runtime,
                      model,
                      ...request,
                      output: join(auditDir, 'selector'),
                      timeoutMs: timeouts.selectorMs,
                      signal: AbortSignal.any([combined, workerSignal]),
                    });
                    addUsage(call.usage, selected.usage);
                    call.usageComplete = selected.usageComplete;
                    return selected.decision;
                  } catch (error) {
                    addUsage(call.usage, error.selectorUsage);
                    call.usageComplete = error.selectorUsageComplete ?? false;
                    throw error;
                  } finally {
                    addUsage(row.selectorUsage, call.usage);
                    row.selectorUsageComplete &&= call.usageComplete;
                  }
                },
                combined,
              );
        row.selectorSeconds = (Date.now() - then) / 1000;
        row.reason = row.selection.reason;
        if (row.selection.file_graph) {
          row.fileGraph = row.selection.file_graph;
          row.graphSeconds = row.fileGraph.lookup_seconds;
        }
        await audit.write(
          join(auditDir, 'selection.json'),
          JSON.stringify(row.selection, null, 2),
          { signal },
        );
        if (!(await unchanged(actualPath, source, combined)))
          row.reason = 'source_changed';
        else if (row.selection.decision === 'keep_entities') {
          const retained = [...row.selection.ranges, ...protectedRanges].sort(
            (a, b) => a[0] - b[0],
          );
          const combinedRanges = [];
          for (const [a, b] of retained) {
            if (combinedRanges.length && a <= combinedRanges.at(-1)[1] + 1)
              combinedRanges.at(-1)[1] = Math.max(b, combinedRanges.at(-1)[1]);
            else combinedRanges.push([a, b]);
          }
          const ranges = combinedRanges.map(([a, b]) => [a - start + 1, b - start + 1]);
          const dropped = new Set(row.selection.graph_selection?.dropped_entity_ids ?? []);
          const omittedDefinitions = namedOmissions
            ? (row.selection.candidates ?? [])
                .filter((c) => dropped.has(c.id))
                .map((c) => ({ name: c.qualified || c.name, start: c.start, end: c.end }))
            : undefined;
          const rendered = renderSelection(row, {
            raw_output_id: id,
            decision: 'keep_ranges',
            keep_output_lines: ranges,
            ...(namedOmissions
              ? { omitted_definitions: omittedDefinitions, max_names: delivery.maxNames ?? 6 }
              : {}),
          });
          if (rendered.text === raw) row.reason = 'entities_cover_full_read';
          else {
            // Count final text including every omission marker and native footer.
            // 这是已完成选择后的交付判定，不增加模型请求或字符阈值。
            const counted = await getEngine(root).request(
              'count_tokens',
              { texts: [raw, rendered.text] },
              undefined,
              combined,
            );
            if (
              !Array.isArray(counted.counts) ||
              counted.counts.length !== 2 ||
              !counted.counts.every((value) => Number.isInteger(value) && value >= 0)
            )
              throw new Error('Invalid token counts');
            row.deliveryTokens = {
              original: counted.counts[0],
              rendered: counted.counts[1],
              saving: counted.counts[0] - counted.counts[1],
              tokenizer: getEngine(root).tokenizer,
            };
            if (!(await unchanged(actualPath, source, combined)))
              row.reason = 'source_changed';
            else if (row.deliveryTokens.saving <= 0) row.reason = 'render_token_overhead_keep_all';
            else {
              result = {
                ...original,
                content: [{ type: 'text', text: rendered.text }],
                details: {
                  ...original.details,
                  entity_selection: {
                    raw_output_id: id,
                    selected_entity_ids: row.selection.selected_entity_ids,
                  },
                },
              };
              row.status = 'pruned';
              row.reason = 'entities_pruned';
              row.ranges = rendered.ranges;
              row.omitted = rendered.omitted;
              row.returnedBytes = Buffer.byteLength(rendered.text);
            }
          }
        } else if (
          [
            'selector_error',
            'invalid_graph_seed',
            'call_resolution_unavailable',
            'unmappable_native_window',
          ].includes(row.selection.reason)
        )
          row.status = 'fallback';
      }
    } catch (error) {
      if (signal?.aborted) throw error;
      row.status = 'fallback';
      row.reason = 'fallback_error';
      row.error = error.name ?? 'Error';
    } finally {
      row.elapsedSeconds = (Date.now() - started) / 1000;
      result = { ...result, ...(row.selectorCalls.length ? { usage: row.selectorUsage } : {}) };
      result = {
        ...result,
        details: {
          ...result.details,
          pruning: {
            reason: row.reason,
            selectorCalls: row.selectorCalls.length,
            deliveryTokens: row.deliveryTokens ?? null,
            omittedRanges: (row.omitted ?? []).map(([a, b]) => [a + start - 1, b + start - 1]),
            protectedRanges: row.protected_ranges ?? [],
            sourceHash: row.source_sha256,
          },
        },
      };
      await audit.write(join(auditDir, 'original-read.txt'), raw, { signal });
      await audit.write(join(auditDir, 'returned-read.txt'), textOf(result), { signal });
      // Large source and selection details already have dedicated artifacts.
      const { raw_output, body_text, selection, ...summary } = row;
      summary.artifactDirectory = auditDir;
      await audit.write(join(auditDir, 'record.json'), JSON.stringify(summary, null, 2), {
        signal,
      });
      await audit.append(join(output, 'read-pruning.jsonl'), JSON.stringify(summary) + '\n', {
        signal,
      });
    }
    return result;
  }

  return { preflightCaptured, pruneCaptured, close: () => engine?.close() };
}
