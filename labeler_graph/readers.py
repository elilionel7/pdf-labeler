"""
The two model calls in the graph: the extractor and the blind verifier.

Prompts, settings and rosters come from the desktop app's ai_reader.py so the
two versions can't drift apart. Nothing here writes to the app's files.
"""

from __future__ import annotations

import base64
import sys
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

import anthropic
from pydantic import BaseModel

# The app's modules live one folder up.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ai_reader import (  # noqa: E402
    SYSTEM_PROMPT,
    build_prompt,
    load_known_clients,
    load_known_names,
    parse_year_range,
)

# The verifier gets its own prompt with no roster or date hints, and never
# sees the extractor's answer: a verifier that sees either tends to agree with
# it. Its dates are read row by row, without the extractor's "prefer the lower
# digit" rule, so the two reads don't share the same blind spot.


class FormRead(BaseModel):
    file_type: Optional[Literal["PCS", "IHR", "Trans", "TS", "E&D"]]
    full_name: Optional[str]
    dates: List[str]


class DateRow(BaseModel):
    written: str
    date: str
    unsure: bool


class VerifierRead(BaseModel):
    file_type: Optional[Literal["PCS", "IHR", "Trans", "TS", "E&D"]]
    full_name: Optional[str]
    date_rows: List[DateRow]


VERIFIER_PROMPT = """\
This PDF is a scanned home-care form. Read it yourself, from scratch.

file_type: decide from the printed title or header only.
  "PCS Activity Sheet" / "PCS Notes" / "Personal Care Services" -> "PCS"
  "In-Home Respite" / "Respite Care" -> "IHR"
  "Transportation" / "Trip Log" / "Mileage Log" -> "Trans"
  "Employee Bi-Weekly Time Entry" / "Timesheet" / "Payroll" -> "TS"
  Any header containing "E&D Waiver" -> "E&D"
  Service words written inside date rows or notes are not the form type.

full_name: for PCS, IHR, Trans and E&D forms, the "Client Name:" (or
"Patient Name:") field. For TS forms, the "Employee Name:" field, never a
client field. Copy the letters you see. Use null only if the field is blank.

date_rows: go down the form one row at a time, top to bottom, and add an entry
for every row that has a date written in it. Skip blank rows.
  written: the date exactly as it appears, e.g. "2/3/26" or "2-13-26"
  date: the same date as YYYY-MM-DD, with two-digit years as 20YY
  unsure: true if any digit could reasonably be read as a different digit
Read each digit on its own. Don't change a date to fit the rows around it.
"""


class ReadFailed(RuntimeError):
    """The model answered, but not with a usable form read."""


def extractor_prompt(settings: Dict[str, Any]) -> str:
    return build_prompt(
        load_known_names(),
        load_known_clients(),
        parse_year_range(settings.get("expected_years", "")),
        # The months hint is left off: it's rarely set and goes stale.
    )


# USD per million tokens for claude-haiku-5-5, used for the cost lines.
INPUT_PRICE = 0.10
OUTPUT_PRICE = 0.50


def cost_usd(input_tokens: int, output_tokens: int) -> float:
    return (input_tokens * INPUT_PRICE + output_tokens * OUTPUT_PRICE) / 1_000_000


def _ask(pdf_path: str, prompt: str, settings: Dict[str, Any], schema: type) -> Any:
    # Bytes stay in this call on purpose: they never enter graph state.
    pdf_b64 = base64.standard_b64encode(Path(pdf_path).read_bytes()).decode("ascii")
    client = anthropic.Anthropic(api_key=settings["claude_api_key"])
    resp = client.messages.parse(
        model=settings["claude_model"],
        system=SYSTEM_PROMPT,
        max_tokens=3000,
        output_config={"effort": "low"},
        output_format=schema,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": pdf_b64,
                        },
                    },
                    {"type": "text", "text": prompt},
                ],
            }
        ],
    )
    if resp.stop_reason != "end_turn" or resp.parsed_output is None:
        raise ReadFailed(f"stop_reason={resp.stop_reason}")
    return resp


def _fields(resp: Any, dates: List[str]) -> Dict[str, Any]:
    return {
        "file_type": resp.parsed_output.file_type or "",
        "full_name": " ".join((resp.parsed_output.full_name or "").split()),
        "dates": dates,
        "model": resp.model,
        "input_tokens": resp.usage.input_tokens,
        "output_tokens": resp.usage.output_tokens,
    }


def read_form(pdf_path: str, prompt: str, settings: Dict[str, Any]) -> Dict[str, Any]:
    """The extractor's read. Returns the fields plus token usage for the trace."""
    resp = _ask(pdf_path, prompt, settings, FormRead)
    return _fields(resp, resp.parsed_output.dates)


def verify_form(pdf_path: str, settings: Dict[str, Any]) -> Dict[str, Any]:
    """The verifier's read: blind, with dates listed row by row."""
    resp = _ask(pdf_path, VERIFIER_PROMPT, settings, VerifierRead)
    rows = resp.parsed_output.date_rows
    out = _fields(resp, [r.date for r in rows])
    out["unsure_dates"] = sum(r.unsure for r in rows)
    out["written_dates"] = [r.written for r in rows]
    return out
