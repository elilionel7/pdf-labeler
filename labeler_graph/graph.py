"""
The labelling graph:

    START -> extractor -> roster_checker --\
          \-> verifier ---------------------+-> decide -> END

The extractor and verifier are model calls and run at the same time. The
roster check and the final decision are plain code, so the same reads always
give the same route.

Every node appends one step to state["steps"]. A step has a `summary` that is
safe to keep (timings, scores, booleans) and a `detail` holding names and
dates, so tracelog.py can drop the detail without knowing each node's fields.

The graph is compiled without a checkpointer: state lives only for the run.
"""

from __future__ import annotations

import operator
import time
from typing import Annotated, Any, Dict, List, Optional, TypedDict

from readers import extractor_prompt, read_form, verify_form

from ai_reader import SNAP_THRESHOLD, _name_similarity, _to_dates, roster_for_type
from formatter import build_filename, clean_name
from langgraph.graph import END, START, StateGraph

# Two roster entries this close are too near to trust the top one blindly.
AMBIGUOUS_MARGIN = 0.05

# Send a file to careful review when the verifier marks this many dates as
# unsure. On the labelled folders (910 files), 1 kept 18 wrong files in quick
# review but flagged most correct ones too; 3 doubled the quick lane and let
# 52 wrong files through. Raise it to trade safety for speed.
UNSURE_DATES_LIMIT = 1

QUICK = "quick"
CAREFUL = "careful"


class LabelState(TypedDict, total=False):
    pdf_path: str
    settings: Dict[str, Any]
    extraction: Optional[Dict[str, Any]]
    roster: Optional[Dict[str, Any]]
    verification: Optional[Dict[str, Any]]
    route: str
    reasons: List[str]
    suggested_name: str
    steps: Annotated[List[Dict[str, Any]], operator.add]


