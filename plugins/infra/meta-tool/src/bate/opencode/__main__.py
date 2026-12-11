"""OpenCode catalogue and request-scoped BATE execution over JSON lines."""
import argparse
import asyncio
from contextlib import closing
import json
import sys
from pathlib import Path

from ..codex.online import OnlineLearner, _atomic_json, online_policy_id, read_checkpoint
from ..io import load_specs
from ..naming import template_fingerprint
from ..runtime import MetaToolExecutor
from ..spec import MetaToolSpec
from .traces import READ_ONLY, import_export, load_evidence


def send(value):
    print(json.dumps(value, ensure_ascii=False, allow_nan=False), flush=True)


def settings(root):
    return {"online": {"trace_files": [str(root / "evidence")], "state_dir": str(root / "online"),
            "min_support": 3, "min_sessions": 2, "max_len": 8, "max_meta_tools": 50,
            "extraction_timeout_seconds": 60}, "bindings": {n: {"host": "opencode-v2", "result": "content+output"} for n in sorted(READ_ONLY)}}


async def handle(root, request):
    config = json.loads((root / "config.json").read_text())
    mode = config["mode"]
    if mode not in {"static", "online"}:
        raise ValueError("Unknown OpenCode mode")
    operation = request["op"]
    refresh_error = None
    specs = {}
    if mode == "online":
        policy = settings(root)
        if operation in {"refresh", "search"}:
            try:
                with closing(OnlineLearner(policy, evidence_reader=load_evidence, origin="opencode_online",
                                           wait_for_writer=True)) as learner:
                    learner.restore()
                    await learner.refresh(READ_ONLY)
                    refresh_error = learner.error
            except Exception as exc:
                # Refresh is optional for search. Even opening its writer lock can fail.
                refresh_error = type(exc).__name__
        if operation != "refresh":
            try:
                # Search and run always use the same atomic publication, without a writer lock.
                record = read_checkpoint(root / "online", online_policy_id(policy))
                if record is not None:
                    learned = (MetaToolSpec.from_dict(value) for value in record["meta_tools"])
                    specs = {spec.name: spec for spec in learned}
            except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                refresh_error = refresh_error or type(exc).__name__
    if operation == "refresh":
        if refresh_error:
            raise ValueError(f"OpenCode evidence refresh failed ({refresh_error})")
        return {"mode": mode}

    for spec in load_specs(root / "catalog.json"):
        specs.pop(spec.name, None)
        if config.get("approved_meta_tools", {}).get(spec.name) == template_fingerprint(spec):
            specs[spec.name] = spec
    available = set(request["available"]) & READ_ONLY
    specs = {name: s for name, s in specs.items() if {step.tool for step in s.steps} <= available}
    if operation == "search":
        words = set(request.get("query", "").lower().split())
        def rank(s):
            text = " ".join([s.name, s.description, *(step.tool for step in s.steps)]).lower()
            return -sum(word in text for word in words), s.name
        tools = [{
            "name": spec.name, "description": spec.description, "fingerprint": template_fingerprint(spec),
            "input_schema": spec.input_schema, "steps": [step.tool for step in spec.steps],
            "step_templates": [step.to_dict() for step in spec.steps],
        } for spec in sorted(specs.values(), key=rank)[:20]]
        result = {"mode": mode, "tools": tools}
        if refresh_error:
            result["refresh_error"] = refresh_error
        return result
    if operation != "run":
        raise ValueError("Unknown OpenCode operation")
    spec = specs.get(request["name"])
    if spec is None or template_fingerprint(spec) != request["fingerprint"]:
        raise ValueError("Template unavailable or fingerprint changed; search again")

    def primitive(name):
        def call(**args):
            send({"type": "call", "name": name, "input": args})
            reply = json.loads(sys.stdin.readline())
            if "error" in reply:
                raise ValueError("OpenCode declined or failed a primitive")
            return reply["result"]
        return call

    result = MetaToolExecutor({n: primitive(n) for n in available}).execute(spec, request["inputs"])
    return result.output


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    rpc = sub.add_parser("host")
    rpc.add_argument("--state", type=Path, required=True)
    imp = sub.add_parser("import-traces", help="Import explicitly supplied OpenCode 2 session exports")
    imp.add_argument("--input", type=Path, nargs="+", required=True)
    imp.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "import-traces":
        unique, observed = {}, set()
        for path in args.input:
            if path.resolve() == args.out.resolve():
                parser.error("Output would overwrite an input")
            for trace in import_export(json.loads(path.read_text())):
                if trace.trace_id in unique and unique[trace.trace_id] != trace:
                    parser.error("Conflicting OpenCode trace identity")
                if trace.trace_id not in unique:
                    identities = {(trace.metadata["session_id"], c.call_id) for c in trace.calls}
                    if observed.intersection(identities):
                        parser.error("Overlapping calls: use a single evidence source per execution")
                    observed.update(identities)
                unique[trace.trace_id] = trace
        _atomic_json(args.out, {"traces": [t.to_dict() for t in unique.values()]})
        print(f"Imported {len(unique)} OpenCode segments")
        return
    try:
        value = asyncio.run(handle(args.state, json.loads(sys.stdin.readline())))
        send({"type": "result", "value": value})
    except Exception as exc:
        send({"type": "error", "message": str(exc)[:400]})
        sys.exit(1)


if __name__ == "__main__":
    main()
