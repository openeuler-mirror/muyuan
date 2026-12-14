import { realpath } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { join } from 'node:path';
import { audit } from './audit.mjs';
import { pruningConfiguration } from './defaults.mjs';
import { createReadPruner } from './read-pruning.mjs';
import * as mapping from './bash-source-map.mjs';
import { MIN_PRUNING_CHARACTERS } from './policy.mjs';
import { createSourceRouter } from './source-routing.mjs';
import { selectorRuntime } from './transport.mjs';
import {
  PURPOSE_GATE_PROTOCOL,
  PURPOSE_GATE_INPUT,
  makePurposeGatePayload,
  parsePurposeGate,
  gateReadMetadata,
  requestPurposeGate,
} from './gate.mjs';

const sha = (value) => createHash('sha256').update(value).digest('hex');
const text = (result) =>
  typeof result.content === 'string'
    ? result.content
    : Array.isArray(result.content) && result.content.every((part) => part.type === 'text')
      ? result.content.map((part) => part.text).join('\n')
      : null;

/** One activation's shared preparation, Gate, selection and fallback lifecycle. */
export async function createHostPruner(settings, context, injected = {}) {
  const config = pruningConfiguration(settings);
  const {
    cwd,
    sessionID,
    lease,
    host,
    readWindow,
    sourceResult,
    canDeliver,
    withOutputContent = (output, content) => ({ ...output, content }),
    deliver = (result) => ({ content: result.content }),
    gateHeaders = {},
  } = context;
  const root = await realpath(cwd),
    signal = lease.controller.signal;
  let engine,
    closed = false;
  const current = () => !closed && !signal.aborted;
  const log = async (record) => {
    if (!current()) return;
    await audit.append(
      join(config.auditRoot, host + '-integration.jsonl'),
      JSON.stringify({
        at: new Date().toISOString(),
        host,
        component: 'contextpruner',
        sessionID,
        activationID: lease.id,
        activationProtocol: PURPOSE_GATE_PROTOCOL,
        ...record,
      }) + '\n',
    );
  };
  const getSession = () => {
    if (!current()) throw new Error('Pruning disabled');
    return (engine ??= (injected.createBackend ?? createReadPruner)({
      runtime:
        injected.runtime ??
        selectorRuntime({
          ...config.selector,
          observe: (record) => log({ event: 'selector_response', ...record }),
        }),
      model: { id: config.selector.modelId },
      output: join(config.auditRoot, sha(sessionID), lease.id),
      python: config.python,
      tokenizerPath: config.tokenizer,
      preselection: config.preselection,
      delivery: config.delivery,
      timeouts: config.timeouts,
      mapping: config.mapping,
    }));
  };
  const router = createSourceRouter({
    root,
    mapping: injected.mapping ?? mapping,
    minimumChars: MIN_PRUNING_CHARACTERS,
    log,
    getSession,
    readWindow,
    canDeliver,
    mappingLimits: config.mapping,
    withOutputContent,
  });
  await log({ event: 'loaded', delivery: config.delivery });

  return {
    async prepare(tool, args, callID, task, hostSignal) {
      const routedTool = tool === 'read' ? 'read' : 'shell';
      const call = {
        sessionID,
        id: callID,
        signal: hostSignal ? AbortSignal.any([hostSignal, signal]) : signal,
      };
      const captured = { tool, routedTool, args, callID, task, call };
      if (!current() || call.signal.aborted) return captured;
      try {
        captured.prepared = await router.prepare(routedTool, args, call.signal);
      } catch (error) {
        captured.preparationFailed = true;
        await log({
          event: 'pruning_fallback',
          callID,
          reason: error.name === 'MappingLimit' ? error.message : 'preparation_error',
          errorType: error.name,
        });
      }
      return captured;
    },

    async finish(captured, native) {
      if (!current() || captured.call.signal.aborted || captured.preparationFailed) return;
      const { tool, routedTool, args, callID, task, prepared, purpose } = captured;
      // Native execution has finished: only auxiliary work spends this budget.
      const call = {
        ...captured.call,
        signal: AbortSignal.any([
          captured.call.signal,
          AbortSignal.timeout(config.timeouts.pruningMs),
        ]),
      };
      const base = { tool, callID };
      let stage = 'preselection';
      try {
        if (typeof purpose !== 'string' || !purpose.trim()) return;
        Object.assign(base, { purposeSha256: sha(purpose), purposeChars: purpose.length });
        const original = sourceResult(tool, args, native);
        if (!original) return;
        const output = text(original);
        const unchanged = { outputSha256: output === null ? null : sha(output) };
        await log({
          event: 'tool_purpose',
          ...base,
          purpose,
          nativeArguments: args,
          questionSource: 'tool_purpose',
        });
        if (output === null || typeof task !== 'string' || !task.trim()) {
          await log({
            event: 'gate_decision',
            ...base,
            ...unchanged,
            prune: false,
            gateRequests: 0,
            reason: output === null ? 'non_text_output' : 'missing_session_task',
          });
          return;
        }
        const local = await router.preflight(routedTool, args, call, original, prepared, task);
        if (!current() || call.signal.aborted) return;
        if (!local.eligible) {
          await log({
            event: 'gate_decision',
            ...base,
            ...unchanged,
            prune: false,
            reason: 'preselection_skip',
            preselectionReasons: local.reasons,
            gateRequests: 0,
          });
          return;
        }
        stage = 'gate';
        const metadata = gateReadMetadata(local);
        const payload = makePurposeGatePayload({
          task,
          tool,
          args,
          purpose,
          callID,
          readMetadata: metadata,
          modelId: config.gate.modelId,
          maxTokens: config.gate.maxTokens,
        });
        const payloadText = JSON.stringify(payload),
          started = Date.now();
        await log({
          event: 'gate_request',
          ...base,
          inputProtocol: PURPOSE_GATE_INPUT,
          historyIncluded: false,
          currentToolOutputIncluded: false,
          taskSha256: sha(task),
          taskChars: task.length,
          requestSha256: sha(payloadText),
          requestBytes: Buffer.byteLength(payloadText),
          messageCount: 2,
          readMetadata: metadata,
        });
        const data = await requestPurposeGate(config.gate, payload, {
          fetchImpl: injected.gateFetch ?? fetch,
          signal: call.signal,
          headers: gateHeaders,
        });
        if (!current() || call.signal.aborted) return;
        const gate = parsePurposeGate(data);
        await log({
          event: 'gate_decision',
          ...base,
          ...unchanged,
          ...gate,
          reason: gate.prune ? 'judge_yes' : 'judge_no',
          gateRequests: 1,
          inputProtocol: PURPOSE_GATE_INPUT,
          historyIncluded: false,
          currentToolOutputIncluded: false,
          seconds: (Date.now() - started) / 1000,
          usage: data.usage ?? null,
          responseModel: data.model ?? null,
          thinking: { type: 'disabled' },
          reasoningObserved: !!data.choices?.[0]?.message?.reasoning_content,
        });
        if (!gate.prune) return;
        stage = 'selection';
        const selected = await router.execute(
          routedTool,
          { ...args, question: purpose },
          call,
          original,
          local.captured,
        );
        if (current() && !call.signal.aborted && selected !== original) return deliver(selected);
      } catch (error) {
        if (!current() || call.signal.aborted) return;
        await log(
          stage === 'selection'
            ? { event: 'pruning_fallback', ...base, errorType: error.name }
            : {
                event: 'gate_decision',
                ...base,
                prune: false,
                gateRequests: stage === 'gate' ? 1 : 0,
                reason: stage === 'gate' ? 'gate_fallback' : 'preselection_error',
                errorType: error.name,
              },
        );
      }
    },

    async close() {
      closed = true;
      await engine?.close();
    },
  };
}
