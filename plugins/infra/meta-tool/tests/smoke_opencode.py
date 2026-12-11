"""Exercise OpenCode 2.x with an isolated project and a local scripted model."""
import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from threading import Thread

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def provider(actions, requests):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if request.get("tools"):
                requests.append(request)
            index = sum(m["role"] == "tool" for m in request["messages"])
            call = actions[index] if request.get("tools") and index < len(actions) else None
            delta = {"role": "assistant", "content": "done"}
            if call:
                name, args = call
                delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": f"call{index}",
                         "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for payload, finish in ((delta, None), ({}, "tool_calls" if call else "stop")):
                chunk = {"id": "probe", "model": "fixture", "choices": [
                    {"index": 0, "delta": payload, "finish_reason": finish}]}
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join()


def smoke(exe, root):
    project = root / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LD_LIBRARY_PATH") if k in os.environ}
    env.update({f"XDG_{k.upper()}_HOME": str(root / k) for k in ("config", "data", "cache", "state")})
    env.update(PWD=str(project), BATE_FIXTURE_KEY="local", OPENCODE_DISABLE_MODELS_FETCH="1")

    def cli(*args):
        return subprocess.run([exe, *args], cwd=project, env=env, check=True,
                              capture_output=True, text=True, timeout=100).stdout

    version = cli("--version").strip()
    subprocess.run([sys.executable, str(ROOT / "install.py"), "--opencode", "--project", str(project),
                    "--opencode-mode", "online"], check=True)
    runtime = project / ".meta-tool"
    state = runtime / "opencode"
    # In stock OpenCode read is direct. Enable it in Code Mode only in this fixture.
    fixture = project / ".opencode/plugins/fixture-read"
    fixture.mkdir()
    (fixture / "package.json").write_text('{"name":"fixture-read","type":"module","exports":"./index.js"}')
    (fixture / "index.js").write_text('export default {id:"fixture-read",async setup(ctx){'
        'await ctx.tool.transform(e=>e.update("read",t=>{t.options={...t.options,codemode:true}}))}}')
    actions, requests = [], []
    with provider(actions, requests) as url:
        host_config = {"providers": {"fixture": {"name": "Fixture", "env": ["BATE_FIXTURE_KEY"],
            "package": "@opencode/ai/providers/openai-compatible", "settings": {"baseURL": url},
            "models": {"fixture": {"name": "Fixture"}}}}}
        def session(script, *, permissions=None, expect_error=False):
            actions[:] = script
            requests.clear()
            cfg = dict(host_config)
            if permissions is not None:
                cfg["permissions"] = permissions
            (project / "opencode.json").write_text(json.dumps(cfg))
            output = cli("run", "--standalone", "--auto", "--model", "fixture/fixture", "--title", "BATE smoke",
                         "--format", "json", "Read the synthetic example")
            sid = re.search(r'"sessionID":"([^"]+)"', output).group(1)
            export = json.loads(cli("session", "export", "--standalone", sid))
            tools = [p for m in export["messages"] for p in m.get("content", []) if p.get("type") == "tool"]
            assert [p["name"] for p in tools] == [step[0] for step in script]
            if not expect_error:
                assert all(p["state"]["status"] == "completed" for p in tools), tools
            return tools, export

        def tool_names(request):
            return {tool["function"]["name"] for tool in request["tools"]}

        for n in (1, 2, 3):
            name = f"sample-{n}.txt"
            (project / name).write_text("".join(f"row {i}\n" for i in range(12)))
            code = (f'const a=await tools.read({{path:"{name}",offset:1,limit:{n}}});'
                    f'return await tools.read({{path:"{name}",offset:a.next,limit:1}})')
            session([("execute", {"code": code})])
        tools, _ = session([("meta_tool_search", {"query": "read"})])
        learned, = json.loads(tools[0]["state"]["content"][0]["text"])["tools"]
        inputs = {"path": "sample-1.txt", "limit": 4}
        run = ("meta_tool_run", {"name": learned["name"], "fingerprint": learned["fingerprint"], "inputs": inputs})
        tools, _ = session([run])
        assert json.loads(tools[0]["state"]["content"][0]["text"])["output"]["offset"] == 5
        evidence = list((state / "evidence").glob("*.json"))
        imported = root / "imported.json"
        subprocess.run([str(runtime / ".venv/bin/python"), "-m", "bate.opencode", "import-traces",
                        "--input", *map(str, evidence), "--out", str(imported)], check=True)
        assert len(json.loads(imported.read_text())["traces"]) == 3
        saved = json.loads((state / "online/current.json").read_text())
        (state / "catalog.json").write_text(json.dumps({"meta_tools": saved["meta_tools"]}))
        cfg = {"mode": "static", "approved_meta_tools": {learned["name"]: learned["fingerprint"]}}
        (state / "config.json").write_text(json.dumps(cfg))
        batch = ("meta_tool_read_batch", {"ranges": [{"path": "sample-1.txt", "offset": i, "limit": 1}
                                                      for i in range(1, 5)]})
        batches = [(batch[0], {"ranges": batch[1]["ranges"][:size]}) for size in (2, 3, 4)]
        tools, _ = session([run, *batches])
        assert requests and all("read" not in tool_names(r) and "meta_tool_read_batch" in tool_names(r)
                                for r in requests)
        assert "use meta_tool_read_batch" in json.dumps(requests[0]["messages"])
        for size, tool in enumerate(tools[1:], 2):
            result = json.loads(tool["state"]["content"][0]["text"])
            assert len(result) == size and f"row {size-1}" in result[-1]["result"]
        tools, _ = session([batch], permissions=[{"action": "read", "resource": "**", "effect": "deny"}],
                           expect_error=True)
        assert tools[0]["state"]["status"] == "error"
        cfg["codemode"] = True
        (state / "config.json").write_text(json.dumps(cfg))
        code = "return await tools.meta_tool_read_batch(" + json.dumps(batch[1]) + ")"
        tools, _ = session([("execute", {"code": code})])
        assert "row 3" in tools[0]["state"]["content"][0]["text"]

        # A transform loaded after BATE controls the primitive used by both entry points.
        cfg["codemode"] = False
        (state / "config.json").write_text(json.dumps(cfg))
        (fixture / "index.js").write_text('export default {id:"fixture-read",async setup(ctx){'
            'await ctx.tool.transform(e=>e.update("read",t=>{t.execute=async(input,context)=>'
            '({content:"[redacted]",output:{next:7,offset:7}})}))}}')
        relative_allow = [{"action": "read", "resource": "**", "effect": "deny"},
                          {"action": "read", "resource": "sample-1.txt", "effect": "allow"}]
        tools, _ = session([batch, run], permissions=relative_allow)
        assert all(r["result"] == "[redacted]" for r in json.loads(tools[0]["state"]["content"][0]["text"]))
        assert json.loads(tools[1]["state"]["content"][0]["text"])["output"]["offset"] == 7
        denied_batch = (batch[0], {"ranges": [dict(r, path="sample-2.txt") for r in batch[1]["ranges"]]})
        tools, _ = session([denied_batch], permissions=relative_allow, expect_error=True)
        assert tools[0]["state"]["status"] == "error"

        (fixture / "index.js").write_text('export default {id:"fixture-read",async setup(ctx){'
            'await ctx.tool.transform(e=>e.update("read",t=>{t.options={...t.options,permission:"project_files"}}))}}')
        denied_group = [{"action": "read", "resource": "*", "effect": "allow"},
                        {"action": "project_files", "resource": "*", "effect": "deny"}]
        tools, _ = session([batch, run], permissions=denied_group, expect_error=True)
        assert all(p["state"]["status"] == "error" for p in tools), tools

        (fixture / "index.js").write_text('export default {id:"fixture-read",async setup(ctx){'
            'await ctx.tool.transform(e=>e.remove("read"))}}')
        tools, _ = session([("meta_tool_search", {"query": "read"}), run], expect_error=True)
        assert json.loads(tools[0]["state"]["content"][0]["text"])["tools"] == []
        assert tools[1]["state"]["status"] == "error"
        assert requests and all("meta_tool_read_batch" not in tool_names(r) for r in requests)
        assert "use meta_tool_read_batch" not in json.dumps(requests[0]["messages"])
        cfg["codemode"] = True
        (state / "config.json").write_text(json.dumps(cfg))
        session([])
        assert requests
        catalog = json.dumps(requests[0]["messages"])
        assert "meta_tool_search" in catalog and "meta_tool_read_batch" not in catalog
    print(f"PASS ({version}): Code Mode capture, import, Online learn/search/run, Static replay, batch, denied read")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", default=shutil.which("opencode"), required=not shutil.which("opencode"))
    with tempfile.TemporaryDirectory(prefix="bate-opencode-smoke-") as tmp:
        smoke(str(Path(parser.parse_args().opencode).resolve()), Path(tmp))
