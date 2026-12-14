import { open } from 'node:fs/promises';
import { constants } from 'node:fs';
import { resourceConfiguration } from './defaults.mjs';

export class MappingLimit extends Error {
  constructor(reason) {
    super(reason);
    this.name = 'MappingLimit';
  }
}

/** One source capture's candidate/byte budget, with a fresh deadline per phase. */
export class SnapshotBudget {
  constructor(options) {
    this.limits = resourceConfiguration('mapping', options);
    this.paths = new Set();
    this.sizes = new Map();
    this.bytes = 0;
  }
  phase(signal) {
    this.deadline = performance.now() + this.limits.timeoutMs;
    this.signal = signal;
  }
  check() {
    this.signal?.throwIfAborted();
    if (performance.now() >= this.deadline) throw new MappingLimit('mapping_timeout');
  }
  visit(path) {
    this.check();
    this.paths.add(path);
    if (this.paths.size > this.limits.maxFiles) throw new MappingLimit('mapping_candidate_limit');
  }
  async wait(promise) {
    // The operation may already be running when cancellation is observed.
    // Attach a rejection handler even when we cannot wait for it.
    try {
      this.check();
    } catch (error) {
      Promise.resolve(promise).catch(() => {});
      throw error;
    }
    let timer, abort;
    const stopped = new Promise((_, reject) => {
      timer = setTimeout(
        () => reject(new MappingLimit('mapping_timeout')),
        Math.max(1, this.deadline - performance.now()),
      );
      abort = () => reject(this.signal.reason);
      this.signal?.addEventListener('abort', abort, { once: true });
      if (this.signal?.aborted) abort();
    });
    try {
      return await Promise.race([promise, stopped]);
    } finally {
      clearTimeout(timer);
      this.signal?.removeEventListener('abort', abort);
    }
  }
  async read(path) {
    this.check();
    const file = await open(path, constants.O_RDONLY | constants.O_NONBLOCK);
    try {
      const info = await file.stat();
      if (!info.isFile()) return null;
      const available = Math.min(
        this.limits.maxFileBytes,
        this.limits.maxTotalBytes - this.bytes + (this.sizes.get(path) ?? 0),
      );
      if (info.size > available) throw new MappingLimit('mapping_byte_limit');
      const chunks = [];
      let size = 0;
      // Bounded reads also catch files that grow after stat. Copy only the bytes
      // used, so small snapshots do not retain an oversized backing allocation.
      for (;;) {
        this.check();
        const buffer = Buffer.alloc(Math.min(65536, available - size + 1));
        const { bytesRead } = await file.read(buffer);
        if (!bytesRead) break;
        size += bytesRead;
        if (size > available) throw new MappingLimit('mapping_byte_limit');
        chunks.push(buffer.subarray(0, bytesRead));
      }
      this.check();
      this.bytes += size - (this.sizes.get(path) ?? 0);
      this.sizes.set(path, size);
      return Buffer.concat(chunks, size);
    } finally {
      await file.close();
    }
  }
}

/** Bounded snapshot for direct reads and post-selection consistency checks. */
export async function readSnapshot(path, { limits, signal } = {}) {
  const budget = new SnapshotBudget(limits);
  budget.phase(signal);
  return budget.wait(budget.read(path));
}
