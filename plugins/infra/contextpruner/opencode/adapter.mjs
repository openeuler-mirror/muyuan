/** OpenCode native schemas, execution hooks and per-session context integration. */
import { join } from 'node:path';
import { audit } from '../runtime/audit.mjs';
import { pruningConfiguration } from '../runtime/defaults.mjs';
import { createHostPruner } from '../runtime/host-pruning.mjs';
import {
  PURPOSE_SCHEMA,
  PURPOSE_REVISION,
  splitPurpose,
  purposePrompts,
} from '../runtime/purpose.mjs';
import { PURPOSE_GATE_PROTOCOL, PURPOSE_GATE_INPUT } from '../runtime/gate.mjs';
import { ensurePurposeToolDescriptions } from './purpose-wire.mjs';
import { SessionTasks } from './session-task.mjs';
import * as Schema from 'effect/Schema';

const supported = new Set(['read', 'shell', 'bash']);

export function extendPurposeInput(input, { optional = false } = {}) {
  const extend = (value) => {
    // Editor drafts may be proxies; the resolved value is JSON Schema.
    if (
      !value ||
      value.type !== 'object' ||
      !value.properties ||
      ['purpose', 'view', 'question', 'guidance'].some((k) => Object.hasOwn(value.properties, k))
    )
      throw new Error('Expected unmodified native tool schema');
    const schema = JSON.parse(JSON.stringify(value));
    schema.properties.purpose = structuredClone(PURPOSE_SCHEMA);
    schema.required = [...new Set([...(schema.required ?? []), 'purpose'])];
    return schema;
  };
  // Extend the host's own live Struct. Its converter retains the exact native
  // wire schema, including fields introduced by a newer host. No AST snapshot.
  if (Schema.isSchema(input)) {
    if (
      typeof input.mapFields !== 'function' ||
      !input.fields ||
      ['purpose', 'view', 'question', 'guidance'].some((k) => Object.hasOwn(input.fields, k))
    )
      throw new Error('Expected an unmodified native Effect Struct');
    const purpose = optional
      ? Schema.optionalKey(Schema.Unknown)
      : Schema.String.check(Schema.isMinLength(1))
          .check(Schema.isPattern(/\S/u))
          .annotate({ description: PURPOSE_SCHEMA.description });
    const extended = input.mapFields((fields) => ({ ...fields, purpose }), {
      unsafePreserveChecks: true,
    });
    return extended.annotate(Schema.resolveAnnotations(input) ?? {});
  }
  const schema = extend(input);
  if (optional) {
    schema.required = schema.required.filter((name) => name !== 'purpose');
    schema.properties.purpose = {};
  }
  return schema;
}

