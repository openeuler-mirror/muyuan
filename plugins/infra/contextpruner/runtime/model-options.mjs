/** Shared inference options for the configured non-thinking auxiliary service. */
export function auxiliaryModelOptions() {
  return {
    temperature: 0,
    seed: 0,
    thinking: { type: 'disabled' },
    chat_template_kwargs: { enable_thinking: false },
  };
}
