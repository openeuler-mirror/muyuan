"""The release policy is shared with the JavaScript adapters and installer."""

import json
from pathlib import Path

POLICY = json.loads(
    (Path(__file__).resolve().parent.parent / "config/defaults.json").read_text(encoding="utf-8")
)
PRESELECTION = POLICY["preselection"]
