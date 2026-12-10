/** Chat Completions transport for the configured auxiliary service. */
import { auxiliaryModelOptions } from './model-options.mjs';
export function selectorRuntime({
  baseUrl,
  modelId,
  apiKey = 'local-forwarded',
  fetchImpl = fetch,
  observe,
}) {
  return {
    streamSimple(_model, context, options = {}) {
      return {
        result: async () => {
          const payload = {
            model: modelId,
            messages: [
              { role: 'system', content: context.systemPrompt },
              ...context.messages.map((m) => ({
                role: m.role,
                content: m.content
                  .filter((p) => p.type === 'text')
                  .map((p) => p.text)
                  .join('\n'),
              })),
            ],
            stream: true,
            stream_options: { include_usage: true },
            max_tokens: options.maxTokens ?? 2048,
            ...auxiliaryModelOptions(),
          };
          const response = await fetchImpl(baseUrl.replace(/\/$/, '') + '/chat/completions', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${apiKey}` },
            body: JSON.stringify(payload),
            signal: options.signal,
          });
          await observe?.({ status: response.status, model: modelId });
          if (!response.ok) {
            await response.body?.cancel();
            throw new Error(`Selector HTTP ${response.status}`);
          }
          let text = '',
            finish,
            usage,
            pending = '';
          const decoder = new TextDecoder();
          const consume = (line) => {
            if (!line.startsWith('data:')) return;
            const data = line.slice(5).trim();
            if (!data || data === '[DONE]') return;
            const record = JSON.parse(data);
            if (record.error) throw new Error('Selector returned a streaming error');
            if (record.usage) usage = record.usage;
            for (const choice of record.choices ?? []) {
              if (choice.index !== 0) continue;
              text += choice.delta?.content ?? '';
              if (choice.finish_reason) finish = choice.finish_reason;
            }
          };
          try {
            for await (const bytes of response.body) {
              pending += decoder.decode(bytes, { stream: true });
              let end;
              while ((end = pending.indexOf('\n')) >= 0) {
                consume(pending.slice(0, end));
                pending = pending.slice(end + 1);
              }
            }
            pending += decoder.decode();
            if (pending.trim()) consume(pending);
          } catch (error) {
            throw new Error(
              options.signal?.aborted ? 'Selector request aborted' : 'Selector stream incomplete',
              { cause: error },
            );
          }
          if (!finish) throw new Error('Selector stream ended without finish_reason');
          const cached = usage?.prompt_tokens_details?.cached_tokens ?? 0;
          return {
            content: [{ type: 'text', text }],
            stopReason: finish,
            usage: {
              input: Math.max(0, (usage?.prompt_tokens ?? 0) - cached),
              output: usage?.completion_tokens ?? 0,
              cacheRead: cached,
              cacheWrite: 0,
              totalTokens: usage?.total_tokens ?? 0,
              cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: usage?.cost ?? 0 },
            },
          };
        },
      };
    },
  };
}
