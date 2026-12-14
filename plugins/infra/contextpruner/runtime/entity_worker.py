"""ContextPruner JSON-lines adapter: current-file snapshots, one model call per selection."""

import argparse
import hashlib
import json
from pathlib import Path
import sys
import traceback
from tokenizers import Tokenizer
from file_graph import FileGraphStore, prepare, PROFILE


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


def failure_result(operation, error):
    result = {"reason": "worker_error", "error": repr(error)}
    if operation == "preflight":
        result["eligible"] = False
    else:
        result.update(decision="keep_all", reason="selector_error")
    return result


def serve(root, index, tokenizer_path, header_language=None):
    metadata = prepare(root, index, header_language)
    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    graph = FileGraphStore(index, tokenizer, header_language)
    emit(
        {
            "type": "ready",
            "metadata": metadata,
            "budget_tokenizer": {
                "path": str(tokenizer_path),
                "sha256": hashlib.sha256(Path(tokenizer_path).read_bytes()).hexdigest(),
            },
        }
    )
    for line in sys.stdin:
        request = json.loads(line)
        try:
            if request["op"] == "count_tokens":
                texts = request["texts"]
                if not isinstance(texts, list) or not all(isinstance(text, str) for text in texts):
                    raise ValueError("Token counting requires a list of strings")
                emit(
                    {
                        "type": "result",
                        "id": request["id"],
                        "result": {"counts": [graph.count(text) for text in texts]},
                    }
                )
                continue
            if request["op"] == "preflight":
                emit(
                    {
                        "type": "result",
                        "id": request["id"],
                        "result": graph.preflight(request["record"]),
                    }
                )
                continue
            if request["op"] != "select":
                raise ValueError("Unknown worker operation")
            phase_number = 0

            def model(system, prompt, phase):
                nonlocal phase_number
                phase_number += 1
                if phase_number > 1:
                    raise ValueError("selection exceeded one model request")
                emit(
                    {
                        "type": "model_request",
                        "id": request["id"],
                        "phase": phase,
                        "system": system,
                        "prompt": prompt,
                    }
                )
                response = json.loads(sys.stdin.readline())
                if response.get("id") != request["id"]:
                    raise ValueError("Mismatched selector response")
                if response.get("error"):
                    raise ValueError(response["error"])
                return response["decision"]

            result = graph.select(request["record"], model)
            result["raw_tokens"] = graph.count(request["record"]["raw_output"])
            emit({"type": "result", "id": request["id"], "result": result})
        except Exception as error:
            traceback.print_exc(file=sys.stderr)
            emit(
                {
                    "type": "result",
                    "id": request["id"],
                    "result": failure_result(request.get("op"), error),
                }
            )


if __name__ == "__main__":
    # The worker protocol is UTF-8 regardless of the host locale.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--tokenizer", type=Path, required=True)
    parser.add_argument("--profile", choices=(PROFILE,), default=PROFILE)
    parser.add_argument("--header-language", choices=("c", "cpp"))
    args = parser.parse_args()
    serve(args.root, args.index, args.tokenizer, args.header_language)
