import { glob, realpath, stat } from 'node:fs/promises';
import { basename, isAbsolute, relative, resolve } from 'node:path';
import { SnapshotBudget, MappingLimit } from './snapshot-budget.mjs';
import { parse, LangVariant } from 'sh-syntax';
import { linesWithEnds, sha256 } from './entity-prune-core.mjs';

export const MAPPING_REVISION = 'bash-ast-exact-source-v1';
const sourceExtension = /\.(?:py|c|cc|cpp|cxx|c\+\+|h|hpp|hh|hxx|ipp|inl)$/i;
const sourceCommands = new Set([
  'cat',
  'sed',
  'head',
  'tail',
  'nl',
  'grep',
  'egrep',
  'fgrep',
  'rg',
  'awk',
]);
const searchCommands = new Set(['grep', 'egrep', 'fgrep', 'rg']);
const withoutEnd = (line) => line.replace(/\r?\n$/, '');
const inside = (root, path) => {
  const rel = relative(root, path);
  return rel !== '..' && !rel.startsWith('../') && !isAbsolute(rel);
};
const cloneState = (state) => ({ cwd: state.cwd, vars: { ...state.vars } });

// Only literal words and locally known, simple variables are resolved. Parsing never executes expansions.
function wordValue(word, vars, quoted = false) {
  if (!word?.parts) return null;
  let value = '';
  for (const part of word.parts) {
    let piece;
    if (part.type === 'Lit') piece = part.value.replace(/\\(.)/gs, '$1');
    else if (part.type === 'SglQuoted' && !part.dollar) piece = part.value;
    else if (part.type === 'DblQuoted') piece = wordValue(part, vars, true);
    else if (
      part.type === 'ParamExp' &&
      !part.exp &&
      !part.index &&
      !part.slice &&
      !part.repl &&
      !part.excl &&
      !part.length
    ) {
      piece = vars[part.param?.value] ?? null;
      if (!quoted && piece !== null && /\s/.test(piece)) piece = null;
    } else piece = null;
    if (piece === null) return null;
    value += piece;
  }
  return value;
}

function sourceOperands(utility, args) {
  const takesValue = new Set([
    '-e',
    '-f',
    '-A',
    '-B',
    '-C',
    '-m',
    '-g',
    '-t',
    '-T',
    '-n',
    '-b',
    '-s',
    '-w',
    '--regexp',
    '--file',
    '--after-context',
    '--before-context',
    '--context',
    '--max-count',
    '--glob',
    '--type',
    '--type-not',
    '--encoding',
    '--color',
    '--colors',
    '--lines',
    '--bytes',
    '--field-match-separator',
    '--field-context-separator',
  ]);
  const operands = [];
  let options = true,
    expressionProvided = false;
  for (let i = 0; i < args.length; i++) {
    const arg = args[i];
    if (arg === '--' && options) {
      options = false;
      continue;
    }
    if (arg?.startsWith('-') && options && arg !== '-') {
      if (
        ['-e', '-f', '--regexp', '--file'].includes(arg) ||
        /^-(?:e|f).+/.test(arg) ||
        /^--(?:regexp|file)=/.test(arg)
      )
        expressionProvided = true;
      const flagOnly =
        ((searchCommands.has(utility) || utility === 'sed') && ['-n', '-s'].includes(arg)) ||
        (utility === 'cat' && ['-n', '-b', '-s'].includes(arg));
      if (takesValue.has(arg) && !flagOnly) i++;
      continue;
    }
    operands.push(arg);
  }
  if ((searchCommands.has(utility) || ['sed', 'awk'].includes(utility)) && !expressionProvided)
    operands.shift();
  return operands.filter((value) => value !== null && value !== '-');
}

