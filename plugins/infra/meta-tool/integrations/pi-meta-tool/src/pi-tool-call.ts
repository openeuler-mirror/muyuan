import type { AgentToolResult } from "@earendil-works/pi-coding-agent";

type CallTool = (
	name: string,
	args: Record<string, unknown>,
	signal?: AbortSignal,
) => Promise<AgentToolResult<unknown> & { isError: boolean }>;

export interface ToolCallContext {
	executeTool?: (
		name: string, args: Record<string, unknown>, options: { signal?: AbortSignal },
	) => Promise<{ result: AgentToolResult<unknown>; isError: boolean }>;
	readonly tools?: readonly { name: string }[];
}

/** Resolve the dispatcher for this invocation; Pi binds cancellation and hooks to its context. */
export function programmaticCallTool(pi: unknown, context?: unknown): CallTool | undefined {
	const host = pi as { callTool?: CallTool };
	if (typeof host.callTool === "function") return host.callTool.bind(host);
	const ctx = context as ToolCallContext | undefined;
	if (typeof ctx?.executeTool !== "function") return undefined;
	const execute = ctx.executeTool.bind(ctx);
	return async (name, args, signal) => {
		const { result, isError } = await execute(name, args, { signal });
		return { ...result, isError };
	};
}

/** Lifecycle contexts lack executeTool on some Pi versions. Exposure is a hint only. */
export function canOfferCompositions(
	pi: { getAllTools(): readonly { name: string }[] }, ctx: unknown, admission: Record<string, unknown>,
): boolean {
	return admission.allow_legacy_unhooked_execution === true || !!programmaticCallTool(pi, ctx) ||
		pi.getAllTools().some(tool => "exposure" in tool);
}

/** At execution time require the actual dispatcher or explicit permission for local calls. */
export function executionDispatcher(pi: unknown, ctx: unknown, admission: Record<string, unknown>): CallTool | undefined {
	const call = programmaticCallTool(pi, ctx);
	if (!call && admission.allow_legacy_unhooked_execution !== true)
		throw new Error("Pi cannot dispatch nested tools through tool_call hooks. Use ordinary tools, or explicitly set admission.allow_legacy_unhooked_execution to true in this trusted project's .pi/meta-tool/config.json.");
	return call;
}
