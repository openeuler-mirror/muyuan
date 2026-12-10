"""Best-effort diagnostic files; source decisions never depend on storage."""

import json
import os
import sys

_warned = False


def unavailable(error):
    global _warned
    if not _warned:
        _warned = True
        print("ContextPruner audit unavailable: " + type(error).__name__, file=sys.stderr)


def write_json(path, value, *, only_missing=False):
    try:
        missing = []
        parent = path.parent
        while not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o700, exist_ok=True)
        path.parent.chmod(0o700)
        if only_missing and path.exists():
            path.chmod(0o600)
            return
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    except OSError as error:
        unavailable(error)
