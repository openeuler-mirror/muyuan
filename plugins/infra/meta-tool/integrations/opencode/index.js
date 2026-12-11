import { spawn } from "node:child_process";
import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile, rename, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, parse, relative, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";
import { createInterface } from "node:readline";

const primitives = new Set(["glob", "grep", "read"]);
const object = (properties, required = Object.keys(properties)) => ({ type: "object", properties, required, additionalProperties: false });
const string = { type: "string", minLength: 1 };
const range = object({ path: string, offset: { type: "integer", minimum: 1 }, limit: { type: "integer", minimum: 1, maximum: 300 } });

// OpenCode FileAccess uses location-relative resources inside the project and absolute ones outside.
function readResource(location, path) {
  if (path.startsWith("skill://")) return path.replace(/\/+$/, "");
  if (sep === "\\") {
    const driveRoot = (_, drive) => drive.toUpperCase() + ":/";
    path = path.replace(/^\/([a-zA-Z]):(?:[\\/]|$)/, driveRoot)
      .replace(/^\/(?:(?:cygdrive|mnt)\/)?([a-zA-Z])(?:\/|$)/, driveRoot);
  }
  if (path === "~" || path.startsWith("~/") || (sep === "\\" && path.startsWith("~\\"))) {
    path = join(process.env.OPENCODE_TEST_HOME ?? homedir(), path.slice(2));
  }
  const absolute = resolve(location.directory, path);
  const worktree = location.project.directory;
  const contains = base => {
    const subpath = relative(base, absolute);
    return !isAbsolute(subpath) && subpath !== ".." && !subpath.startsWith(".." + sep);
  };
  const internal = contains(location.directory) || (worktree !== parse(worktree).root && contains(worktree));
  return (internal ? relative(location.directory, absolute) || "." : absolute).replaceAll("\\", "/");
}

function asText(content) {
  return Array.isArray(content) && content.every(p => p.type === "text") ? content.map(p => p.text).join("\n") : content;
}

// One subprocess owns one workflow. Stop its pending primitive request on failure or cancellation.
async function host(state, request, invoke, signal) {
  signal?.throwIfAborted();
  const child = spawn(join(dirname(state), ".venv/bin/python"), ["-m", "bate.opencode", "host", "--state", state],
    { stdio: ["pipe", "pipe", "inherit"], signal });
  const completion = new Promise((ok, fail) => {
    child.once("error", fail);
    child.once("close", code => ok(code));
  });
  completion.catch(() => {});
  child.stdin.on("error", () => {}); // exit/error on the child reports a closed pipe
  const lines = createInterface({ input: child.stdout, crlfDelay: Infinity });
  try {
    child.stdin.write(JSON.stringify(request) + "\n");
    for await (const line of lines) {
      const message = JSON.parse(line);
      if (message.type === "error") throw new Error(message.message);
      if (message.type === "result") return message.value;
      if (message.type !== "call" || !invoke) throw new Error("Unexpected BATE primitive request");
      const result = await invoke(message.name, message.input);
      child.stdin.write(JSON.stringify({ result }) + "\n");
    }
    throw new Error("BATE exited without a result (exit " + await completion + ")");
  } finally {
    lines.close();
    child.stdin.end();
    child.kill();
    await completion.catch(() => {});
  }
}

