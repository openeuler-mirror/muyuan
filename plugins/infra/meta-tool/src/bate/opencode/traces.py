"""Import sealed OpenCode tool sequences. Never evaluate Code Mode source."""
import json
from pathlib import Path

from ..models import ToolCall, Trace

READ_ONLY = frozenset({"read", "glob", "grep"})
MAX_BYTES = 16 * 1024 * 1024


def content_value(content):
    if isinstance(content, list) and all(isinstance(p, dict) and p.get("type") == "text" for p in content):
        return "\n".join(p["text"] for p in content)
    return content


def segments(session, execution, rows, allowed=READ_ONLY):
    if not all(isinstance(v, str) and v for v in (session, execution)):
        raise ValueError("Missing OpenCode session/execution identity")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("OpenCode calls must be an array of objects")
    current, result, seen = [], [], set()
    for row in [*rows, None]:
        if row is not None and row.get("name") in allowed:
            mid, cid = row.get("messageID"), row.get("id")
            if not all(isinstance(x, str) and x for x in (mid, cid)):
                raise ValueError("Missing OpenCode message/call identity")
            identity = (mid, cid, row.get("childIndex"))
            if identity in seen or row.get("status") != "completed":
                return []  # An interrupted or ambiguous execution is not evidence.
            if not isinstance(row.get("input"), dict) or row.get("content") is None:
                return []
            seen.add(identity)
            result_value = {"content": content_value(row["content"])}
            if "output" in row:
                result_value["output"] = row["output"]
            current.append(ToolCall(row["name"], row["input"], result_value,
                                    call_id=json.dumps(identity), turn_id=mid))
        else:
            if len(current) >= 2:
                trace_id = json.dumps([session, execution, len(result)], separators=(",", ":"))
                result.append(Trace(trace_id, tuple(current), True, {"session_id": session,
                    "host": "opencode", "task_success_verified": False}))
            current = []
    return result


def import_export(payload):
    """Import stop-finished calls from successful OpenCode execution turns."""
    if {"session", "execution", "calls"} <= payload.keys():
        return segments(payload["session"], payload["execution"], payload["calls"])
    data = payload.get("data", payload)
    info, messages = data["info"], data["messages"]
    sid = info["id"]
    traces = []
    start = 0
    for index, msg in enumerate(messages):
        if msg.get("type") == "idle":
            # The outcome covers every prompt since the previous idle marker.
            if msg.get("outcome") == "succeeded" and not msg.get("error"):
                traces.extend(_stopped_traces(sid, messages[start:index]))
            start = index + 1
    # On a first execution the host sets time.busy before it emits any idle message.
    # Only exports without execution-state fields use assistant stops as a fallback.
    time = info.get("time", {})
    if (start == 0 and "outcome" not in info and isinstance(time, dict)
            and time.keys().isdisjoint(("busy", "idle"))):
        return _stopped_traces(sid, messages)
    return traces


def _stopped_traces(sid, messages):
    traces, rows, execution, valid = [], [], None, True
    for msg in messages:
        kind = msg.get("type")
        if kind == "user":
            rows, execution, valid = [], msg["id"], True
        elif kind == "error":
            execution = None
        elif kind == "assistant" and execution:
            if msg.get("error"):
                valid = False
            tool_parts = [p for p in msg.get("content", []) if p.get("type") == "tool"]
            # An export has no start hooks. Only join calls from the same message
            # when their timestamps establish serial execution.
            if len(tool_parts) > 1:
                prev = None
                for part in tool_parts:
                    time = part.get("time", {})
                    start, end = time.get("ran"), time.get("completed")
                    if start is None or end is None or (prev is not None and start <= prev):
                        valid = False
                        break
                    prev = end
            for part in tool_parts:
                state = part["state"]
                if state["status"] != "completed":
                    valid = False
                rows.append({**state, "id": part["id"], "name": part["name"], "messageID": msg["id"]})
            if msg.get("finish") == "stop":
                if valid:
                    traces.extend(segments(sid, execution, rows))
                execution = None
    return traces


def load_evidence(paths, allowed):
    # Each successful execution is atomically published as one immutable file.
    folders = [Path(p) for p in paths]
    records = {}
    for folder in folders:
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.json")):
            if path.is_symlink() or path.stat().st_size > MAX_BYTES:
                raise ValueError("Invalid OpenCode evidence file")
            event = json.loads(path.read_bytes())
            for trace in segments(event["session"], event["execution"], event["calls"], allowed):
                if trace.trace_id in records and records[trace.trace_id] != trace:
                    raise ValueError("Conflicting OpenCode trace identity")
                records[trace.trace_id] = trace
    return sorted(records.values(), key=lambda t: t.trace_id)
