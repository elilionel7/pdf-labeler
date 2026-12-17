# PDF Labeler: review web app (LangGraph)

A second way to label scanned forms, built next to the desktop app instead of
replacing it. Each PDF is read **twice**, independently, and the two reads are
compared. Files where they agree go to **Looks right**; anything else goes to
**Careful look**, with the reasons spelled out.

It shares the desktop app's settings, API key and name lists
(`~/.pdf-labeler/`) but never changes the desktop app's files or its `.venv`.

## How a file is decided

```
START ─┬─> extractor ──> roster checker ──┐
       └─> verifier ──────────────────────┴─> decide ──> END
```

| Step | What it does |
| ---- | ------------ |
| **extractor** | Claude reads the form with your name lists and year hint (the desktop app's prompt). |
| **verifier** | Claude reads the same form again **blind**: no name lists, no hints, and it never sees the first answer. Dates are listed row by row, each marked "unsure" if a digit could be read another way. |
| **roster checker** | Matches the first read to your name list (plain code, same rule as the desktop app) and keeps the evidence: what was read, the match score, the next-closest name. |
| **decide** | Plain code. Sends the file to *Careful look* if the reads disagree on name, type or dates, a date was unsure, the name isn't on your list, it's close to two people on your list, or a read failed. |

Every step is written to a trace log, one line per file.

## Run it

```bash
cd labeler_graph
./start.sh
```

The first run builds a separate `.venv` (needs Python 3.10+). The browser then
opens `http://127.0.0.1:8765`.

1. Paste a folder or PDF path (e.g. `~/Desktop/scans`) and press **Add**, or
   use **Choose folder…** / **Choose files…** (pick several PDFs at once).
   With **Skip files already named** ticked, files already called
   `Name_TYPE_dates.pdf` are left out, so a half-done folder picks up where
   you stopped.
2. Work through **Careful look** first. The table shows both reads side by side
   with the differences highlighted.
3. Fix anything wrong and press **Save & next** (⌘↵). Nothing is renamed until
   you save, and an existing name gets ` (2)` added, like the desktop app.
4. Saved the wrong thing? Press **Undo** (or ⌘Z) in the bar that shows for 10
   seconds after each save: the old filename comes back. Later, open the file
   under **Saved**, fix it and press **Save correction**: the same file is
   renamed, never copied, and the stats count it once.

Review time counts only while you're working: the clock pauses after 90
seconds with no mouse, keys or scrolling, or when the tab is hidden ("Review
timer paused" shows at the top). In the stats, no single file counts for more
than 2 minutes, which also tidies up jobs saved before the pause existed.

## Share your results

```bash
.venv/bin/python report.py
```

This prints how many files you reviewed in each lane and how many you had to
fix. It contains **no names, dates or filenames**, so you can paste it as-is.
The key line is how many files you fixed in **Looks right**: those are
mistakes the app missed.

### New names

When the name you save isn't on your list, a ticked box offers to add it:
clients for PCS, IHR, Trans and E&D forms, employees for TS. The next files
with that person then match instead of landing in *Careful look*. A name
that's only a close spelling of someone already listed isn't added (the
reader would match that person anyway). Undo takes an added name back off.
The lists are shared with the desktop app.

## Stats page

Every label job you save is kept in `~/.pdf-labeler/graph-reviews.jsonl`, so
the stats page always shows all jobs so far: files per job, missed and caught
mistakes, review time, why files were flagged, and the running model cost.

- **On this computer:** click **Stats** in the app, or open
  `http://127.0.0.1:8765/stats`. It's always up to date.
- **On the web (Vercel):** after a label job, run `./publish_stats.sh`. It
  rebuilds `site/metrics.json`, commits that one file (a backup of the history)
  and deploys the `site/` folder. It holds counts and cost only.

The review app itself is not on Vercel: it needs your PDFs and your API key,
so it stays on your computer.

## Score it against labelled files

```bash
.venv/bin/python evaluate.py ../HPSCANS ../scans --limit 25   # sample
.venv/bin/python evaluate.py ../HPSCANS ../scans              # everything (~$1)
```

It uses folders whose filenames are already correct, and prints totals only.

## Privacy

- **Local only:** the server listens only on this computer and needs a
  per-session token, so other sites in your browser can't use it. Each
  teammate runs their own copy with their own API key.
- **No data stored by the graph:** forms go to Claude and nowhere else.
- **What gets stored:**

| File in `~/.pdf-labeler/` | Contains names? |
| ------------------------- | --------------- |
| `traces/*-full.jsonl` (web app, `run.py`) | Yes. Owner-only permissions |
| `traces/*-redacted.jsonl` (`evaluate.py`) | No |
| `graph-reviews.jsonl` (what `report.py` reads) | No |

## Files

| File | Purpose |
| ---- | ------- |
| `graph.py` | The LangGraph graph and its four steps |
| `readers.py` | The two Claude calls and their prompts |
| `tracelog.py` | Trace log, full or redacted |
| `web.py`, `templates/`, `static/` | The review web app |
| `report.py` | Review log and the shareable summary |
| `evaluate.py` | Scoring against labelled folders |
| `run.py` | Command-line run: prints suggestions, never renames |
| `test_graph.py`, `test_web.py` | Offline tests (no API calls) |