def _step(node: str, started: float, summary: Dict[str, Any],
          detail: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    summary = {"ms": round((time.monotonic() - started) * 1000), **summary}
    return {"node": node, "summary": summary, "detail": detail or {}}


def _read_step(node: str, started: float, read: Dict[str, Any]) -> Dict[str, Any]:
    summary = {
        "model": read["model"],
        "input_tokens": read["input_tokens"],
        "output_tokens": read["output_tokens"],
        "file_type": read["file_type"],
        "date_count": len(read["dates"]),
    }
    detail = {"full_name": read["full_name"], "dates": read["dates"]}
    if "unsure_dates" in read:
        summary["unsure_dates"] = read["unsure_dates"]
        detail["written_dates"] = read["written_dates"]
    return _step(node, started, summary, detail)


def _failed_step(node: str, started: float, exc: Exception) -> Dict[str, Any]:
    return _step(node, started, {"error": type(exc).__name__}, {"error": str(exc)})


def roster_match(name: str, ftype: str, roster: List[str]) -> Dict[str, Any]:
    """Like ai_reader.snap_to_roster, but keeps the evidence it throws away."""
    scored = sorted(
        ((_name_similarity(name.lower(), " ".join(e.split()).lower()), " ".join(e.split()))
         for e in roster),
        reverse=True,
    )
    best_score, best = scored[0] if scored else (0.0, "")
    runner_score, runner = scored[1] if len(scored) > 1 else (0.0, "")
    snapped = bool(name) and best_score >= SNAP_THRESHOLD
    return {
        "read_name": name,
        "final_name": best if snapped else name,
        "snapped": snapped,
        "changed": snapped and best != name,
        "score": round(best_score, 3),
        "runner_up": runner,
        "runner_up_score": round(runner_score, 3),
        "ambiguous": snapped and best_score - runner_score < AMBIGUOUS_MARGIN,
        "roster_size": len(roster),
    }


def extractor(state: LabelState) -> Dict[str, Any]:
    started = time.monotonic()
    try:
        read = read_form(state["pdf_path"], extractor_prompt(state["settings"]),
                         state["settings"])
    except Exception as exc:  # any failure becomes a flagged file, not a dead batch
        return {"extraction": None, "steps": [_failed_step("extractor", started, exc)]}
    return {"extraction": read, "steps": [_read_step("extractor", started, read)]}


def roster_checker(state: LabelState) -> Dict[str, Any]:
    started = time.monotonic()
    read = state.get("extraction")
    if read is None:
        return {"roster": None, "steps": [_step("roster_checker", started, {"skipped": True})]}
    match = roster_match(read["full_name"], read["file_type"],
                         roster_for_type(read["file_type"]))
    summary = {k: match[k] for k in ("snapped", "changed", "score", "runner_up_score",
                                     "ambiguous", "roster_size")}
    detail = {k: match[k] for k in ("read_name", "final_name", "runner_up")}
    return {"roster": match, "steps": [_step("roster_checker", started, summary, detail)]}


def verifier(state: LabelState) -> Dict[str, Any]:
    started = time.monotonic()
    try:
        read = verify_form(state["pdf_path"], state["settings"])
    except Exception as exc:
        return {"verification": None, "steps": [_failed_step("verifier", started, exc)]}
    return {"verification": read, "steps": [_read_step("verifier", started, read)]}


def _names_agree(final: Dict[str, Any], second_read: str, ftype: str) -> bool:
    other = roster_match(second_read, ftype, roster_for_type(ftype))
    if final["snapped"] and other["snapped"]:
        return final["final_name"].lower() == other["final_name"].lower()
    return _name_similarity(final["final_name"].lower(),
                            other["final_name"].lower()) >= SNAP_THRESHOLD


def decide(state: LabelState) -> Dict[str, Any]:
    started = time.monotonic()
    read = state.get("extraction")
    if read is None:
        return {
            "route": CAREFUL,
            "reasons": ["extract_failed"],
            "suggested_name": "",
            "steps": [_step("decide", started, {"route": CAREFUL,
                                                "reasons": ["extract_failed"]})],
        }

    match = state["roster"]
    dates = _to_dates(read["dates"])
    reasons: List[str] = []
    if not read["file_type"]:
        reasons.append("missing_type")
    if not match["final_name"]:
        reasons.append("missing_name")
    if not dates:
        reasons.append("missing_dates")
    if match["final_name"] and not match["snapped"]:
        reasons.append("not_on_roster")
    if match["ambiguous"]:
        reasons.append("ambiguous_roster")

    second = state.get("verification")
    if second is None:
        reasons.append("verify_failed")
    else:
        if read["file_type"] != second["file_type"]:
            reasons.append("type_mismatch")
        if not _names_agree(match, second["full_name"], read["file_type"]):
            reasons.append("name_mismatch")
        if dates != _to_dates(second["dates"]):
            reasons.append("dates_mismatch")
        if second.get("unsure_dates", 0) >= UNSURE_DATES_LIMIT:
            reasons.append("dates_unsure")

    try:
        suggested = build_filename(clean_name(match["final_name"]), read["file_type"], dates)
    except ValueError:
        suggested = ""
    route = CAREFUL if reasons else QUICK
    return {
        "route": route,
        "reasons": reasons,
        "suggested_name": suggested,
        "steps": [_step("decide", started, {"route": route, "reasons": reasons},
                        {"suggested_name": suggested})],
    }


def build_graph() -> Any:
    g = StateGraph(LabelState)
    g.add_node("extractor", extractor)
    g.add_node("roster_checker", roster_checker)
    g.add_node("verifier", verifier)
    g.add_node("decide", decide)
    g.add_edge(START, "extractor")
    g.add_edge(START, "verifier")
    g.add_edge("extractor", "roster_checker")
    g.add_edge(["roster_checker", "verifier"], "decide")
    g.add_edge("decide", END)
    return g.compile()


def label_pdf(graph: Any, pdf_path: str, settings: Dict[str, Any]) -> LabelState:
    return graph.invoke({"pdf_path": pdf_path, "settings": settings, "steps": []})
