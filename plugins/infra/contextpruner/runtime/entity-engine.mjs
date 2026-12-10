import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { PROFILE } from './policy.mjs';
import { audit } from './audit.mjs';

export const entityBackend = join(dirname(fileURLToPath(import.meta.url)), 'entity_worker.py');

function abortable(promise, signal, cancel) {
  if (!signal) return promise;
  return new Promise((resolve, reject) => {
    const abort = () => {
      const error =
        signal.reason instanceof Error ? signal.reason : new Error('Entity read aborted');
      cancel(error);
      reject(error);
    };
    signal.addEventListener('abort', abort, { once: true });
    // Detach before settling the caller's promise: its continuation may abort
    // this completed request while the queue is already advancing to the next.
    promise.then(
      (value) => {
        signal.removeEventListener('abort', abort);
        resolve(value);
      },
      (error) => {
        signal.removeEventListener('abort', abort);
        reject(error);
      },
    );
    if (signal.aborted) abort();
  });
}

/** One serialized worker connection. A failed generation is never reused. */
export class EntityEngine {
  constructor({ python, root, index, tokenizerPath, output, profile = PROFILE, headerLanguage }) {
    if (profile !== PROFILE) throw new Error('Only ContextPruner snapshot graphs are supported');
    Object.assign(this, { python, root, index, tokenizerPath, output, profile, headerLanguage });
    this.queue = Promise.resolve();
    this.sequence = 0;
    this.child = null;
    this.ready = null;
  }

  start() {
    if (this.closed) return Promise.reject(new Error('Entity engine is closed'));
    if (this.worker) return this.worker.ready;
    const worker = {
      failed: false,
      active: null,
      initialized: false,
      controller: new AbortController(),
    };
    worker.ready = new Promise((resolve, reject) => {
      worker.resolve = resolve;
      worker.reject = reject;
    });
    this.worker = worker;
    this.ready = worker.ready;
    // Defer spawning so closing immediately after start cannot create a late child.
    queueMicrotask(() => {
      if (worker.failed || this.closed) return;
      try {
        if (!this.tokenizerPath) throw new Error('Missing tokenizer path; run install.sh');
        const child = spawn(
          this.python,
          [
            entityBackend,
            '--root',
            this.root,
            '--index',
            this.index,
            '--tokenizer',
            this.tokenizerPath,
            '--profile',
            this.profile,
            ...(this.headerLanguage ? ['--header-language', this.headerLanguage] : []),
          ],
          { cwd: this.root, stdio: ['pipe', 'pipe', 'pipe'] },
        );
        worker.child = child;
        this.child = child;
        const fail = (error) => this.fail(worker, error);
        child.once('error', fail);
        child.once('exit', () => fail(new Error('Entity worker exited')));
        child.stdin.on('error', fail);
        child.stdout.on('error', fail);
        child.stderr.on('error', fail);
        child.stderr.on('data', (chunk) => {
          this.stderrWrites = (this.stderrWrites ?? Promise.resolve()).then(() =>
            audit.append(join(this.output, 'entity-worker.stderr.log'), chunk),
          );
        });
        worker.lines = createInterface({ input: child.stdout });
        worker.lines.on('line', (line) => {
          if (worker.failed) return;
          try {
            this.receive(worker, JSON.parse(line));
          } catch (error) {
            fail(error);
          }
        });
      } catch (error) {
        this.fail(worker, error);
      }
    });
    return worker.ready;
  }

  fail(worker, error) {
    if (!worker || worker.failed) return;
    worker.failed = true;
    worker.failure = error;
    worker.controller.abort(error);
    worker.reject(error);
    worker.active?.reject(error);
    worker.active = null;
    worker.lines?.close();
    if (this.worker === worker) {
      this.worker = null;
      this.child = null;
      this.ready = null;
    }
    const child = worker.child;
    if (child && child.exitCode === null && child.signalCode === null) {
      child.kill();
      const timer = setTimeout(() => child.kill('SIGKILL'), 250);
      timer.unref();
      child.once('exit', () => clearTimeout(timer));
    }
  }

  send(worker, value) {
    if (worker.failed || this.worker !== worker) return;
    worker.child.stdin.write(JSON.stringify(value) + '\n', (error) => {
      if (error) this.fail(worker, error);
    });
  }

  receive(worker, message) {
    if (message.type === 'ready') {
      if (worker.initialized) throw new Error('Duplicate entity ready message');
      worker.initialized = true;
      this.metadata = message.metadata;
      this.tokenizer = message.budget_tokenizer;
      worker.resolve(message);
      return;
    }
    const active = worker.active;
    if (!active || message.id !== active.id) throw new Error('Mismatched entity result');
    if (message.type === 'result') {
      worker.active = null;
      active.resolve(message.result);
      return;
    }
    if (message.type !== 'model_request' || !active.callModel || active.modelRequested) {
      throw new Error('Invalid entity model request');
    }
    active.modelRequested = true;
    void (async () => {
      let reply;
      try {
        reply = { decision: await active.callModel(message, worker.controller.signal) };
      } catch (error) {
        reply = {
          error: `${error.name ?? 'SelectorError'}: ${error.message ?? 'Selection failed'}`.slice(
            0,
            500,
          ),
        };
      }
      // A cancelled model response belongs to its old worker, never a restarted one.
      if (worker.active === active) this.send(worker, { id: message.id, ...reply });
    })();
  }

  request(op, fields, callModel, signal) {
    let worker;
    const run = this.queue.then(async () => {
      if (this.closed || signal?.aborted) throw new Error('Entity read aborted');
      const ready = this.start();
      worker = this.worker;
      await ready;
      if (worker.failed) throw worker.failure;
      if (this.closed || signal?.aborted) throw new Error('Entity read aborted');
      return new Promise((resolve, reject) => {
        const id = ++this.sequence;
        worker.active = { id, resolve, reject, callModel };
        this.send(worker, { id, op, ...fields });
      });
    });
    this.queue = run.catch(() => {});
    return abortable(run, signal, (error) => this.fail(worker, error));
  }

  async close() {
    this.closed = true;
    this.fail(this.worker, new Error('Entity engine is closed'));
    await this.stderrWrites;
  }
}