export async function setupOpenCode(ctx, settings, injected, { readWindow, withOutputContent }) {
  const config = pruningConfiguration(settings);
  if (
    typeof ctx.tool?.transform !== 'function' ||
    typeof ctx.session?.hook !== 'function' ||
    typeof ctx.tool?.hook !== 'function'
  )
    throw new Error(
      'ContextPruner requires OpenCode tool.transform, tool.hook and session.hook APIs',
    );
  const tasks = new SessionTasks();
  const activation = injected.activation;
  if (typeof activation?.capture !== 'function')
    throw new Error('OpenCode session activation is required');
  const registrations = [],
    pending = new Map(),
    armed = new Map();
  const callKey = (call) => JSON.stringify([call.sessionID, call.id]);
  const enabled = (id) => !!activation.capture(id);
  const register = async (resource) => {
    registrations.push(await resource);
  };

  const prompts = purposePrompts(config.purposeRevision ?? PURPOSE_REVISION);
  const log = (record) =>
    audit.append(
      join(config.auditRoot, 'opencode-integration.jsonl'),
      JSON.stringify({
        at: new Date().toISOString(),
        component: 'contextpruner',
        activationProtocol: PURPOSE_GATE_PROTOCOL,
        ...record,
      }) + '\n',
    );
  const sessions = new Map();
  const session = (id, lease) => {
    if (!sessions.has(id)) {
      const pending = createHostPruner(
        config,
        {
          cwd: ctx.location.directory,
          sessionID: id,
          lease,
          host: 'opencode',
          readWindow,
          withOutputContent,
          sourceResult: (_tool, _args, result) => result,
          gateHeaders: { 'x-opencode-session-id': id },
          deliver: (result) => ({
            ...result,
            metadata: {
              ...result.metadata,
              contextPruner: { ...result.metadata?.contextPruner, questionSource: 'tool_purpose' },
            },
          }),
        },
        injected,
      );
      sessions.set(id, pending);
      pending.catch(() => {
        if (sessions.get(id) === pending) sessions.delete(id);
      });
    }
    return sessions.get(id);
  };
  const wrap = (tool, native) => async (nativeArgs, call, lease, purpose) => {
    const current = () => activation.capture(call.sessionID) === lease;
    const task = tasks.get(call.sessionID);
    let pruner, captured;
    if (current()) {
      try {
        pruner = await session(call.sessionID, lease);
        if (current())
          captured = {
            ...(await pruner.prepare(tool, nativeArgs, call.id, task, call.signal)),
            purpose,
          };
      } catch (error) {
        await log({
          event: 'pruning_fallback',
          sessionID: call.sessionID,
          callID: call.id,
          errorType: error.name,
        });
      }
    }
    let original;
    try {
      original = await native(nativeArgs, call);
    } catch (error) {
      await log({
        event: 'gate_decision',
        sessionID: call.sessionID,
        callID: call.id,
        tool,
        prune: false,
        reason: 'native_error',
        gateRequests: 0,
      });
      throw error;
    }
    if (!current() || !captured) return original;
    const selected = await pruner.finish(captured, original);
    return current() ? (selected ?? original) : original;
  };
  try {
    // OpenCode decodes tool arguments before execute.before using the registered
    // schema. Keep purpose optional there, then expose/require it only in enabled
    // sessions and remove it before calling the original implementation.
    await register(
      ctx.tool.hook('execute.before', (event) => {
        const lease = activation.capture(event.sessionID);
        if (!lease || armed.get(event.sessionID)?.lease !== lease || !supported.has(event.tool))
          return;
        const { purpose, nativeArgs } = splitPurpose(event.input);
        pending.set(callKey(event), { purpose, lease });
        event.input = nativeArgs;
      }),
    );
    await register(
      ctx.tool.hook('execute.after', (event) => {
        pending.delete(callKey(event));
      }),
    );
    await register(
      ctx.tool.transform((editor) => {
        const tools = editor.list();
        if (!['read', 'shell'].every((name) => tools.some((t) => t.name === name)))
          throw new Error('Missing native read/shell tools');
        for (const tool of tools)
          if (supported.has(tool.name))
            editor.update(tool.id, (item) => {
              const execute = item.execute;
              if (typeof execute !== 'function') throw new Error('Missing native tool execute API');
              // The host has already decoded the extended input. Validate its Type
              // without applying native transformations/defaults for a second time.
              const decode = Schema.isSchema(item.input)
                ? Schema.decodeUnknownSync(Schema.toType(item.input))
                : (value) => value;
              const native = (input, call) => execute(decode(input), call),
                prune = wrap(item.name, native);
              item.input = extendPurposeInput(item.input, { optional: true });
              // Validation belongs to the enabled session hook. Disabled sessions must
              // ignore even malformed stale purpose values exactly as native tools do.
              item.execute = async (input, call) => {
                const captured = pending.get(callKey(call));
                pending.delete(callKey(call));
                if (!captured || activation.capture(call.sessionID) !== captured.lease) {
                  if (!Object.hasOwn(input, 'purpose')) return native(input, call);
                  const { purpose, ...nativeInput } = input;
                  return native(nativeInput, call);
                }
                return prune(input, call, captured.lease, captured.purpose);
              };
            });
      }),
    );
    await register(
      ctx.session.hook('http.request', async (event) => {
        const round = armed.get(event.sessionID);
        if (!round || round.lease !== activation.capture(event.sessionID)) return;
        const usable = await ensurePurposeToolDescriptions(event, log);
        // A late result from an older request must not disarm a newer context.
        if (!usable && armed.get(event.sessionID) === round) armed.delete(event.sessionID);
      }),
    );
    await register(
      ctx.session.hook('context', (event) => {
        const active = enabled(event.sessionID);
        for (const [name, tool] of Object.entries(event.tools ?? {}))
          if (supported.has(name)) {
            const schema = { ...tool.input, properties: { ...tool.input.properties } };
            if (active) {
              schema.properties.purpose = structuredClone(PURPOSE_SCHEMA);
              schema.required = [...new Set([...(schema.required ?? []), 'purpose'])];
            } else {
              delete schema.properties.purpose;
              if (schema.required?.includes('purpose'))
                schema.required = schema.required.filter((key) => key !== 'purpose');
            }
            event.tools[name] = { ...tool, input: schema };
          }
        if (!active) return;
        armed.set(event.sessionID, { lease: activation.capture(event.sessionID) });
        tasks.observe(event);
        event.system.push({ text: prompts.instructions });
      }),
    );
    await log({
      event: 'loaded',
      host: 'opencode',
      version: ctx.app?.version ?? null,
      inputProtocol: PURPOSE_GATE_INPUT,
      nativeInterface: false,
      purposeRequired: true,
      purposeRevision: prompts.revision,
      historyIncluded: false,
      currentToolOutputIncluded: false,
      gateThinking: 'disabled',
      taskSource: 'native-user-message',
      ...(config.delivery ? { delivery: config.delivery } : {}),
    });
  } catch (error) {
    await Promise.all(registrations.map((resource) => resource?.dispose()));
    throw error;
  }
  const closeSession = async (id) => {
    const engine = sessions.get(id);
    sessions.delete(id);
    tasks.delete(id);
    armed.delete(id);
    for (const key of pending.keys()) if (JSON.parse(key)[0] === id) pending.delete(key);
    if (engine) await engine.then((pruner) => pruner.close()).catch(() => {});
  };
  const dispose = async () => {
    await Promise.all(registrations.map((resource) => resource?.dispose()));
    await Promise.allSettled([...sessions.values()].map((s) => s.then((pruner) => pruner.close())));
    sessions.clear();
    tasks.clear();
    pending.clear();
    armed.clear();
  };
  dispose.closeSession = closeSession;
  return dispose;
}
