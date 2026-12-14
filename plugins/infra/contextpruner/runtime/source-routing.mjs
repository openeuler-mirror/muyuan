import { realpath } from 'node:fs/promises';
import { readSnapshot, MappingLimit } from './snapshot-budget.mjs';
import { createHash } from 'node:crypto';
import { isAbsolute, relative, resolve } from 'node:path';

const hash = (bytes) => createHash('sha256').update(bytes).digest('hex');
const sourcePath = (path) => /\.(py|c|cc|cpp|cxx|c\+\+|h|hpp|hh|hxx|ipp|inl)$/i.test(path);
const inside = (root, path) => {
  const rel = relative(root, path);
  return !/^\.\.(?:[\\/]|$)/.test(rel) && !isAbsolute(rel);
};
const text = (result) =>
  typeof result.content === 'string'
    ? result.content
    : Array.isArray(result.content) && result.content.every((x) => x.type === 'text')
      ? result.content.map((x) => x.text).join('\n')
      : null;
export function mergeRanges(ranges) {
  const out = [];
  for (const [a, b] of [...ranges].sort((x, y) => x[0] - y[0])) {
    if (!Number.isInteger(a) || !Number.isInteger(b) || a < 1 || b < a)
      throw new Error('Invalid source interval');
    if (out.length && a <= out.at(-1)[1] + 1) out.at(-1)[1] = Math.max(b, out.at(-1)[1]);
    else out.push([a, b]);
  }
  return out;
}
export class OmissionLedger {
  constructor() {
    this.files = new Map();
  }
  entry(path, sha) {
    if (this.files.get(path)?.sha !== sha) this.files.set(path, { sha, ranges: [] });
    return this.files.get(path);
  }
  protect(path, sha, start, end) {
    return this.entry(path, sha)
      .ranges.map(([a, b]) => [Math.max(a, start), Math.min(b, end)])
      .filter(([a, b]) => a <= b);
  }
  record(path, sha, omitted) {
    const entry = this.files.get(path);
    // Do not resurrect a superseded version after an asynchronous read completes.
    if (!entry || entry.sha !== sha) return;
    entry.ranges = mergeRanges([...entry.ranges, ...omitted]);
  }
}

