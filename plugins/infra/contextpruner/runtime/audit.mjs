import { appendFile, chmod, mkdir, writeFile } from 'node:fs/promises';
import { dirname } from 'node:path';

// Diagnostics never replace native results. Cancellation stops new writes;
// an operating-system write already in progress cannot be rolled back.
let warned = false;
async function record(operation, path, content, { signal } = {}) {
  if (signal?.aborted) return false;
  try {
    await mkdir(dirname(path), { recursive: true, mode: 0o700 });
    await chmod(dirname(path), 0o700);
    await chmod(path, 0o600).catch((error) => {
      if (error.code !== 'ENOENT') throw error;
    });
    if (signal?.aborted) return false;
    await operation(path, content, { mode: 0o600, encoding: 'utf8', signal });
    return true;
  } catch (error) {
    if (!signal?.aborted && !warned) {
      warned = true;
      process.emitWarning('ContextPruner audit unavailable: ' + (error.code ?? error.name));
    }
    return false;
  }
}
export const audit = {
  write: (path, content, options) => record(writeFile, path, content, options),
  append: (path, content, options) => record(appendFile, path, content, options),
};
