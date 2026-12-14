"""
Local web app for reviewing the graph's suggestions.

    .venv/bin/python web.py        # then open http://127.0.0.1:8765

It only listens on this computer: each teammate runs their own copy with their
own API key, and no form leaves the machine except to the model. Files are
renamed in place, the way the desktop app does it, and only when you press
Save.

Every request needs the token baked into the page, and the Host header must
be this machine, so another website open in the browser can't drive it.
"""

from __future__ import annotations

import itertools
import os
import re
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from flask import Flask, abort, jsonify, render_template, request, send_file

from graph import build_graph, label_pdf
from report import append_review, load_reviews, metrics, summarize
from tracelog import TraceLog

from ai_reader import _to_dates, load_settings
from formatter import VALID_TYPES, build_filename, clean_name, sanitize

HOST = "127.0.0.1"
PORT = 8765
WORKERS = 4
SITE_DIR = Path(__file__).parent / "site"

# Same date field rules as the desktop app (app.py can't be imported here
# because it pulls in tkinter).
DATE_RE = re.compile(r"\b(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})\b")


def parse_dates_field(raw: str) -> List[date]:
    out = set()
    for m in DATE_RE.finditer(raw or ""):
        mo, dy, yr = (int(x) for x in m.groups())
        try:
            out.add(date(yr + 2000 if yr < 100 else yr, mo, dy))
        except ValueError:
            pass
    return sorted(out)


def dates_to_string(dates: List[date]) -> str:
    return ", ".join(f"{d.month}/{d.day}/{d.year % 100:02d}" for d in dates)


def proposed_filename(name: str, ftype: str, dates_raw: str) -> str:
    """The filename these fields would produce, or "" if they're incomplete."""
    if ftype not in VALID_TYPES:
        return ""
    try:
        return sanitize(build_filename(clean_name(name), ftype, parse_dates_field(dates_raw)))
    except ValueError:
        return ""


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for i in itertools.count(2):
        candidate = path.with_name(f"{path.stem} ({i}){path.suffix}")
        if not candidate.exists():
            return candidate
    raise AssertionError("unreachable")


def move(src: Path, dest: Path) -> Path:
    """Rename src to dest, adding " (2)" etc. if another file has that name.

    A dest that is src itself (same name, or only the capitals differ on a
    case-insensitive disk) is renamed straight, never numbered.
    """
    if dest == src:
        return src
    if dest.exists() and not dest.samefile(src):
        dest = unique_path(dest)
    os.rename(src, dest)
    return dest


@dataclass
class Item:
    id: str
    path: Path
    status: str = "waiting"  # waiting | reading | ready | renamed | error
    state: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    opened_at: Optional[float] = None
    # Each save pushes what to put back on Undo: the path and status before it,
    # and the review line it wrote. All saves of one file share review_id.
    saves: List[Dict[str, Any]] = field(default_factory=list)
    review_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    review_seconds: float = 0.0

    def suggestion(self) -> Dict[str, Any]:
        read = self.state.get("extraction") or {}
        roster = self.state.get("roster") or {}
        return {
            "name": clean_name(roster.get("final_name", "")),
            "type": read.get("file_type", ""),
            "dates": _to_dates(read.get("dates", [])),
        }

    def summary(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "file": self.path.name,
            "status": self.status,
            "route": self.state.get("route", ""),
            "reasons": self.state.get("reasons", []),
            "suggested": self.state.get("suggested_name", ""),
            "error": self.error,
        }

    def detail(self) -> Dict[str, Any]:
        s = self.suggestion()
        second = self.state.get("verification") or {}
        roster = self.state.get("roster") or {}
        extractor = {"name": s["name"], "type": s["type"], "dates": dates_to_string(s["dates"])}
        return {
            **self.summary(),
            # The form shows what you last saved; before that, the extractor's read.
            "fields": self.saves[-1]["fields"] if self.saves else extractor,
            "extractor": extractor,
            "verifier": {
                "name": second.get("full_name", ""),
                "type": second.get("file_type", ""),
                "dates": dates_to_string(_to_dates(second.get("dates", []))),
                "written": second.get("written_dates", []),
                "unsure": second.get("unsure_dates", 0),
            } if second else None,
            "roster": {k: roster.get(k) for k in ("read_name", "final_name", "snapped",
                                                  "score", "runner_up", "runner_up_score")}
            if roster else None,
            "read_errors": [st["detail"]["error"] for st in self.state.get("steps", [])
                            if "error" in st.get("detail", {})],
            "steps": self.state.get("steps", []),
        }