export async function analyzeBash(command, cwd) {
  const plan = {
    revision: MAPPING_REVISION,
    parser: 'sh-syntax@0.8.4',
    commands: [],
    paths: [],
    diagnostics: [],
    search: false,
    numbered: false,
  };
  let ast;
  try {
    ast = await parse(command, { variant: LangVariant.LangBash });
  } catch (error) {
    plan.diagnostics.push({ reason: 'parse_error', message: error.message });
    return plan;
  }
  async function statements(items, state) {
    for (const item of items ?? []) await statement(item, state);
  }
  async function statement(item, state) {
    const node = item?.cmd;
    if (!node) return;
    if (node.type === 'BinaryCmd') {
      // mvdan/sh token values: &&=11, ||=12, |=13, |&=14.
      if ([13, 14].includes(node.op)) {
        await statement(node.x, cloneState(state));
        await statement(node.y, cloneState(state));
      } else {
        const before = cloneState(state);
        await statement(node.x, state);
        await statement(node.y, state);
        if (node.op === 12) {
          state.cwd = before.cwd;
          state.vars = before.vars;
          plan.diagnostics.push({ reason: 'conditional_state_uncertain' });
        }
      }
      return;
    }
    if (node.type === 'Subshell' || node.type === 'Block') {
      await statements(node.stmts, node.type === 'Subshell' ? cloneState(state) : state);
      return;
    }
    if (node.type !== 'CallExpr') {
      plan.diagnostics.push({ reason: 'unsupported_shell_construct', type: node.type });
      return;
    }
    const local = cloneState(state);
    for (const assignment of node.assigns ?? []) {
      local.vars[assignment.name?.value] =
        assignment.append || assignment.index ? null : wordValue(assignment.value, local.vars);
    }
    if (!node.args.length) {
      state.vars = local.vars;
      return;
    }
    // Prefix assignments do not participate in expansion of the command's argument words.
    let args = node.args.map((word) => wordValue(word, state.vars));
    if (['command', 'env'].includes(args[0])) {
      args = args.slice(1);
      while (args[0]?.startsWith('-') || /^[A-Za-z_][A-Za-z_0-9]*=/.test(args[0] ?? ''))
        args.shift();
    }
    const utility = basename(args[0] ?? '');
    const row = { utility, args: args.slice(1), cwd: state.cwd, start: item.start, end: item.end };
    plan.commands.push(row);
    if (args.some((arg) => arg === null))
      plan.diagnostics.push({ reason: 'dynamic_word', utility });
    if (utility === 'cd') {
      const directory = args.slice(1).filter((arg) => arg !== '--')[0];
      if (directory && !directory.startsWith('-')) {
        try {
          const next = resolve(state.cwd, directory);
          if ((await stat(next)).isDirectory()) {
            state.cwd = next;
            state.vars.PWD = next;
          }
        } catch {
          plan.diagnostics.push({ reason: 'unresolved_cd', directory });
        }
      }
      return;
    }
    if (['bash', 'sh'].includes(utility)) {
      const index = args.findIndex((arg) => /^-[^-]*c/.test(arg ?? ''));
      if (index > 0 && args[index + 1]) {
        const nested = await analyzeBash(args[index + 1], state.cwd);
        plan.commands.push(...nested.commands);
        plan.paths.push(...nested.paths);
        plan.diagnostics.push(...nested.diagnostics);
        plan.search ||= nested.search;
        plan.numbered ||= nested.numbered;
      }
      return;
    }
    if (!sourceCommands.has(utility)) return;
    plan.search ||= searchCommands.has(utility);
    plan.numbered ||=
      plan.search ||
      utility === 'nl' ||
      (utility === 'cat' && args.some((arg) => /^-[^-]*[nb]/.test(arg ?? '')));
    const operands = sourceOperands(utility, args.slice(1));
    for (const redirect of item.redirs ?? []) {
      if (redirect.op === 65) operands.push(wordValue(redirect.word, state.vars));
    }
    for (const value of operands) {
      if (value && sourceExtension.test(value))
        plan.paths.push({ path: resolve(state.cwd, value), utility, cwd: state.cwd });
    }
  }
  await statements(ast.stmts, { cwd: resolve(cwd), vars: { PWD: resolve(cwd) } });
  return plan;
}

