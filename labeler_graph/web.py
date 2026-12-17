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
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from flask import Flask, abort, jsonify, render_template, request, send_file

from evaluate import parse_gold
from graph import build_graph, label_pdf
from report import append_review, load_reviews, metrics, summarize
from tracelog import TraceLog

import ai_reader
from ai_reader import SNAP_THRESHOLD, _name_similarity, _to_dates, load_settings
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


# The name lists, shared with the desktop app: employees for TS forms,
# clients for the rest. Read fresh each time, so the next file sees a new name.
def _list_for(ftype: str):
    if ftype == "TS":
        return "employee", ai_reader.load_known_names, ai_reader.save_known_names
    if ftype in ("PCS", "IHR", "Trans", "E&D"):
        return "client", ai_reader.load_known_clients, ai_reader.save_known_clients
    return None


def _norm(name: str) -> str:
    return " ".join(name.split()).lower()


def list_status(name: str, ftype: str) -> Dict[str, Any]:
    """Which list applies, whether the name is on it, and any entry so close
    that adding the name would make a near-duplicate."""
    target = _list_for(ftype)
    if not target:
        return {"list": "", "on_list": False, "close_to": ""}
    kind, load, _ = target
    name = clean_name(name)
    entries = [" ".join(e.split()) for e in load()]
    if not name or any(_norm(e) == _norm(name) for e in entries):
        return {"list": kind, "on_list": bool(name), "close_to": ""}
    best = max(entries, key=lambda e: _name_similarity(_norm(name), _norm(e)), default="")
    close = best if best and _name_similarity(_norm(name), _norm(best)) >= SNAP_THRESHOLD else ""
    return {"list": kind, "on_list": False, "close_to": close}


def add_name_to_list(name: str, ftype: str) -> bool:
    """Add the name to its list. Skipped if it's there already or is a close
    variant of an entry (the reader would match that entry anyway)."""
    status = list_status(name, ftype)
    if not status["list"] or status["on_list"] or status["close_to"]:
        return False
    _, load, save = _list_for(ftype)
    save(load() + [clean_name(name)])
    return True


def remove_name_from_list(name: str, ftype: str) -> None:
    """Take back a name a save added (used by Undo)."""
    target = _list_for(ftype)
    if not target:
        return
    _, load, save = target
    entries = load()
    for i, e in enumerate(entries):
        if _norm(e) == _norm(name):
            save(entries[:i] + entries[i + 1:])
            return


def is_pdf(path: Path) -> bool:
    """A real PDF: named .pdf, not hidden, and starting with %PDF, as Claude
    requires. A "._" file from a USB drive passes the name test only."""
    if path.suffix.lower() != ".pdf" or path.name.startswith(".") or not path.is_file():
        return False
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == b"%PDF"
    except OSError:
        return False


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


# The Mac's own Choose Folder / Choose File dialogs, via AppleScript. A web
# page can't learn a picked file's path, but this server runs on the same
# Mac, so it can ask the system for one.
PICK_SCRIPTS = {
    "folder": [
        "activate",
        'POSIX path of (choose folder with prompt "Choose a folder of scanned PDFs")',
    ],
    "files": [
        "activate",
        'set picked to choose file of type {"com.adobe.pdf"} '
        'with prompt "Choose the PDFs to label" with multiple selections allowed',
        'set out to ""',
        "repeat with f in picked",
        "set out to out & POSIX path of f & linefeed",
        "end repeat",
        "return out",
    ],
}


