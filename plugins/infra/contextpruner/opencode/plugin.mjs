/** OpenCode server entry; pruning starts only on explicit session activation. */
import { loadConfiguration } from '../runtime/configuration.mjs';
import { setupPruning } from './server.mjs';
import { registerPruneCommand } from './session-control.mjs';

export function createPlugin(configurationPath, injected = {}) {
  return {
    id: 'contextpruner',
    async setup(ctx) {
      const path = process.env.CONTEXTPRUNER_CONFIG ?? configurationPath;
      if (!path) throw new Error('Missing ContextPruner configuration path');
      if (process.env.CONTEXTPRUNER_ENABLED === '0') return;
      return registerPruneCommand(ctx, async (activation) => {
        const config = await loadConfiguration(path, ctx.location.directory);
        if (!config.enabled)
          throw new Error('ContextPruner is disabled in its configuration or environment');
        return setupPruning(ctx, config, { ...injected, activation });
      });
    },
  };
}

export default createPlugin();
