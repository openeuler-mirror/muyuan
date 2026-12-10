// Verify the usable contract, allowing providers to normalize descriptive
// constraints. Failure disables this request's pruning, never its model request.
export async function ensurePurposeToolDescriptions(event, log = async () => {}) {
  const request = event.request;
  if (
    request.method !== 'POST' ||
    !request.headers.get('content-type')?.includes('application/json')
  )
    return true;
  let payload;
  try {
    payload = await request.clone().json();
  } catch {
    await log({
      event: 'purpose_wire_unavailable',
      sessionID: event.sessionID,
      reason: 'invalid_json_request',
    });
    return false;
  }
  const unavailable = async (reason) => {
    await log({ event: 'purpose_wire_unavailable', sessionID: event.sessionID, reason });
    return false;
  };
  if (!Array.isArray(payload?.tools)) return unavailable('missing_tool_declarations');
  const tools = [];
  for (const entry of payload.tools) {
    if (entry?.function) tools.push(entry.function); // Chat Completions
    else if (typeof entry?.name === 'string')
      tools.push({ name: entry.name, parameters: entry.parameters ?? entry.input_schema });
    else if (Array.isArray(entry?.functionDeclarations))
      for (const declaration of entry.functionDeclarations)
        tools.push({
          name: declaration?.name,
          parameters: declaration?.parametersJsonSchema ?? declaration?.parameters,
        });
    else return unavailable('unrecognized_tool_declaration');
  }
  const declared = [];
  for (const tool of tools) {
    if (!tool || typeof tool.name !== 'string')
      return unavailable('unrecognized_tool_declaration');
    if (!['read', 'shell', 'bash'].includes(tool.name)) continue;
    const schema = tool.parameters,
      properties = schema?.properties;
    if (
      properties?.purpose?.type !== 'string' ||
      !Array.isArray(schema.required) ||
      !schema.required.includes('purpose') ||
      ['view', 'question', 'guidance'].some((k) => Object.hasOwn(properties, k))
    ) {
      await log({
        event: 'purpose_wire_unavailable',
        sessionID: event.sessionID,
        tool: tool.name,
        reason: 'missing_purpose_contract',
      });
      return false;
    }
    declared.push(tool.name);
  }
  if (!declared.length) return unavailable('no_verified_source_tools');
  await log({
    event: 'purpose_wire_tools',
    sessionID: event.sessionID,
    declared,
    verified: true,
  });
  return true;
}
