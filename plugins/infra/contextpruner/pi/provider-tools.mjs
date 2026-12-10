import { PURPOSE_SCHEMA, PURPOSE_INSTRUCTIONS } from '../runtime/purpose.mjs';

export const supportedTools = new Set(['read', 'bash']);

/** Change the existing provider-facing declaration only, never the tool registry. */
export function withPurpose(payload) {
  const names = new Set();
  let next;
  try {
    next = structuredClone(payload);
  } catch {
    return { payload, names };
  }
  const extend = (tool, key) => {
    if (!supportedTools.has(tool?.name)) return;
    const schema = tool[key];
    if (
      !schema ||
      schema.type !== 'object' ||
      !schema.properties ||
      typeof schema.properties !== 'object' ||
      Array.isArray(schema.properties) ||
      (schema.required !== undefined && !Array.isArray(schema.required))
    )
      return;
    if (Object.hasOwn(schema.properties, 'purpose')) return;
    schema.properties.purpose = {
      ...PURPOSE_SCHEMA,
      description:
        PURPOSE_SCHEMA.description +
        ' ' +
        PURPOSE_INSTRUCTIONS.replace('read and shell', 'read and bash'),
    };
    schema.required = [...new Set([...(schema.required ?? []), 'purpose'])];
    names.add(tool.name);
  };
  const visit = (tools) => {
    for (const tool of Array.isArray(tools) ? tools : []) {
      if (!tool || typeof tool !== 'object') continue;
      if (tool.function)
        extend(tool.function, 'parameters'); // Chat Completions
      else if (tool.type === 'function')
        extend(tool, 'parameters'); // Responses
      else if (tool.input_schema) extend(tool, 'input_schema'); // Anthropic
      for (const declaration of Array.isArray(tool.functionDeclarations)
        ? tool.functionDeclarations
        : [])
        extend(
          declaration,
          declaration?.parametersJsonSchema ? 'parametersJsonSchema' : 'parameters',
        );
    }
  };
  visit(next?.tools);
  visit(next?.config?.tools);
  return { payload: names.size ? next : payload, names };
}
