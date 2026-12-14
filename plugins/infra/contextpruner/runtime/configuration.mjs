/** Shared installed configuration for every harness. */
import { readFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { dirname, resolve, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { defaultPolicy } from './defaults.mjs';
const backendRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..');

export async function loadConfiguration(path, cwd, env = process.env) {
  const settings = JSON.parse(await readFile(path, 'utf8'));
  if (settings.schemaVersion !== 1)
    throw new Error('Unsupported ContextPruner configuration schema; run install.sh to update');
  if (env.CONTEXTPRUNER_ENABLED === '0' || settings.enabled === false) return { enabled: false };
  const configDir = dirname(resolve(path));
  const requiredPath = (name) => {
    if (typeof settings[name] !== 'string' || !settings[name]) throw new Error('Missing ' + name);
    return resolve(configDir, settings[name]);
  };
  const endpoint = (name, fallback) => {
    const own = settings[name] ?? {};
    const value = { ...fallback, ...own };
    if (Object.hasOwn(own, 'apiKeyEnv') && !Object.hasOwn(own, 'apiKey')) delete value.apiKey;
    if (Object.hasOwn(own, 'apiKey') && !Object.hasOwn(own, 'apiKeyEnv')) delete value.apiKeyEnv;
    const url = new URL(value.baseUrl);
    if (
      !['https:', 'http:'].includes(url.protocol) ||
      url.username ||
      url.password ||
      url.search ||
      url.hash
    )
      throw new Error(name + ' requires an HTTP(S) URL without credentials, query or fragment');
    if (typeof value.modelId !== 'string' || !value.modelId.trim())
      throw new Error('Missing ' + name + ' modelId');
    const apiKeyEnv = value.apiKeyEnv ?? 'CONTEXTPRUNER_API_KEY';
    const apiKey = env[apiKeyEnv] ?? value.apiKey;
    if (!apiKey)
      throw new Error(
        'Set ' +
          apiKeyEnv +
          ' or configure apiKey in the installation file (use a placeholder for a local service)',
      );
    return { ...value, apiKey };
  };
  const selector = endpoint('selector');
  const gate = endpoint('gate', settings.selector);
  const project = createHash('sha256').update(resolve(cwd)).digest('hex').slice(0, 20);
  const preset = defaultPolicy();
  return {
    ...preset,
    backendRoot,
    python: requiredPath('python'),
    tokenizer: requiredPath('tokenizer'),
    auditRoot: join(requiredPath('auditRoot'), project),
    selector,
    timeouts: settings.timeouts ?? preset.timeouts,
    mapping: settings.mapping ?? preset.mapping,
    gate: { ...preset.gate, ...gate },
  };
}
