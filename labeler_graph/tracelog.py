"""
Trace log: one JSON line per file, one step per graph node.

Traces go to ~/.pdf-labeler/traces/ with owner-only permissions. A full trace
contains client names and dates. A redacted trace keeps only each step's
`summary` and replaces the path with a short hash, so it holds no names.
Neither is read by export_stats.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

TRACE_DIR = Path.home() / ".pdf-labeler" / "traces"


class TraceLog:
    def __init__(self, redact: bool, directory: Path = TRACE_DIR) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        kind = "redacted" if redact else "full"
        self.path = directory / f"{datetime.now():%Y%m%d-%H%M%S}-{kind}.jsonl"
        self.path.touch(mode=0o600)
        self.redact = redact
        self._lock = threading.Lock()

    def write(self, state: Dict[str, Any], **extra: Any) -> None:
        record = {
            "file": state["pdf_path"],
            "route": state["route"],
            "reasons": state["reasons"],
            "suggested_name": state["suggested_name"],
            "steps": state["steps"],
            **extra,
        }
        if self.redact:
            record = redacted(record)
        with self._lock, self.path.open("a") as fh:
            fh.write(json.dumps(record) + "\n")


def redacted(record: Dict[str, Any]) -> Dict[str, Any]:
    """Keep known-safe fields only, rather than strip known-unsafe ones."""
    out = {
        "file_id": hashlib.sha256(record["file"].encode()).hexdigest()[:12],
        "route": record["route"],
        "reasons": record["reasons"],
        "steps": [{"node": s["node"], "summary": s["summary"]} for s in record["steps"]],
    }
    for key, value in record.items():
        if key not in ("file", "route", "reasons", "suggested_name", "steps"):
            out[key] = value
    return out
