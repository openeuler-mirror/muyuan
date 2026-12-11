import asyncio
import json

import pytest

from bate.opencode.__main__ import handle
from bate.opencode.traces import import_export, segments


def completed(index):
    return {"name": "read", "messageID": "m", "id": "outer", "childIndex": index,
            "status": "completed", "input": {"path": "file", "offset": index, "limit": 1},
            "content": "page", "output": {"next": index + 1}}


def test_code_mode_real_children_keep_distinct_ids_and_turn():
    calls = [completed(1), completed(2)]
    trace, = segments("s", "e", calls)
    assert trace.calls[0].call_id != trace.calls[1].call_id
    assert trace.calls[0].turn_id == trace.calls[1].turn_id
    assert trace.calls[0].result["output"]["next"] == 2
    assert not segments("s", "e", [calls[0], calls[0]])
    assert not segments("s", "e", [calls[0], {"name": "execute"}, calls[1]])
    assert not segments("s", "e", [calls[0], {**calls[1], "status": "error"}])


@pytest.mark.parametrize("rows", ["not a list", {"a": "call"}, [completed(1), None], ["not a call"]])
def test_evidence_requires_a_list_of_call_objects(rows):
    with pytest.raises(ValueError, match="array of objects"):
        import_export({"session": "s", "execution": "e", "calls": rows})


def read_message(i):
    row = completed(i)
    return {"id": f"m{i}", "type": "assistant", "finish": "tool-calls", "content": [
        {"type": "tool", "id": "call", "name": "read", "state": {
            "status": "completed", "input": row["input"],
            "content": [{"type": "text", "text": row["content"]}]}}]}


def test_import_official_v2_exports_needs_observed_completed_results():
    messages = [{"type": "user", "id": "u"}, read_message(1), read_message(2)]
    payload = {"info": {"id": "s"}, "messages": messages}
    assert not import_export(payload)
    messages.append({"type": "assistant", "finish": "stop"})
    trace, = import_export(payload)
    assert [c.result for c in trace.calls] == [{"content": "page"}] * 2
    messages[1]["content"][0]["state"]["status"] = "error"
    assert not import_export(payload)
    messages[1] = read_message(1)
    opaque = read_message(2)["content"][0]
    opaque.update(name="execute")
    opaque["state"]["metadata"] = {"toolCalls": [{"tool": "read"}, {"tool": "read"}]}
    messages[2]["content"] = [opaque]
    assert not import_export(payload)


@pytest.mark.parametrize("info", [
    {"time": {"created": 1, "busy": 2}},
    {"time": {"idle": 5, "busy": 6}, "outcome": "succeeded"},
    {"time": {"idle": 5}},
    {"outcome": "failed"},
])
def test_import_does_not_use_model_stop_for_host_with_execution_state(info):
    messages = [{"type": "user", "id": "u"}, read_message(1), read_message(2),
                {"type": "assistant", "finish": "stop"}]
    assert not import_export({"data": {"info": {"id": "s", **info}, "messages": messages}})


@pytest.mark.parametrize("outcome", ["failed", "interrupted"])
def test_import_idle_outcome_applies_to_whole_turn(outcome):
    def prompt(name, index):
        return [{"type": "user", "id": name}, read_message(index), read_message(index + 1),
                {"type": "assistant", "finish": "stop"}]

    messages = [*prompt("first", 1), {"type": "idle", "outcome": "succeeded"},
                *prompt("failed-turn", 3), *prompt("steered", 5), {"type": "idle", "outcome": outcome},
                *prompt("recovered", 7), {"type": "idle", "outcome": "succeeded"},
                *prompt("unfinished", 9)]
    # The last prompt is busy. The two earlier successful executions stay eligible.
    info = {"id": "session", "time": {"idle": 10, "busy": 11}, "outcome": "succeeded"}
    traces = import_export({"info": info, "messages": messages})
    assert [json.loads(trace.trace_id)[1] for trace in traces] == ["first", "recovered"]


def test_static_seed_requires_review_and_available_native_tools(tmp_path):
    from bate.naming import template_fingerprint
    from bate.spec import MetaToolSpec, StepSpec
    spec = MetaToolSpec("double", "two reads", {"type": "object"},
                        (StepSpec("a", "read", {"path": "a"}), StepSpec("b", "read", {"path": "b"})))
    (tmp_path / "catalog.json").write_text(json.dumps({"meta_tools": [spec.to_dict()]}))
    config = tmp_path / "config.json"
    search = {"op": "search", "available": ["read"], "query": "double"}
    config.write_text(json.dumps({"mode": "static"}))
    assert not asyncio.run(handle(tmp_path, search))["tools"]
    config.write_text(json.dumps({"mode": "static", "approved_meta_tools": {"double": template_fingerprint(spec)}}))
    assert asyncio.run(handle(tmp_path, search))["tools"][0]["name"] == "double"
    assert not asyncio.run(handle(tmp_path, {**search, "available": ["grep"]}))["tools"]