export default {
  id: "bate.meta-tool",
  async setup(ctx) {
    const project = resolve(dirname(fileURLToPath(import.meta.url)), "../../..");
    const state = join(project, ".meta-tool/opencode");
    const { mode, codemode = false } = JSON.parse(await readFile(join(state, "config.json"), "utf8"));
    if (typeof codemode !== "boolean" || !["online", "static"].includes(mode)) throw new Error("Invalid BATE mode");

    let publishBatch = true;
    let batchReload;
    const batchInput = object({ ranges: { type: "array", minItems: 2, maxItems: 4, items: range } });
    await ctx.tool.transform(editor => {
      const add = (name, description, input, execute) => editor.add({
        name, description, input, options: { codemode }, execute,
      });
      const available = async () => (await ctx.tool.list()).map(tool => tool.id).filter(name => primitives.has(name));
      // Only approved read-only host primitives may be invoked by the BATE interpreter.
      const invoke = async (name, args, context) => {
        const tool = primitives.has(name) && (await ctx.tool.list()).find(tool => tool.id === name);
        if (!tool) throw new Error("Unavailable OpenCode read-only primitive: " + name);
        const resource = name === "read" ? readResource(ctx.location, args.path) : args.pattern;
        const permission = { resources: [resource], sessionID: context.sessionID, agent: context.agent,
          source: { type: "tool", messageID: context.messageID, id: context.id } };
        // OpenCode may assign the registered tool to a different permission group.
        const group = tool.options?.permission;
        if (group && group !== name) await ctx.permission.assert({ ...permission, action: group });
        await ctx.permission.assert({ ...permission, action: name });
        context.signal.throwIfAborted();
        const result = await tool.execute(args, context);
        return { content: asText(result.content), ...(result.output !== undefined ? { output: result.output } : {}) };
      };
      add("meta_tool_search", "Find approved BATE workflows and their input schemas and fingerprints.",
        object({ query: { type: "string" } }, []), async (args, context) => {
          const value = await host(state, { op: "search", available: await available(), query: args.query }, null, context.signal);
          return { content: JSON.stringify(value) };
        });
      add("meta_tool_run", "Run the fixed read-only workflow identified by search.",
        object({ name: string, fingerprint: string, inputs: { type: "object", additionalProperties: true } }),
        async (args, context) => {
          const value = await host(state, { ...args, op: "run", available: await available() },
            (name, input) => invoke(name, input, context), context.signal);
          return { content: JSON.stringify(value) };
        });
      if (publishBatch) add("meta_tool_read_batch", "Read 2–4 already planned ranges with OpenCode read.",
        batchInput, async ({ ranges }, context) => {
          const results = [];
          for (const r of ranges) results.push({ ...r, result: (await invoke("read", r, context)).content });
          return { content: JSON.stringify(results) };
        });
    });

    // OpenCode builds the direct tools and Code Mode inventory before the context hook.
    // At prompt admission all project transforms have run. Replay our existing registration
    // only when a change in read availability requires a different tool snapshot.
    await ctx.session.hook("prompt", async () => {
      if (batchReload) await batchReload;
      const hasRead = (await ctx.tool.list()).some(tool => tool.id === "read");
      if (publishBatch !== hasRead) {
        publishBatch = hasRead;
        batchReload = ctx.tool.reload().catch(error => {
          publishBatch = !hasRead;
          throw error;
        }).finally(() => { batchReload = undefined; });
      }
      await batchReload;
    });

    await ctx.session.hook("context", async event => {
      const guidance = [];
      if (event.tools.meta_tool_read_batch) {
        const tools = await ctx.tool.list();
        const read = tools.find(tool => tool.id === "read");
        const batch = tools.find(tool => tool.id === "meta_tool_read_batch");
        if (batch?.input === batchInput) {
          if (read && (event.tools.read || (read.options?.codemode !== false && event.tools.execute))) {
            guidance.push("When you already know 2–4 independent file ranges you need to inspect, use meta_tool_read_batch to read them together. Do not guess ranges or batch a later read whose path or offset depends on an earlier result; use ordinary read for dependent or exploratory reads.");
          } else {
            delete event.tools.meta_tool_read_batch;
          }
        }
      }
      if (event.tools.meta_tool_search && event.tools.meta_tool_run) {
        guidance.push("When an admitted reusable workflow may fit the task, use meta_tool_search to discover it. Run a result with meta_tool_run only when its complete steps, order, and required inputs exactly match the intended work; pass the returned fingerprint. Otherwise use ordinary OpenCode tools.");
      }
      if (guidance.length) event.system.push({
        type: "text",
        text: `<bate-meta-tool-guidance>\n${guidance.map(line => `- ${line}`).join("\n")}\n</bate-meta-tool-guidance>`,
      });
    });

    if (mode !== "online") return;
    const sessions = new Map();
    // Record start order. Concurrent calls have no proven serial data flow.
    await ctx.tool.hook("execute.before", e => {
      const current = sessions.get(e.sessionID) ?? { rows: [], pending: new Map(), invalid: false, bytes: 0 };
      sessions.set(e.sessionID, current);
      if (current.rows.length >= 2048 || current.pending.size) current.invalid = true;
      if (current.invalid) return;
      if (e.tool === "execute") {
        current.rows.push({ name: "execute" });
        current.inExecute = true;
        return;
      }
      const row = { name: e.tool, messageID: e.messageID, id: e.id };
      if (current.inExecute) row.childIndex = current.rows.length;
      current.rows.push(row);
      current.pending.set(JSON.stringify([e.messageID, e.id]), row);
    });
    await ctx.tool.hook("execute.after", e => {
      const s = sessions.get(e.sessionID);
      if (!s || s.invalid) return;
      if (e.status !== "completed") { s.invalid = true; return; }
      if (e.tool === "execute") {
        s.rows.push({ name: "execute" });
        s.inExecute = false;
        return;
      }
      const key = JSON.stringify([e.messageID, e.id]), row = s.pending.get(key);
      if (!row) { s.invalid = true; return; }
      s.pending.delete(key);
      if (!primitives.has(e.tool)) return; // boundary, never store unrelated inputs or output
      Object.assign(row, { status: e.status, input: e.input, content: asText(e.result.content),
        ...(e.result.output !== undefined ? { output: e.result.output } : {}) });
      s.bytes += Buffer.byteLength(JSON.stringify(row));
      if (row.content == null || s.bytes > 4 * 1024 * 1024) { s.invalid = true; s.rows.length = 0; }
    });
    const stop = new AbortController();
    const terminalEvents = ["session.execution.succeeded", "session.execution.failed", "session.execution.interrupted"];
    const events = ctx.event.subscribe({ types: terminalEvents, signal: stop.signal });
    // The event reader must keep consuming terminal events while another session extracts.
    // Search also refreshes on demand, including after a standalone process exits.
    let refresh, dirty = false;
    function requestRefresh() {
      dirty = true;
      if (refresh) return;
      refresh = (async () => {
        while (dirty && !stop.signal.aborted) {
          dirty = false;
          await host(state, { op: "refresh" }, null, stop.signal);
        }
      })().catch(error => {
        if (!stop.signal.aborted) console.error("BATE refresh failed:", error.message);
      }).finally(() => { refresh = undefined; });
    }
    const pending = (async () => {
      for await (const event of events) {
        // Older 2.x hosts also deliver intermediate events despite the requested filter.
        if (!terminalEvents.includes(event.type)) continue;
        const sid = event.data.sessionID, s = sessions.get(sid);
        sessions.delete(sid);
        if (event.type !== "session.execution.succeeded" || !s || s.invalid || s.pending.size ||
            s.rows.filter(r => primitives.has(r.name)).length < 2) continue;
        const directory = join(state, "evidence");
        const id = createHash("sha256").update(event.id).digest("hex");
        const temp = join(directory, "." + id + "." + randomUUID());
        await mkdir(directory, { recursive: true, mode: 0o700 });
        await writeFile(temp, JSON.stringify({ session: sid, execution: event.id, calls: s.rows }), { mode: 0o600 });
        await rename(temp, join(directory, id + ".json"));
        requestRefresh();
      }
    })();
    pending.catch(error => { if (!stop.signal.aborted) console.error("BATE collection failed:", error.message); });
    return async () => { stop.abort(); await pending.catch(() => {}); await refresh; };
  },
};