async function snapshot(path, root, stage, budget) {
  budget.visit(path);
  const actualPath = await realpath(path);
  if (!inside(root, actualPath) || !sourceExtension.test(actualPath)) return null;
  const source = await budget.read(actualPath);
  if (!source) return null;
  const decoded = source.toString('utf8');
  if (!Buffer.from(decoded).equals(source) || source.includes(0)) return null;
  const sourceLines = linesWithEnds(decoded),
    starts = new Map();
  sourceLines.forEach((line, index) => {
    if (index % 256 === 0) budget.check();
    const text = withoutEnd(line);
    if (!text.trim()) return;
    if (!starts.has(text)) starts.set(text, []);
    starts.get(text).push(index);
  });
  return { actualPath, source, hash: sha256(source), sourceLines, starts, stage };
}

export async function prepareBashMapping(command, cwd, { limits, signal } = {}) {
  const budget = new SnapshotBudget(limits);
  budget.phase(signal);
  const root = await budget.wait(realpath(cwd));
  const plan = await budget.wait(analyzeBash(command, root));
  const snapshots = new Map();
  try {
    for (const candidate of plan.paths) {
      budget.check();
      const paths = /[*?[]/.test(candidate.path) ? glob(candidate.path) : [candidate.path];
      const iterator = paths[Symbol.asyncIterator]?.() ?? paths[Symbol.iterator]();
      try {
        for (;;) {
          const item = await budget.wait(Promise.resolve(iterator.next()));
          if (item.done) break;
          budget.visit(item.value);
          try {
            const file = await budget.wait(snapshot(item.value, root, 'before_execution', budget));
            if (file) snapshots.set(file.actualPath, file);
          } catch (error) {
            if (error instanceof MappingLimit || signal?.aborted) throw error;
            plan.diagnostics.push({
              reason: 'candidate_unavailable',
              path: item.value,
              code: error.code,
            });
          }
        }
      } finally {
        Promise.resolve(iterator.return?.()).catch(() => {});
      }
    }
    return { root, plan, snapshots, budget };
  } catch (error) {
    if (!(error instanceof MappingLimit) && !signal?.aborted) throw error;
    snapshots.clear();
    plan.diagnostics.push({ reason: signal?.aborted ? 'mapping_cancelled' : error.message });
    return { root, plan, snapshots, budget, disabled: true };
  }
}

function outputLabel(text) {
  const numbered = text.match(
    /^(.+\.(?:py|c|cc|cpp|cxx|c\+\+|h|hpp|hh|hxx|ipp|inl))([:-])(\d+)\2(.*)$/i,
  );
  if (numbered)
    return { path: numbered[1], line: Number(numbered[3]), text: numbered[4], format: 'path_line' };
  const named = text.match(/^(.+\.(?:py|c|cc|cpp|cxx|c\+\+|h|hpp|hh|hxx|ipp|inl)):(.*)$/i);
  return named ? { path: named[1], line: null, text: named[2], format: 'path' } : null;
}

export async function mapBashOutput(text, prepared, { signal } = {}) {
  if (prepared.disabled) return { windows: [], diagnostics: prepared.plan.diagnostics, files: [] };
  const budget = prepared.budget ?? new SnapshotBudget();
  budget.phase(signal);
  try {
    return await budget.wait(mapOutput(text, prepared, budget));
  } catch (error) {
    if (!(error instanceof MappingLimit) && !signal?.aborted) throw error;
    return {
      windows: [],
      files: [],
      diagnostics: [{ reason: signal?.aborted ? 'mapping_cancelled' : error.message }],
    };
  }
}

async function mapOutput(text, prepared, budget) {
  const { root, plan, snapshots } = prepared;
  const diagnostics = [...plan.diagnostics],
    changed = new Set(),
    aliases = new Map();
  const lines = linesWithEnds(text),
    offsets = [0];
  for (const line of lines) offsets.push(offsets.at(-1) + line.length);
  // Search output supplies paths even when the command searched a directory or a dynamic file set.
  if (plan.search) {
    const labels = new Set(
      lines.map((line) => outputLabel(withoutEnd(line))?.path).filter(Boolean),
    );
    const directories = new Set([
      root,
      ...plan.commands
        .filter((command) => searchCommands.has(command.utility))
        .map((command) => command.cwd),
    ]);
    for (const label of labels) {
      const matches = new Set();
      for (const directory of directories) {
        try {
          const file = await snapshot(resolve(directory, label), root, 'after_execution', budget);
          if (file) {
            matches.add(file.actualPath);
            if (!snapshots.has(file.actualPath)) snapshots.set(file.actualPath, file);
          }
        } catch (error) {
          if (error instanceof MappingLimit || budget.signal?.aborted) throw error;
          /* A label is only accepted when it resolves to a real supported file. */
        }
      }
      aliases.set(label, matches);
    }
  }
  for (const file of snapshots.values()) {
    try {
      const current = await budget.read(file.actualPath);
      if (!current || sha256(current) !== file.hash) changed.add(file.actualPath);
    } catch (error) {
      if (error instanceof MappingLimit || budget.signal?.aborted) throw error;
      changed.add(file.actualPath);
    }
  }
  for (const path of changed) diagnostics.push({ reason: 'source_changed_during_execution', path });
  const files = [...snapshots.values()].filter((file) => !changed.has(file.actualPath));
  const variants = lines.map((line) => {
    const raw = withoutEnd(line),
      label = plan.search ? outputLabel(raw) : null;
    if (label) return [{ ...label, paths: aliases.get(label.path) ?? new Set() }];
    const options = [{ text: raw, line: null, format: 'plain' }];
    const numbered = plan.numbered && raw.match(/^\s*(\d+)(?:\t|[:-])(.*)$/);
    if (numbered) options.push({ text: numbered[2], line: Number(numbered[1]), format: 'line' });
    return options;
  });
  const fits = (variant, file, index) =>
    (!variant.paths || variant.paths.has(file.actualPath)) &&
    (variant.line === null || variant.line === index + 1) &&
    variant.text === withoutEnd(file.sourceLines[index] ?? '\0');
  const windows = [];
  for (let index = 0; index < lines.length; ) {
    budget.check();
    let best = [],
      longest = 0;
    for (const file of files) {
      for (const variant of variants[index]) {
        const starts =
          variant.line === null ? (file.starts.get(variant.text) ?? []) : [variant.line - 1];
        for (const first of starts) {
          budget.check();
          if (first < 0 || !fits(variant, file, first)) continue;
          let count = 0;
          while (
            index + count < lines.length &&
            first + count < file.sourceLines.length &&
            variants[index + count].some(
              (next) => next.format === variant.format && fits(next, file, first + count),
            )
          ) {
            if (count % 256 === 0) budget.check();
            count++;
          }
          if (count > longest) {
            longest = count;
            best = [];
          }
          if (
            count === longest &&
            !best.some((match) => match.actualPath === file.actualPath && match.first === first)
          )
            best.push({ ...file, first, count, format: variant.format });
        }
      }
    }
    if (!longest) {
      index++;
      continue;
    }
    if (best.length !== 1) {
      diagnostics.push({
        reason: 'ambiguous_source',
        outputStartLine: index + 1,
        lines: longest,
        candidates: best.map((match) => ({ path: match.actualPath, firstLine: match.first + 1 })),
      });
      index += longest;
      continue;
    }
    const match = best[0],
      displayBody = lines.slice(index, index + longest).join('');
    const body = match.sourceLines.slice(match.first, match.first + longest).join('');
    windows.push({
      actualPath: match.actualPath,
      source: match.source,
      start: match.first + 1,
      body,
      displayBody,
      left: offsets[index],
      right: offsets[index + longest],
      outputStartLine: index + 1,
      lines: longest,
      original: { content: [{ type: 'text', text: displayBody }] },
      kind: 'bash_source',
      provenance: {
        revision: MAPPING_REVISION,
        format: match.format,
        snapshotStage: match.stage,
        sourceHash: match.hash,
        verification: 'every_payload_line_equals_source',
        outputStartLine: index + 1,
        outputEndLine: index + longest,
      },
    });
    index += longest;
  }
  return {
    windows,
    diagnostics,
    files: files.map((file) => ({ path: file.actualPath, hash: file.hash, stage: file.stage })),
  };
}
