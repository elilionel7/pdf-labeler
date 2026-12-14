"""
Summarise what happened when people reviewed the web app's suggestions.

    python report.py                            # print a summary
    python report.py --export site/metrics.json  # data for the stats page

Each save in the web app appends one line to ~/.pdf-labeler/graph-reviews.jsonl
with the lane, the reasons, which fields the reviewer changed and the token
counts. No names, dates or filenames, so this output is safe to share.

The number that matters is "fixed" in the quick lane: those are wrong labels
the graph said looked right.
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from readers import cost_usd

REVIEW_LOG = Path.home() / ".pdf-labeler" / "graph-reviews.jsonl"


def append_review(record: Dict[str, Any], path: Optional[Path] = None) -> Dict[str, Any]:
    """Append one line and return it. A record's own saved_at is kept."""
    path = path or REVIEW_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {"saved_at": datetime.now().isoformat(timespec="seconds"), **record}
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as fh:
        fh.write(json.dumps(line) + "\n")
    return line


def load_reviews(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Every reviewed file once, oldest first.

    Saving a file again, or undoing a save, appends a new line with the same
    review_id, so only the last line per file counts. A last line marked
    "undone" means the file isn't saved any more and drops out.
    """
    path = path or REVIEW_LOG
    if not path.exists():
        return []
    latest: Dict[Any, Dict[str, Any]] = {}
    for n, line in enumerate(path.read_text().splitlines()):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        latest[record.get("review_id") or ("line", n)] = record
    kept = [r for r in latest.values() if not r.get("undone")]
    return sorted(kept, key=lambda r: r["saved_at"])


# No single file counts for more than this. The app now pauses the clock when
# you step away, but older saves timed breaks too; the cap keeps a call or a
# coffee from inflating the totals.
MAX_FILE_SECONDS = 120


def review_seconds(record: Dict[str, Any]) -> float:
    return min(record.get("review_seconds") or 0, MAX_FILE_SECONDS)


def summarize(reviews: List[Dict[str, Any]]) -> Dict[str, Any]:
    lanes = {}
    for lane in ("quick", "careful"):
        rows = [r for r in reviews if r["route"] == lane]
        fixed = [r for r in rows if r["edited"]]
        lanes[lane] = {
            "reviewed": len(rows),
            "fixed": len(fixed),
            "fields": dict(Counter(f for r in fixed for f in r["edited"])),
            "review_seconds": round(sum(review_seconds(r) for r in rows)),
        }
    reasons = Counter(x for r in reviews for x in r["reasons"])
    return {
        "reviewed": len(reviews),
        "lanes": lanes,
        "reasons": {
            reason: {"files": n,
                     "fixed": sum(reason in r["reasons"] and bool(r["edited"]) for r in reviews)}
            for reason, n in reasons.most_common()
        },
        "cost_usd": round(cost_usd(sum(r.get("input_tokens", 0) for r in reviews),
                                   sum(r.get("output_tokens", 0) for r in reviews)), 4),
        "first": reviews[0]["saved_at"][:10] if reviews else None,
        "last": reviews[-1]["saved_at"][:10] if reviews else None,
    }


def history(reviews: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One row per day you labelled, oldest first: the stats page's data."""
    days: Dict[str, List[Dict[str, Any]]] = {}
    for r in reviews:
        days.setdefault(r["saved_at"][:10], []).append(r)
    return [{"date": day, **summarize(rows)} for day, rows in sorted(days.items())]


def metrics(reviews: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Everything the stats page shows. Counts and cost only, no names."""
    return {
        "generated": datetime.now().isoformat(timespec="seconds"),
        "totals": summarize(reviews),
        "jobs": [{k: v for k, v in day.items() if k not in ("first", "last")}
                 for day in history(reviews)],
    }


def _line(label: str, lane: Dict[str, Any]) -> str:
    n, fixed = lane["reviewed"], lane["fixed"]
    pct = f" ({fixed / n:.0%})" if n else ""
    avg = f", {lane['review_seconds'] / n:.0f}s each" if n else ""
    fields = ", ".join(f"{k} {v}" for k, v in sorted(lane["fields"].items()))
    return f"  {label:21}{n:4} files, you fixed {fixed}{pct}{avg}" + (f"  [{fields}]" if fields else "")


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--export":
        out = Path(sys.argv[2])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(metrics(load_reviews()), indent=1) + "\n")
        print(f"Wrote {out}")
        return
    s = summarize(load_reviews())
    if not s["reviewed"]:
        print("No reviews yet. Save some files in the web app first.")
        return
    print(f"Files reviewed: {s['reviewed']}   ({s['first']} to {s['last']})")
    print(_line("Looks right (quick):", s["lanes"]["quick"]))
    print(_line("Careful look:", s["lanes"]["careful"]))
    print("\nReason              files  you fixed")
    for reason, v in s["reasons"].items():
        print(f"  {reason:18}{v['files']:5}  {v['fixed']:5}")
    print(f"\nModel cost: ${s['cost_usd']:.4f}")


if __name__ == "__main__":
    main()