export function createSourceRouter({
  root,
  mapping,
  minimumChars,
  log,
  getSession,
  readWindow,
  withOutputContent,
  canDeliver = () => true,
  mappingLimits,
}) {
  // This router belongs to one session activation.
  const ledger = new OmissionLedger();
  async function prepare(tool, input, signal) {
    const cwd = resolve(root, input.workdir ?? '.');
    if (tool === 'shell' && !input.background && inside(root, cwd)) {
      return mapping.prepareBashMapping(input.command, cwd, { limits: mappingLimits, signal });
    }
  }
  async function captureOutput(tool, args, original, prepared, signal) {
    let windows = [],
      reason = 'unmapped_output',
      sourceDetected = false;
    if (tool === 'read' && sourcePath(args.path ?? '')) {
      const nativeText = text(original);
      // Native wrappers only add text, so a short entire output cannot contain
      // an eligible body. Avoid opening the source at all in that case.
      if (nativeText !== null && Array.from(nativeText).length < minimumChars)
        return { windows, reason: 'short_output', sourceDetected };
      const path = await realpath(resolve(root, args.path));
      if (inside(root, path)) {
        let source;
        try {
          source = await readSnapshot(path, { limits: mappingLimits, signal });
        } catch (error) {
          if (signal?.aborted || !(error instanceof MappingLimit)) throw error;
          return { windows, reason: error.message, sourceDetected };
        }
        if (!source) return { windows, reason: 'not_regular_file', sourceDetected };
        const diagnostic = {};
        const win = readWindow(original, source, diagnostic);
        if (win)
          windows = [
            {
              ...win,
              actualPath: path,
              source,
              lines: win.lineCount,
              original: { content: [{ type: 'text', text: win.displayBody + win.footer }] },
            },
          ];
        else reason = diagnostic.reason;
        sourceDetected = windows.some((w) => w.body.trim());
      }
    } else if (tool === 'read') reason = 'non_source';
    else if (
      prepared &&
      original.output?.status !== 'running' &&
      !original.output?.truncated &&
      !original.output?.timeout &&
      !original.output?.signal &&
      (original.output?.exit ?? 0) === 0 &&
      typeof original.output?.output === 'string' &&
      Array.isArray(original.content) &&
      original.content[0]?.type === 'text' &&
      original.content[0].text === original.output.output
    ) {
      const mapped = await mapping.mapBashOutput(original.output.output, prepared, { signal });
      if (!mapped.windows.length && mapped.diagnostics?.length)
        reason = mapped.diagnostics[0].reason;
      windows = mapped.windows.filter(
        (w) => inside(root, w.actualPath) && sourcePath(w.actualPath),
      );
      sourceDetected = windows.some((w) => w.body.trim());
    }
    return { windows, reason, sourceDetected };
  }
  async function preflight(tool, input, call, original, prepared, task) {
    const captured = await captureOutput(tool, input, original, prepared, call.signal);
    captured.task = task;
    const groups = new Map(),
      proofs = [],
      windowMetadata = [];
    for (const w of captured.windows) {
      w.sourceHash = hash(w.source);
      const key = w.actualPath + '\n' + w.sourceHash;
      if (Array.from(w.displayBody).length >= minimumChars) {
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push({ start: w.start, end: w.start + w.lines - 1, body_text: w.body });
      }
    }
    for (const w of captured.windows) {
      const end = w.start + w.lines - 1,
        protectedRanges = ledger.protect(w.actualPath, w.sourceHash, w.start, end);
      const result =
        Array.from(w.displayBody).length < minimumChars
          ? { eligible: false, reason: 'short_output' }
          : await getSession().preflightCaptured(
              { path: w.actualPath },
              {
                ...w,
                task,
                protectedRanges,
                groupWindows:
                  tool === 'shell' ? groups.get(w.actualPath + '\n' + w.sourceHash) : undefined,
              },
              call.signal,
              { cwd: root },
            );
      proofs.push(result);
      windowMetadata.push({
        path: relative(root, w.actualPath),
        start: w.start,
        end,
        eligible: result.eligible,
        reason: result.reason,
        candidate_count: result.candidate_count,
        unit_count: result.unit_count,
        removable_tokens: result.removable_tokens,
        protected_ranges: protectedRanges,
      });
      await log({
        event: 'preselection_window',
        stage: 'before_purpose_gate',
        sessionID: call.sessionID,
        callID: call.id,
        tool,
        path: w.actualPath,
        start: w.start,
        end,
        ...result,
      });
    }
    return {
      eligible: proofs.some((p) => p.eligible),
      captured,
      windowMetadata,
      reasons: [...new Set(proofs.length ? proofs.map((p) => p.reason) : [captured.reason])],
    };
  }
  async function execute(tool, input, call, original, captured) {
    const { question, ...args } = input;
    const focused = typeof question === 'string' && !!question.trim();
    const base = { tool, sessionID: call.sessionID, callID: call.id, questionPresent: focused };
    await log({
      event: 'tool_observed',
      ...base,
      focused,
      ...(tool === 'read' ? { path: args.path } : { command: args.command }),
    });
    const cwd = resolve(root, args.workdir ?? '.');
    const originalText = text(original);
    let result = original,
      windows = [],
      reason = 'unmapped_output',
      sourceDetected = false;
    let backendWindows = 0,
      selectorCalls = 0,
      protectedWindows = 0,
      prunedWindows = 0;
    const pendingOmissions = [],
      replacements = [];
    try {
      ({ windows, reason, sourceDetected } = captured);
      const groups = new Map();
      for (const win of windows) {
        win.sourceHash = hash(win.source);
        const key = win.actualPath + '\n' + win.sourceHash;
        if (Array.from(win.displayBody).length >= minimumChars) {
          if (!groups.has(key)) groups.set(key, []);
          groups
            .get(key)
            .push({ start: win.start, end: win.start + win.lines - 1, body_text: win.body });
        }
      }
      for (const win of windows) {
        const end = win.start + win.lines - 1;
        const protection = ledger.protect(win.actualPath, win.sourceHash, win.start, end);
        const eligible = Array.from(win.displayBody).length >= minimumChars;
        const covered =
          protection.length === 1 && protection[0][0] === win.start && protection[0][1] === end;
        const proof = {
          event: 'view_window',
          ...base,
          path: win.actualPath,
          sourceHash: win.sourceHash,
          start: win.start,
          end,
          eligible,
          protectedRanges: protection,
          backendAttempted: false,
          selectorCalls: 0,
          omittedRanges: [],
          pruned: false,
        };
        if (protection.length) protectedWindows++;
        if (!focused) proof.reason = 'missing_question';
        else if (!eligible) proof.reason = 'short_output';
        else if (covered) proof.reason = 'recovery_full_window';
        else {
          proof.backendAttempted = true;
          backendWindows++;
          const response = await getSession().pruneCaptured(
            call.id,
            { path: win.actualPath, offset: win.start, limit: win.lines, question },
            {
              ...win,
              task: captured.task,
              protectedRanges: protection,
              questionSource: 'tool_purpose',
              selectionGroup: tool === 'shell' ? call.id : undefined,
              groupWindows:
                tool === 'shell' ? groups.get(win.actualPath + '\n' + win.sourceHash) : undefined,
              toolContext: {
                name: tool === 'shell' ? 'bash' : 'read',
                arguments: { ...args, question },
                cwd,
              },
            },
            call.signal,
            { cwd: root },
          );
          const audit = response.details?.pruning;
          if (!audit) throw new Error('Missing pruning backend evidence');
          proof.reason = audit.reason;
          proof.selectorCalls = audit.selectorCalls;
          proof.deliveryTokens = audit.deliveryTokens;
          selectorCalls += audit.selectorCalls;
          if (response.details?.entity_selection) {
            const rendered = text(response);
            if (rendered === null || !Array.isArray(audit.omittedRanges))
              throw new Error('Invalid selected output');
            proof.pruned = true;
            proof.omittedRanges = audit.omittedRanges;
            prunedWindows++;
            replacements.push({ ...win, text: rendered });
            pendingOmissions.push({
              path: win.actualPath,
              sha: win.sourceHash,
              ranges: audit.omittedRanges,
            });
          }
        }
        await log(proof);
      }
      if (replacements.length) {
        if (tool === 'read') {
          const win = replacements[0];
          const body =
            win.footer && win.text.endsWith(win.footer)
              ? win.text.slice(0, -win.footer.length)
              : win.text;
          result = {
            ...original,
            content: [{ type: 'text', text: win.prefix + win.text }],
            output: withOutputContent(original.output, body),
            metadata: {
              ...original.metadata,
              contextPruner: { activationProtocol: 'contextpruner-gate-v1', numberedContent: true },
            },
          };
        } else {
          let selected = original.output.output;
          for (const win of replacements.sort((a, b) => b.left - a.left))
            selected = selected.slice(0, win.left) + win.text + selected.slice(win.right);
          result = {
            ...original,
            output: { ...original.output, output: selected },
            content: [{ ...original.content[0], text: selected }, ...original.content.slice(1)],
            metadata: {
              ...original.metadata,
              contextPruner: {
                activationProtocol: 'contextpruner-gate-v1',
                windows: replacements.length,
              },
            },
          };
        }
        if (!canDeliver(text(result))) {
          await log({
            event: 'delivery_rejected',
            ...base,
            reason: 'host_delivery_limit',
            originalBytes: Buffer.byteLength(originalText),
            selectedBytes: Buffer.byteLength(text(result)),
          });
          throw new Error('Host delivery limit exceeded');
        }
        for (const item of pendingOmissions) ledger.record(item.path, item.sha, item.ranges);
        reason = 'pruned';
        await log({
          event: 'pruning_result',
          ...base,
          questionSource: 'tool_purpose',
          originalChars: originalText.length,
          selectedChars: text(result).length,
          savedChars: originalText.length - text(result).length,
        });
      } else if (sourceDetected && !focused) reason = 'missing_question';
      else if (backendWindows) reason = 'backend_keep_all';
      else if (protectedWindows) reason = 'recovery_full_window';
      else if (windows.length) reason = 'short_output';
    } catch (error) {
      if (call.signal?.aborted) throw error;
      result = original;
      reason = 'adapter_fallback';
      prunedWindows = 0;
      await log({
        event: 'view_adapter_error',
        ...base,
        errorType: error?.name,
        message: String(error.message),
      });
    }
    const delivered = text(result);
    await log({
      event: 'view_decision',
      ...base,
      reason,
      sourceDetected,
      mappedWindows: windows.length,
      eligibleWindows: windows.filter((w) => Array.from(w.displayBody).length >= minimumChars)
        .length,
      backendWindows,
      selectorCalls,
      protectedWindows,
      prunedWindows,
      missingQuestion: sourceDetected && !focused,
      nativeSha256: originalText === null ? null : hash(originalText),
      deliveredSha256: delivered === null ? null : hash(delivered),
      originalChars: originalText?.length ?? null,
      deliveredChars: delivered?.length ?? null,
    });
    return result;
  }
  return { execute, prepare, preflight };
}
