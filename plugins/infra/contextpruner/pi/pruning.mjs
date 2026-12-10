import { createHostPruner } from '../runtime/host-pruning.mjs';
import { readWindow, sourceResult } from './native-result.mjs';

export const createPiPruner = (config, context, injected = {}) =>
  createHostPruner(config, { ...context, host: 'pi', readWindow, sourceResult }, injected);
