"""
Score the graph against PDFs whose filenames are already correct.

    python evaluate.py ../HPSCANS ../scans --limit 25

Output is totals only, and the trace is redacted, so no names are printed or
stored.

Some people are spelled two ways across the labelled files. A name counts as
right when it matches any spelling of that person used in the files; the
report says how many files that rule decided.
"""

from __future__ import annotations

import argparse
import random
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

from graph import CAREFUL, QUICK, build_graph, label_pdf
from readers import cost_usd
from tracelog import TraceLog

from ai_reader import SNAP_THRESHOLD, _name_similarity, _to_dates, load_settings
from formatter import VALID_TYPES, clean_name

_GROUP = re.compile(r"^(\d{1,2})-(\d{1,2}(?:,\d{1,2})*)(?:-(\d{2}))?$")


class Gold(NamedTuple):
    name: str
    file_type: str
    dates: List[date]


def parse_gold(stem: str, today: Optional[date] = None) -> Optional[Gold]:
    """Invert formatter.build_filename. None if the name doesn't fit the
    protocol or dates a form in the future, which can only be a typo."""
    today = today or date.today()
    parts = re.sub(r"\s*\(\d+\)$", "", stem).split("_", 2)
    if len(parts) != 3 or parts[1] not in VALID_TYPES or not parts[0].strip():
        return None
    matches = [_GROUP.match(g) for g in parts[2].split("_")]
    if not all(matches) or matches[-1].group(3) is None:
        return None
    dates: List[date] = []
    year = None
    # A month group without -YY takes the year of the next group that has one.
    for m in reversed(matches):
        year = int(m.group(3)) + 2000 if m.group(3) else year
        for day in m.group(2).split(","):
            try:
                dates.append(date(year, int(m.group(1)), int(day)))
            except ValueError:
                return None
    if max(dates) > today:
        return None
    return Gold(" ".join(parts[0].split()), parts[1], sorted(set(dates)))


SpellingGroups = Dict[Tuple[bool, str], Set[str]]


def spelling_groups(golds: Iterable[Gold]) -> SpellingGroups:
    """For each labelled name, every close spelling used in the files for the
    same kind of person (employee or client)."""
    by_kind: Dict[bool, Set[str]] = defaultdict(set)
    for g in golds:
        by_kind[g.file_type == "TS"].add(clean_name(g.name).lower())
    return {
        (kind, n): {m for m in names if _name_similarity(n, m) >= SNAP_THRESHOLD}
        for kind, names in by_kind.items()
        for n in names
    }


def wrong_fields(state: Dict, gold: Gold, groups: SpellingGroups) -> Tuple[List[str], bool]:
    """The fields the graph got wrong, and whether the name was only right
    because of another spelling used in the files."""
    read = state.get("extraction")
    if read is None:
        return ["name", "type", "dates"], False
    wrong = []
    got = clean_name(state["roster"]["final_name"]).lower()
    want = clean_name(gold.name).lower()
    variant = got != want and got in groups[(gold.file_type == "TS", want)]
    if got != want and not variant:
        wrong.append("name")
    if read["file_type"] != gold.file_type:
        wrong.append("type")
    if _to_dates(read["dates"]) != gold.dates:
        wrong.append("dates")
    return wrong, variant


def _pct(part: int, whole: int) -> str:
    return f" ({part / whole:.1%})" if whole else ""


def report(results: List[Dict], skipped: int) -> None:
    n = len(results)
    wrong = [r for r in results if r["wrong"]]
    right = [r for r in results if not r["wrong"]]
    caught = sum(r["route"] == CAREFUL for r in wrong)
    false_alarms = sum(r["route"] == CAREFUL for r in right)
    missed = len(wrong) - caught
    quick = sum(r["route"] == QUICK for r in results)

    print(f"\nFiles scored: {n}   (skipped, filename not usable as an answer: {skipped})")
    print(f"Reader wrong: {len(wrong)}/{n}{_pct(len(wrong), n)}")
    print("  by field: " + str(dict(Counter(f for r in wrong for f in r["wrong"]))))
    print(f"  names counted right via another spelling in your files: "
          f"{sum(r['variant'] for r in results)}")
    print(f"\nSent to quick review:   {quick}/{n}{_pct(quick, n)}")
    print(f"Wrong labels caught:    {caught}/{len(wrong)}{_pct(caught, len(wrong))}")
    print(f"Missed (wrong + quick): {missed}/{quick}{_pct(missed, quick)} of quick files")
    print(f"False alarms:           {false_alarms}/{len(right)}"
          f"{_pct(false_alarms, len(right))} of correct files")

    print("\nReason             files  actually wrong")
    counts = Counter(x for r in results for x in r["reasons"])
    for reason, total in counts.most_common():
        hits = sum(reason in r["reasons"] and bool(r["wrong"]) for r in results)
        print(f"  {reason:17}{total:5}  {hits:5} ({hits / total:.0%})")

    usage = [s["summary"] for r in results for s in r["steps"] if "input_tokens" in s["summary"]]
    cost = cost_usd(sum(u["input_tokens"] for u in usage),
                    sum(u["output_tokens"] for u in usage))
    print(f"\nModel calls: {len(usage)}   Cost: ${cost:.4f}   Per file: ${cost / n:.5f}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", nargs="+")
    parser.add_argument("--limit", type=int, default=0, help="random sample size (0 = all)")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    pdfs = sorted(p for f in args.folders for p in Path(f).glob("*.pdf"))
    golds = {p: parse_gold(p.stem) for p in pdfs}
    usable = [p for p in pdfs if golds[p]]
    groups = spelling_groups(golds[p] for p in usable)
    if args.limit:
        usable = random.Random(args.seed).sample(usable, min(args.limit, len(usable)))

    settings = load_settings()
    graph = build_graph()
    trace = TraceLog(redact=True)

    def one(pdf: Path) -> Dict:
        state = label_pdf(graph, str(pdf), settings)
        wrong, variant = wrong_fields(state, golds[pdf], groups)
        trace.write(state, wrong_fields=wrong)
        return {"route": state["route"], "reasons": state["reasons"],
                "steps": state["steps"], "wrong": wrong, "variant": variant}

    with ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(one, usable))
    report(results, len(pdfs) - sum(1 for p in pdfs if golds[p]))
    print(f"Trace (no names): {trace.path}")


if __name__ == "__main__":
    main()
