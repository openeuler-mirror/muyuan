/** Drive real Pi tool calls using a scripted, in-process provider with no network access. */
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai";

const source = fileURLToPath(import.meta.url);
const extension = process.env.BATE_READ_BATCH_PROBE_EXTENSION ??
	resolve(dirname(source), "../../extensions/meta-tool.ts");
const disabled = process.env.BATE_READ_BATCH_PROBE_DISABLED === "1";
const ranges = Array.from({ length: 4 }, (_, i) => ({ path: source, offset: 1 + i * 3, limit: 3 }));
const text = (message: any) => message.content.filter((part: any) => part.type === "text")
	.map((part: any) => part.text).join("\n");

export default function probe(pi: any) {
	const calls: { name: string; args: Record<string, unknown> }[] = [];
	if (disabled) {
		calls.push({ name: "meta_tool_read_batch", args: { ranges: ranges.slice(0, 2) } });
	} else {
		for (const range of ranges) calls.push({ name: "read", args: range });
		for (const size of [2, 3, 4]) {
			calls.push({ name: "meta_tool_read_batch", args: { ranges: ranges.slice(0, size) } });
		}
		calls.push({ name: "meta_tool_read_batch", args: { ranges: [{ ...ranges[0], limit: 301 }, ranges[1]] } });
		calls.push({ name: "meta_tool_run", args: { metaTool: "meta_tool_read_batch_2", catalogScope: "user",
			inputs: { path_1: source, offset_1: 1, limit_1: 9999, path_2: source, offset_2: 1, limit_2: 3 } } });
	}
	let checkNestedHook = false, legacyBlocked = false;
	pi.on("before_agent_start", (_event: any, ctx: any) => {
		checkNestedHook = !disabled && (typeof pi.callTool === "function" ||
			pi.getAllTools().some((tool: any) => "exposure" in tool));
		const path = resolve(ctx.cwd, ".pi/meta-tool/config.json");
		const config = existsSync(path) ? JSON.parse(readFileSync(path, "utf8")) : {};
		legacyBlocked = !disabled && !checkNestedHook && config.admission?.allow_legacy_unhooked_execution !== true;
		if (legacyBlocked) {
			calls.splice(0, calls.length,
				{ name: "meta_tool_read_batch", args: { ranges: ranges.slice(0, 2) } },
				{ name: "meta_tool_run", args: { metaTool: "meta_tool_read_batch_2", catalogScope: "user",
					inputs: { path_1: source, offset_1: 1, limit_1: 1, path_2: source, offset_2: 4, limit_2: 1 } } });
		}
		if (checkNestedHook) calls.push({ name: "meta_tool_read_batch",
			args: { ranges: [{ ...ranges[0], offset: 2, limit: 1 }, ranges[1]] } });
	});
	let index = 0;
	const cost = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 };
	pi.registerProvider("bate-probe", {
		api: "bate-probe", baseUrl: "http://invalid.local", apiKey: "offline-fixture",
		models: [{ id: "probe", name: "probe", reasoning: false, input: ["text"], cost, contextWindow: 65536, maxTokens: 4096 }],
		streamSimple(model: any) {
			const call = calls[index++];
			const message = { role: "assistant" as const, api: model.api, provider: model.provider, model: model.id,
				content: call ? [{ type: "toolCall" as const, id: "call-" + index, name: call.name, arguments: call.args }]
					: [{ type: "text" as const, text: "done" }],
				usage: { ...cost, totalTokens: 0, cost: { ...cost, total: 0 } },
				stopReason: call ? "toolUse" as const : "stop" as const, timestamp: Date.now() };
			const stream = createAssistantMessageEventStream();
			stream.push({ type: "start", partial: message });
			stream.push({ type: "done", reason: message.stopReason, message });
			stream.end();
			return stream;
		},
	});
	let primitiveReads = 0, readsBeforeInvalid: number | undefined;
	pi.on("tool_call", (event: any) => {
		if (event.toolName === "read") {
			if (event.input.offset === 2 && event.input.limit === 1) return { block: true, reason: "offline probe denied read" };
			primitiveReads++;
		}
		if (event.toolName === "meta_tool_run" && event.input.inputs?.limit_1 === 9999) readsBeforeInvalid = primitiveReads;
	});
	pi.on("agent_end", (event: any, ctx: any) => {
		try {
			assert(pi.getCommands().some((command: any) => command.name === "meta-tool"));
			assert.equal(pi.getActiveTools().includes("meta_tool_read_batch"), !disabled && !legacyBlocked);
			assert((process.env.META_TOOL_PI_EXTRA_EXTENSIONS ?? "").split(":").includes(extension),
				"Main extension did not configure worker propagation");
			const results = event.messages.filter((m: any) => m.role === "toolResult");
			assert.deepEqual(results.map((r: any) => r.toolName), calls.map(c => c.name));
			if (disabled || legacyBlocked) {
				assert(results.every((r: any) => r.isError), "Every disabled composition must fail");
				assert.equal(primitiveReads, 0);
			} else {
				for (let i = 0; i < 7; i++) assert.equal(results[i].isError, false, text(results[i]));
				for (const [i, size] of [2, 3, 4].entries()) {
					for (const original of results.slice(0, size)) {
						assert(text(results[4 + i]).includes(text(original)), "Batch lost primitive read output");
					}
				}
				assert.equal(results[7].isError, true);
				assert.equal(results[8].isError, true);
				assert.match(text(results[8]), /maximum/);
				if (checkNestedHook) {
					assert.equal(results[9].isError, true);
					assert.match(text(results[9]), /offline probe denied read/);
				}
				assert(primitiveReads >= ranges.length);
				assert.equal(readsBeforeInvalid, primitiveReads, "Invalid input reached a primitive read");
			}
			console.log(JSON.stringify({ read_batch_probe: true, passed: true, model_calls: 0,
				cwd: ctx.cwd, disabled, batch_sizes_executed: disabled || legacyBlocked ? [] : [2, 3, 4], worker_propagation: true }));
		} catch (error) {
			console.log(JSON.stringify({ read_batch_probe: true, passed: false, model_calls: 0, error: String(error) }));
			process.exitCode = 1;
		}
	});
}
