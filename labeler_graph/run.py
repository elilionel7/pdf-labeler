"""
Run the graph over a PDF or a folder and print a suggested name and route for
each file. It never renames anything. Writes a full trace (with names).

    python run.py path/to/folder --limit 10
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from graph import build_graph, label_pdf
from tracelog import TraceLog

from ai_reader import load_settings


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    target = Path(args.path)
    pdfs = [target] if target.is_file() else sorted(target.glob("*.pdf"))
    if args.limit:
        pdfs = pdfs[: args.limit]

    settings = load_settings()
    graph = build_graph()
    trace = TraceLog(redact=False)

    def one(pdf: Path) -> None:
        state = label_pdf(graph, str(pdf), settings)
        trace.write(state)
        reasons = ", ".join(state["reasons"]) or "-"
        print(f"{state['route']:8} {pdf.name} -> {state['suggested_name'] or '?'}  [{reasons}]")

    with ThreadPoolExecutor(args.workers) as pool:
        list(pool.map(one, pdfs))
    print(f"\nTrace: {trace.path}")


if __name__ == "__main__":
    main()