class Workspace:
    """The files loaded in this browser session. Lives only while the server runs."""

    def __init__(self, labeler: Callable[[str], Dict[str, Any]], trace: TraceLog) -> None:
        self.labeler = labeler
        self.trace = trace
        self.items: Dict[str, Item] = {}
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(WORKERS)
        self._ids = itertools.count(1)

    def add_folder(self, folder: Path) -> int:
        pdfs = sorted(p for p in folder.iterdir() if p.suffix.lower() == ".pdf" and p.is_file())
        with self.lock:
            known = {i.path.resolve() for i in self.items.values()}
            new = [Item(str(next(self._ids)), p) for p in pdfs if p.resolve() not in known]
            for item in new:
                self.items[item.id] = item
        for item in new:
            self.pool.submit(self._label, item)
        return len(new)

    def _label(self, item: Item) -> None:
        item.status = "reading"
        try:
            state = self.labeler(str(item.path))
        except Exception as exc:
            item.status, item.error = "error", f"{type(exc).__name__}: {exc}"
            return
        item.state = state
        item.status = "ready"
        self.trace.write(state)

    def get(self, item_id: str) -> Item:
        item = self.items.get(item_id)
        if item is None:
            abort(404)
        return item

    def save(self, item: Item, name: str, ftype: str, dates_raw: str) -> Item:
        """Rename the file. A saved file can be saved again to correct it."""
        if item.status not in ("ready", "renamed"):
            raise ValueError("This file isn't ready to save.")
        filename = proposed_filename(name, ftype, dates_raw)
        if not filename:
            raise ValueError("Fill in name, type and at least one date (like 2/23/26).")
        dates = parse_dates_field(dates_raw)
        before = {"from_path": item.path, "from_status": item.status}
        target = move(item.path, item.path.with_name(filename))

        now = time.monotonic()
        if item.opened_at:
            item.review_seconds += now - item.opened_at
            item.opened_at = now  # so saving twice without reopening isn't counted twice
        s = item.suggestion()
        edited = [k for k, changed in (
            ("name", clean_name(name).lower() != s["name"].lower()),
            ("type", ftype != s["type"]),
            ("dates", dates != s["dates"]),
        ) if changed]
        usage = [st["summary"] for st in item.state.get("steps", [])
                 if "input_tokens" in st["summary"]]
        record = append_review({
            "review_id": item.review_id,
            "route": item.state.get("route"),
            "reasons": item.state.get("reasons", []),
            "edited": edited,
            "review_seconds": round(item.review_seconds, 1),
            "input_tokens": sum(u["input_tokens"] for u in usage),
            "output_tokens": sum(u["output_tokens"] for u in usage),
        })
        fields = {"name": clean_name(name), "type": ftype, "dates": dates_to_string(dates)}
        item.saves.append({**before, "record": record, "fields": fields})
        item.path = target
        item.status = "renamed"
        return item

    def undo(self, item: Item) -> Item:
        """Put back the filename and status from before the last save."""
        if not item.saves:
            raise ValueError("There's no save to undo for this file.")
        last = item.saves[-1]
        back = move(item.path, last["from_path"])
        item.saves.pop()
        item.path = back
        item.status = last["from_status"]
        # The stats go back to the save before this one, or drop the file.
        append_review(item.saves[-1]["record"] if item.saves
                      else {"review_id": item.review_id, "undone": True})
        return item


def create_app(labeler: Optional[Callable[[str], Dict[str, Any]]] = None,
               trace: Optional[TraceLog] = None) -> Flask:
    if labeler is None:
        settings = load_settings()
        if not settings.get("claude_api_key"):
            raise SystemExit("No Claude API key. Add one in the desktop app's Settings "
                             "or set ANTHROPIC_API_KEY.")
        graph = build_graph()
        labeler = lambda path: label_pdf(graph, path, settings)  # noqa: E731
    app = Flask(__name__)
    token = secrets.token_urlsafe(24)
    work = Workspace(labeler, trace or TraceLog(redact=False))
    app.config.update(TOKEN=token, WORKSPACE=work)
    allowed_hosts = {f"{HOST}:{PORT}", f"localhost:{PORT}", "localhost", HOST}

    @app.before_request
    def guard() -> None:
        if request.host not in allowed_hosts:
            abort(403)
        if request.path.startswith("/api/"):
            sent = request.headers.get("X-Labeler-Token") or request.args.get("token", "")
            if not secrets.compare_digest(sent, token):
                abort(403)

    @app.after_request
    def no_store(resp):
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        return resp

    @app.get("/")
    def index():
        return render_template("index.html", token=token)

    @app.post("/api/folder")
    def add_folder():
        folder = Path(os.path.expanduser((request.get_json(force=True) or {}).get("folder", "")))
        if not folder.is_dir():
            return jsonify(error="That folder doesn't exist."), 400
        return jsonify(added=work.add_folder(folder))

    @app.get("/api/items")
    def items():
        return jsonify([i.summary() for i in work.items.values()])

    @app.get("/api/items/<item_id>")
    def item(item_id: str):
        it = work.get(item_id)
        it.opened_at = time.monotonic()
        return jsonify(it.detail())

    @app.get("/api/items/<item_id>/pdf")
    def pdf(item_id: str):
        return send_file(work.get(item_id).path, mimetype="application/pdf")

    @app.post("/api/items/<item_id>/save")
    def save(item_id: str):
        it = work.get(item_id)
        body = request.get_json(force=True) or {}
        try:
            with work.lock:
                work.save(it, body.get("name", ""), body.get("type", ""), body.get("dates", ""))
        except (ValueError, OSError) as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(it.summary())

    @app.post("/api/items/<item_id>/undo")
    def undo(item_id: str):
        it = work.get(item_id)
        try:
            with work.lock:
                work.undo(it)
        except (ValueError, OSError) as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(it.summary())

    @app.post("/api/preview")
    def preview():
        body = request.get_json(force=True) or {}
        return jsonify(filename=proposed_filename(body.get("name", ""), body.get("type", ""),
                                                  body.get("dates", "")))

    @app.get("/api/stats")
    def stats():
        return jsonify(summarize(load_reviews()))

    # The stats page, with live data. Counts and cost only, so no token needed.
    @app.get("/stats")
    def stats_page():
        return send_file(SITE_DIR / "index.html")

    @app.get("/metrics.json")
    def metrics_json():
        return jsonify(metrics(load_reviews()))

    return app


if __name__ == "__main__":
    print(f"Open http://{HOST}:{PORT}  (Ctrl+C to stop)")
    create_app().run(host=HOST, port=PORT, threaded=True)
