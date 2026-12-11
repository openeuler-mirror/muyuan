import asyncio
import io
import json
import os
import sys
from dataclasses import replace

import pytest

from bate.codex.online import online_policy_id
from bate.naming import template_fingerprint
from bate.opencode.__main__ import handle, settings
from bate.spec import MetaToolSpec, StepSpec


@pytest.mark.parametrize(("failure", "error"), [
    ("truncated", "JSONDecodeError"), ("malformed_call", "ValueError"),
    ("writer_unavailable", "IsADirectoryError"), ("read_only_lock", "PermissionError"),
])
def test_search_with_broken_evidence_keeps_approved_and_policy_matched_specs(tmp_path, monkeypatch, failure, error):
    seed = MetaToolSpec("seed", "read two pages", {"type": "object", "properties": {"path": {"type": "string"}}}, (
        StepSpec("first", "read", {"path": "seed.txt"}),
        StepSpec("second", "read", {"path": {"$input": "path"}, "offset": {"$step": "first", "path": ["output", "next"]}}),
    ), output={"$step": "second", "path": ["content"]})
    learned = replace(seed, name="learned", steps=(StepSpec("first", "read", {"path": "learned.txt"}), seed.steps[1]))
    (tmp_path / "config.json").write_text(json.dumps({
        "mode": "online", "approved_meta_tools": {"seed": template_fingerprint(seed)}}))
    (tmp_path / "catalog.json").write_text(json.dumps({"meta_tools": [seed.to_dict()]}))
    (tmp_path / "online").mkdir()
    (tmp_path / "evidence").mkdir()
    if failure == "writer_unavailable":
        # Force the writer open to fail even when the test process runs as root.
        (tmp_path / "online/writer.lock").mkdir()
    elif failure == "read_only_lock":
        lock = tmp_path / "online/writer.lock"
        lock.touch(mode=0o400)
        if os.access(lock, os.W_OK):
            pytest.skip("this user can override the read-only lock")
    else:
        evidence = "{" if failure == "truncated" else json.dumps({
            "session": "s", "execution": "e", "calls": ["not a call"],
        })
        (tmp_path / "evidence/bad.json").write_text(evidence)
    checkpoint = tmp_path / "online/current.json"
    published = {"format": "bate-codex-online-v1", "policy_id": online_policy_id(settings(tmp_path)),
                 "input_digest": "digest", "version": "v1", "segments": 3, "sessions": 3,
                 "meta_tools": [learned.to_dict()]}
    checkpoint.write_text(json.dumps(published))

    def search():
        return asyncio.run(handle(tmp_path, {"op": "search", "available": ["read"]}))

    found = search()
    assert found["refresh_error"] == error
    tools = {row["name"]: row for row in found["tools"]}
    assert set(tools) == {"seed", "learned"}
    for spec in (seed, learned):
        assert tools[spec.name]["step_templates"] == [step.to_dict() for step in spec.steps]
    replies = [json.dumps({"result": {"output": {"next": 2}}}), json.dumps({"result": {"content": "page 2"}})]
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(replies) + "\n"))
    assert asyncio.run(handle(tmp_path, {"op": "run", "name": learned.name, "available": ["read"],
                                        "fingerprint": template_fingerprint(learned),
                                        "inputs": {"path": "learned.txt"}})) == "page 2"
    with pytest.raises(ValueError, match="refresh failed"):
        asyncio.run(handle(tmp_path, {"op": "refresh"}))

    checkpoint.write_text(json.dumps({**published, "policy_id": "different"}))
    assert [row["name"] for row in search()["tools"]] == ["seed"]
    with pytest.raises(ValueError, match="unavailable"):
        asyncio.run(handle(tmp_path, {"op": "run", "available": ["read"], "name": "learned",
                                     "fingerprint": template_fingerprint(learned), "inputs": {}}))


def test_search_and_run_reject_incomplete_publication(tmp_path):
    learned = MetaToolSpec("cached", "two reads", {"type": "object"}, (
        StepSpec("a", "read", {"path": "a"}), StepSpec("b", "read", {"path": "b"})))
    (tmp_path / "config.json").write_text(json.dumps({"mode": "online"}))
    (tmp_path / "catalog.json").write_text('{"meta_tools":[]}')
    (tmp_path / "online").mkdir()
    (tmp_path / "online/current.json").write_text(json.dumps({
        "format": "bate-codex-online-v1", "policy_id": online_policy_id(settings(tmp_path)),
        "meta_tools": [learned.to_dict()],
    }))
    search = asyncio.run(handle(tmp_path, {"op": "search", "available": ["read"]}))
    assert search["refresh_error"]
    assert not search["tools"]
    with pytest.raises(ValueError, match="unavailable"):
        asyncio.run(handle(tmp_path, {"op": "run", "name": learned.name, "available": ["read"],
                                     "fingerprint": template_fingerprint(learned), "inputs": {}}))
