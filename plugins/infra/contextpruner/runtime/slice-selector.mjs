/** One stateless Selector request over the captured source window. */
import { audit } from './audit.mjs';
import { join } from 'node:path';
import { defaultPolicy } from './defaults.mjs';

export const SELECTOR_PROTOCOL_REVISION = 'contextpruner-selector-json-v1';

function selectionObject(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value))
    throw new Error('Expected selection object');
  return value;
}

/** Decode one JSON object; never choose between answers or repair malformed JSON. */
export function parseSelectorResponse(text) {
  const trimmed = text.trim();
  const unfenced = trimmed.replace(/^```(?:json)?\s*/i, '').replace(/\s*```$/, '');
  let direct,
    parsed = false;
  try {
    direct = JSON.parse(unfenced);
    parsed = true;
  } catch {
    /* Inspect a prose-wrapped answer below. */
  }
  if (parsed)
    return {
      decision: selectionObject(direct),
      format: trimmed === unfenced ? 'json' : 'fenced_json',
    };

  // Separate JSON fences from explanatory code examples. Accept one complete
  // selection, rejecting malformed JSON, multiple answers or a competing answer outside.
  const blocks = [...trimmed.matchAll(/```([^\n`]*)\n([\s\S]*?)```/g)];
  const candidates = [];
  for (const block of blocks) {
    const language = block[1].trim().toLowerCase();
    if (language && language !== 'json') continue;
    let value;
    try {
      value = JSON.parse(block[2].trim());
    } catch (error) {
      if (language === 'json') throw error;
      continue;
    }
    candidates.push(selectionObject(value));
  }
  if (candidates.length) {
    const prose = trimmed.replace(/```[^\n`]*\n[\s\S]*?```/g, '');
    if (
      candidates.length !== 1 ||
      /["'](?:query_entity_ids|keep_entity_ids|keep_all)["']\s*:/.test(prose)
    )
      throw new SyntaxError('Expected exactly one JSON selection object');
    return { decision: candidates[0], format: 'fenced_json_with_prose' };
  }

  // Inline code and non-JSON fences are examples, not candidate answers.
  const prose = trimmed.replace(/```[^\n`]*\n[\s\S]*?```/g, ' ').replace(/(`+)[^`\n]*?\1/g, ' ');
  // Scan one prose-wrapped JSON value with balanced brackets and quoted strings.
  // Never recover an answer from inside an array or malformed outer object.
  const values = [];
  const stack = [];
  let start = -1,
    quoted = false,
    escaped = false;
  for (let i = 0; i < prose.length; i++) {
    const char = prose[i];
    if (start < 0) {
      if (char === '{' || char === '[') {
        start = i;
        stack.push(char);
      } else if (char === '}' || char === ']')
        throw new SyntaxError('Unmatched JSON bracket in selector response');
      continue;
    }
    if (quoted) {
      if (escaped) escaped = false;
      else if (char === '\\') escaped = true;
      else if (char === '"') quoted = false;
      continue;
    }
    if (char === '"') quoted = true;
    else if (char === '{' || char === '[') stack.push(char);
    else if (char === '}' || char === ']') {
      if (stack.pop() !== (char === '}' ? '{' : '['))
        throw new SyntaxError('Mismatched JSON brackets in selector response');
      if (!stack.length) {
        values.push(JSON.parse(prose.slice(start, i + 1)));
        start = -1;
      }
    }
  }
  if (start >= 0) throw new SyntaxError('Incomplete JSON in selector response');
  if (values.length !== 1) throw new SyntaxError('Expected exactly one JSON selection object');
  return { decision: selectionObject(values[0]), format: 'embedded_json' };
}

export function zeroUsage() {
  return {
    input: 0,
    output: 0,
    cacheRead: 0,
    cacheWrite: 0,
    totalTokens: 0,
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
  };
}
export function addUsage(total, value) {
  for (const key of ['input', 'output', 'cacheRead', 'cacheWrite', 'totalTokens'])
    total[key] += value?.[key] ?? 0;
  for (const key of Object.keys(total.cost)) total.cost[key] += value?.cost?.[key] ?? 0;
}
export async function selectEntityResponse({
  runtime,
  model,
  system,
  prompt,
  phase,
  output,
  signal,
  timeoutMs = defaultPolicy().timeouts.selectorMs,
}) {
  const started = Date.now(),
    usage = zeroUsage();
  let message,
    decision,
    jsonFormat,
    usageComplete = false;
  try {
    const combined = signal
      ? AbortSignal.any([signal, AbortSignal.timeout(timeoutMs)])
      : AbortSignal.timeout(timeoutMs);
    message = await runtime
      .streamSimple(
        model,
        {
          systemPrompt: system,
          messages: [
            { role: 'user', content: [{ type: 'text', text: prompt }], timestamp: Date.now() },
          ],
          tools: [],
        },
        { maxTokens: 2048, temperature: 0, seed: 0, signal: combined },
      )
      .result();
    addUsage(usage, message.usage);
    usageComplete = message.stopReason !== 'aborted' && usage.totalTokens > 0;
    if (message.stopReason !== 'stop')
      throw new Error(`Selector stop reason: ${message.stopReason}`);
    const text = message.content
      .filter((block) => block.type === 'text')
      .map((block) => block.text)
      .join('\n');
    const decoded = parseSelectorResponse(text);
    decision = decoded.decision;
    jsonFormat = decoded.format;
    return { decision, usage, usageComplete, elapsedSeconds: (Date.now() - started) / 1000 };
  } catch (error) {
    error.selectorUsage = usage;
    error.selectorUsageComplete = usageComplete;
    throw error;
  } finally {
    await audit.write(
      join(output, `${phase}.json`),
      JSON.stringify(
        {
          phase,
          system,
          prompt,
          selectorProtocolRevision: SELECTOR_PROTOCOL_REVISION,
          jsonFormat,
          model: model.id,
          maxTokens: 2048,
          seed: 0,
          temperature: 0,
          response: message ? { content: message.content, stopReason: message.stopReason } : null,
          decision,
          usage,
          usageComplete,
          elapsedSeconds: (Date.now() - started) / 1000,
        },
        null,
        2,
      ),
      { signal },
    );
  }
}
