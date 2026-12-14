import { readFile } from 'node:fs/promises';

const defaults = JSON.parse(
  await readFile(new URL('../config/defaults.json', import.meta.url), 'utf8'),
);
export const defaultPolicy = () => structuredClone(defaults);

export function resourceConfiguration(name, supplied) {
  const value = section(name, supplied);
  if (
    Object.entries(value).some(
      ([key, n]) =>
        !Number.isSafeInteger(n) || n < 1 || n > (key.endsWith('Ms') ? 3600000 : 2147483647),
    )
  )
    throw new Error('Invalid ' + name + ' resource budget');
  return value;
}

// Outer transports allow time to serialize results and terminate a worker.
export const bridgeTimeoutMs = (config) =>
  resourceConfiguration('timeouts', config.timeouts).pruningMs +
  resourceConfiguration('mapping', config.mapping).timeoutMs +
  10000;

function section(name, supplied) {
  if (
    supplied !== undefined &&
    (!supplied || typeof supplied !== 'object' || Array.isArray(supplied))
  )
    throw new Error('Invalid ' + name + ' configuration');
  if (Object.keys(supplied ?? {}).some((key) => !Object.hasOwn(defaults[name], key)))
    throw new Error('Unknown ' + name + ' configuration field');
  return { ...defaults[name], ...supplied };
}

export function preselectionConfiguration(supplied) {
  const value = section('preselection', supplied);
  if (value.enabled !== true) throw new Error('ContextPruner requires local preselection');
  if (
    typeof value.allSeedCoverage !== 'boolean' ||
    !Number.isInteger(value.minRemovableTokens) ||
    value.minRemovableTokens < 0 ||
    !Number.isInteger(value.minRemovableUnits) ||
    value.minRemovableUnits < 1 ||
    !['window', 'entity'].includes(value.parseErrorScope)
  )
    throw new Error('Invalid preselection configuration');
  return value;
}

export function deliveryConfiguration(supplied) {
  const value = section('delivery', supplied);
  if (
    typeof value.namedOmissions !== 'boolean' ||
    !Number.isInteger(value.maxNames) ||
    value.maxNames < 1
  )
    throw new Error('Invalid delivery configuration');
  return value;
}

/** Resolve the same policy at every harness entry. */
export function pruningConfiguration(config) {
  const policy = {
    ...defaultPolicy(),
    ...config,
    preselection: preselectionConfiguration(config.preselection),
    delivery: deliveryConfiguration(config.delivery),
    gate: { ...defaults.gate, ...config.gate },
    timeouts: resourceConfiguration('timeouts', config.timeouts),
    mapping: resourceConfiguration('mapping', config.mapping),
  };
  if (!policy.gate.baseUrl || !policy.gate.modelId)
    throw new Error('Missing purpose gate configuration');
  return policy;
}