def pick(kind: str) -> Optional[List[Path]]:
    """Show the chooser and return the picked paths, or None if cancelled."""
    if sys.platform != "darwin":
        raise ValueError("Choosing works on a Mac only. Paste the path instead.")
    args = ["osascript"]
    for line in PICK_SCRIPTS[kind]:
        args += ["-e", line]
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode != 0:
        if "-128" in result.stderr:  # the Cancel button
            return None
        raise ValueError("Couldn't open the chooser. Paste the path instead.")
    return [Path(line) for line in result.stdout.splitlines() if line.strip()]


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

    def add_folder(self, folder: Path, skip_named: bool = True) -> Dict[str, int]:
        """Queue a folder's PDFs. With skip_named, files whose names already
        follow the label format (Name_TYPE_dates.pdf) are left out."""
        # Hidden files are left out, like Finder does. That includes the "._"
        # companions a Mac writes next to each file on a USB drive.
        pdfs = sorted(p for p in folder.iterdir()
                      if p.suffix.lower() == ".pdf" and not p.name.startswith(".") and p.is_file())
        named = [p for p in pdfs if skip_named and parse_gold(p.stem) is not None]
        counts = self.add_files([p for p in pdfs if p not in named])
        return {**counts, "skipped_named": len(named)}

    def add_files(self, paths: List[Path]) -> Dict[str, int]:
        """Queue PDFs to be read. Files already in the list are not read again."""
        pdfs = [p for p in paths if is_pdf(p)]
        with self.lock:
            known = {i.path.resolve() for i in self.items.values()}
            new = []
            for p in sorted(pdfs):
                if p.resolve() not in known:
                    known.add(p.resolve())
                    new.append(Item(str(next(self._ids)), p))
            for item in new:
                self.items[item.id] = item
        for item in new:
            self.pool.submit(self._label, item)
        return {"added": len(new), "already_listed": len(pdfs) - len(new),
                "not_pdf": len(paths) - len(pdfs)}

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

    def save(self, item: Item, name: str, ftype: str, dates_raw: str,
             active_seconds: Optional[float] = None, add_to_list: bool = False) -> Item:
        """Rename the file. A saved file can be saved again to correct it.

        active_seconds is the time the page saw you working on this file
        (it stops counting while you're away). Without it, the time since
        the file was opened is used.
        """
        if item.status not in ("ready", "renamed"):
            raise ValueError("This file isn't ready to save.")
        filename = proposed_filename(name, ftype, dates_raw)
        if not filename:
            raise ValueError("Fill in name, type and at least one date (like 2/23/26).")
        dates = parse_dates_field(dates_raw)
        before = {"from_path": item.path, "from_status": item.status}
        target = move(item.path, item.path.with_name(filename))

        now = time.monotonic()
        if active_seconds is not None:
            item.review_seconds += max(0.0, float(active_seconds))
        elif item.opened_at:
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
        try:
            added = add_to_list and add_name_to_list(name, ftype)
        except OSError:  # the rename is done; a list we can't write shouldn't undo it
            added = False
        record = append_review({
            "review_id": item.review_id,
            "route": item.state.get("route"),
            "reasons": item.state.get("reasons", []),
            "edited": edited,
            "added_to_list": bool(added),
            "review_seconds": round(item.review_seconds, 1),
            "input_tokens": sum(u["input_tokens"] for u in usage),
            "output_tokens": sum(u["output_tokens"] for u in usage),
        })
        fields = {"name": clean_name(name), "type": ftype, "dates": dates_to_string(dates)}
        item.saves.append({**before, "record": record, "fields": fields,
                           "added_name": (clean_name(name), ftype) if added else None})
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
        if last.get("added_name"):
            remove_name_from_list(*last["added_name"])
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
        """A pasted path: a folder, or a single PDF."""
        body = request.get_json(force=True) or {}
        raw = str(body.get("folder", "")).strip().strip("'\"")  # Finder may add quotes
        path = Path(os.path.expanduser(raw)) if raw else None
        if path and path.is_dir():
            return jsonify(work.add_folder(path, bool(body.get("skip_named", True))))
        if path and path.is_file() and path.suffix.lower() == ".pdf":
            if not is_pdf(path):
                return jsonify(error="That file isn't a readable PDF "
                                     "(hidden \"._\" files from USB drives aren't scans)."), 400
            return jsonify({**work.add_files([path]), "skipped_named": 0})
        return jsonify(error="That isn't a folder or a PDF on this computer."), 400

    @app.post("/api/pick")
    def pick_and_add():
        """Open the Mac's own chooser, then add what was picked."""
        body = request.get_json(force=True) or {}
        kind = body.get("kind")
        if kind not in PICK_SCRIPTS:
            return jsonify(error="Unknown chooser."), 400
        try:
            picked = pick(kind)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        if picked is None:
            return jsonify(cancelled=True)
        if kind == "folder":
            return jsonify(work.add_folder(picked[0], bool(body.get("skip_named", True))))
        return jsonify({**work.add_files(picked), "skipped_named": 0})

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
                active = body.get("active_seconds")
                work.save(it, body.get("name", ""), body.get("type", ""), body.get("dates", ""),
                          active if isinstance(active, (int, float)) else None,
                          body.get("add_to_list") is True)
        except (ValueError, OSError) as exc:
            return jsonify(error=str(exc)), 400
        added = it.saves[-1]["added_name"]
        return jsonify({**it.summary(), "added_to_list": list_status("", added[1])["list"]
                        if added else ""})

    @app.post("/api/list-status")
    def name_list_status():
        """Whether a name is on the list for this form type, for the Add box."""
        body = request.get_json(force=True) or {}
        return jsonify(list_status(str(body.get("name", "")), str(body.get("type", ""))))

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
