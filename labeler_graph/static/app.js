"use strict";

const TOKEN = document.querySelector('meta[name="token"]').content;
const $ = (id) => document.getElementById(id);

const REASONS = {
  dates_mismatch: "The two reads found different dates",
  dates_unsure: "Some dates were hard to read",
  name_mismatch: "The two reads found different names",
  type_mismatch: "The two reads found different form types",
  not_on_roster: "The name isn't on your list",
  ambiguous_roster: "The name is close to two people on your list",
  missing_name: "No name was found",
  missing_type: "No form type was found",
  missing_dates: "No dates were found",
  extract_failed: "The first read failed — fill in everything",
  verify_failed: "The second read failed — check everything",
};
const GROUPS = [
  ["careful", "Careful look"],
  ["quick", "Looks right"],
  ["reading", "Reading…"],
  ["error", "Couldn't read"],
  ["renamed", "Saved"],
];

let items = [];
let current = null;
let pollTimer = null;

async function api(path, options = {}) {
  const resp = await fetch(path, {
    ...options,
    headers: { "X-Labeler-Token": TOKEN, "Content-Type": "application/json" },
  });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(body.error || `Request failed (${resp.status})`);
  return body;
}

function groupOf(item) {
  if (item.status === "ready") return item.route;
  if (item.status === "waiting") return "reading";
  return item.status;
}

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

function renderList() {
  const list = $("list");
  list.replaceChildren();
  for (const [key, title] of GROUPS) {
    const rows = items.filter((i) => groupOf(i) === key);
    if (!rows.length) continue;
    list.append(el("h3", "", `${title} · ${rows.length}`));
    for (const item of rows) {
      const row = el("button", `row ${item.route} ${item.status}`);
      row.type = "button";
      if (current && current.id === item.id) row.classList.add("selected");
      row.append(el("span", "name", item.status === "renamed" ? item.file : (item.suggested || item.file)));
      const sub = item.status === "error" ? item.error
        : item.reasons.length ? item.reasons.map((r) => REASONS[r] || r).join(" · ")
        : item.status === "ready" ? "Both reads agree" : item.file;
      row.append(el("span", "sub", sub));
      row.addEventListener("click", () => open(item.id));
      list.append(row);
    }
  }
  const ready = items.filter((i) => i.status === "ready").length;
  const reading = items.filter((i) => i.status === "reading" || i.status === "waiting").length;
  const saved = items.filter((i) => i.status === "renamed").length;
  $("counts").textContent = items.length
    ? `${ready} to review · ${saved} saved` + (reading ? ` · ${reading} reading` : "")
    : "";
}

async function refresh() {
  items = await api("/api/items");
  renderList();
  const busy = items.some((i) => i.status === "reading" || i.status === "waiting");
  clearTimeout(pollTimer);
  if (busy) pollTimer = setTimeout(refresh, 1500);
}

function fieldValues() {
  return { name: $("f-name").value, type: $("f-type").value, dates: $("f-dates").value };
}

let previewTimer = null;
function updatePreview() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(async () => {
    const { filename } = await api("/api/preview", { method: "POST", body: JSON.stringify(fieldValues()) });
    $("new-name").textContent = filename || "— fill in name, type and at least one date";
    updateListNote();
  }, 150);
}

// The "Add to your list" box: shown when the name isn't on the list for this
// form type. A close spelling of an entry isn't offered (it would make a
// near-duplicate the reader can't tell apart).
let listChecked = 0;
async function updateListNote() {
  const ask = ++listChecked;
  const { name, type } = fieldValues();
  const s = await api("/api/list-status", { method: "POST", body: JSON.stringify({ name, type }) });
  if (ask !== listChecked) return;  // a newer check is on its way
  const editable = !$("f-name").disabled;
  const offer = editable && s.list && name.trim() && !s.on_list;
  $("list-note").hidden = !offer;
  $("add-to-list-row").hidden = !offer || !!s.close_to;
  $("close-to-text").hidden = !offer || !s.close_to;
  $("add-to-list-text").textContent = `Add “${name.trim()}” to your ${s.list} list`;
  $("close-to-text").textContent = `Not on your list, but close to “${s.close_to}”, so it won't be added.`;
}

function addToListChosen() {
  return !$("list-note").hidden && !$("add-to-list-row").hidden && $("add-to-list").checked;
}

async function open(id) {
  const item = await api(`/api/items/${id}`);
  current = item;
  resetReviewClock();
  $("empty").hidden = true;
  $("review").hidden = false;
  $("pdf").src = `/api/items/${id}/pdf?token=${encodeURIComponent(TOKEN)}`;
  $("file-name").textContent = item.file;
  $("save-error").textContent = "";

  const verdict = $("verdict");
  verdict.replaceChildren();
  verdict.className = item.route;
  if (item.status === "renamed") {
    verdict.className = "saved";
    verdict.textContent = "Saved. To correct it, change anything below and save again: " +
      "the file is renamed, not copied.";
  } else if (item.route === "quick") {
    verdict.textContent = "Both reads agree and the name is on your list.";
  } else if (item.route === "careful") {
    verdict.append(el("strong", "", "Check this one carefully:"));
    const ul = el("ul");
    for (const r of item.reasons) ul.append(el("li", "", REASONS[r] || r));
    for (const e of item.read_errors) ul.append(el("li", "", `Error: ${e}`));
    verdict.append(ul);
  } else {
    verdict.textContent = item.error || "Still reading…";
  }

  const f = item.fields || { name: "", type: "", dates: "" };
  $("f-name").value = f.name;
  $("f-type").value = f.type;
  $("f-dates").value = f.dates;
  $("new-name").textContent = (item.status === "renamed" ? item.file : item.suggested) || "—";
  const editable = item.status === "ready" || item.status === "renamed";
  $("save-label").textContent = item.status === "renamed" ? "Save correction" : "Save & next";
  for (const id of ["f-name", "f-type", "f-dates", "save"]) $(id).disabled = !editable;
  $("add-to-list").checked = true;
  $("list-note").hidden = true;
  updateListNote();

  const body = $("compare").querySelector("tbody");
  body.replaceChildren();
  const v = item.verifier;
  const x = item.extractor || { name: "", type: "", dates: "" };
  for (const [label, key] of [["Name", "name"], ["Type", "type"], ["Dates", "dates"]]) {
    const tr = el("tr");
    tr.append(el("th", "", label), el("td", "", x[key] || "—"));
    const other = v ? v[key] || "—" : "failed";
    const td = el("td", "", other);
    if (v && (x[key] || "").toLowerCase() !== (v[key] || "").toLowerCase()) td.classList.add("diff");
    tr.append(td);
    body.append(tr);
  }
  if (v && v.written.length) {
    const tr = el("tr");
    tr.append(el("th", "", "As written"), el("td", "", ""), el("td", "", v.written.join(", ")));
    body.append(tr);
  }

  const r = item.roster;
  $("roster-note").textContent = !r ? ""
    : r.snapped && r.read_name !== r.final_name
      ? `Read as “${r.read_name}”, matched to “${r.final_name}” on your list (${Math.round(r.score * 100)}%).`
      : r.snapped ? `On your list (${Math.round(r.score * 100)}% match).`
      : r.runner_up ? `Not on your list. Closest: “${r.runner_up}”.` : "";

  $("trace").textContent = JSON.stringify(item.steps, null, 2);
  renderList();
}

// Files you pressed Skip on. They come back only after everything else is done.
const skipped = new Set();

function listOrder() {
  return GROUPS.flatMap(([key]) => items.filter((i) => groupOf(i) === key)).map((i) => i.id);
}

// The next file to review after `afterId`, walking `order` (the list as it was
// when you were on that file, so saving doesn't move your place to the bottom).
function nextId(afterId, order = listOrder()) {
  const byId = new Map(items.map((i) => [i.id, i]));
  for (const id of listOrder()) if (!order.includes(id)) order.push(id);
  const at = order.indexOf(afterId);
  const rotated = [...order.slice(at + 1), ...order.slice(0, Math.max(at, 0))];
  const ready = rotated.filter((id) => id !== afterId && byId.get(id)?.status === "ready");
  return ready.find((id) => !skipped.has(id)) ?? ready[0];
}

// Adding files: paste a path, or use the Mac's own chooser.
function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

function addedMessage(r) {
  const parts = [r.added ? `Added ${plural(r.added, "file")}` : "No new files to add"];
  if (r.skipped_named) parts.push(`skipped ${r.skipped_named} already named`);
  if (r.already_listed) parts.push(`${r.already_listed} already in the list`);
  if (r.not_pdf) parts.push(`${r.not_pdf} not PDFs`);
  return parts.join(" · ");
}

async function addFrom(path, body) {
  const result = await api(path, { method: "POST", body: JSON.stringify(body) });
  if (result.cancelled) return;
  showNote(addedMessage(result));
  await refresh();
}

$("folder-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await addFrom("/api/folder", { folder: $("folder").value, skip_named: $("skip-named").checked });
    $("folder").value = "";
  } catch (err) {
    alert(err.message);
  }
});

for (const [button, kind] of [["pick-folder", "folder"], ["pick-files", "files"]]) {
  $(button).addEventListener("click", async () => {
    $(button).disabled = true;  // the chooser opens as its own window
    try {
      await addFrom("/api/pick", { kind, skip_named: $("skip-named").checked });
    } catch (err) {
      alert(err.message);
    } finally {
      $(button).disabled = false;
    }
  });
}

// Review time: count only time you're working on the open file. The clock
// pauses after IDLE_SECONDS with no mouse, keys or scrolling, and while the
// tab is hidden. Clicking into the PDF counts as activity.
const IDLE_SECONDS = 90;
let lastActive = Date.now();
let lastTick = Date.now();
let activeMs = 0;

function markActive() {
  lastActive = Date.now();
}
for (const ev of ["mousemove", "mousedown", "keydown", "wheel", "scroll", "touchstart", "input"]) {
  document.addEventListener(ev, markActive, { passive: true, capture: true });
}
window.addEventListener("blur", () => {
  // Focus moving into the PDF preview is reading, not leaving.
  if (document.activeElement === $("pdf")) markActive();
});
setInterval(() => {
  const now = Date.now();
  const idle = document.hidden || now - lastActive > IDLE_SECONDS * 1000;
  if (!idle && current) activeMs += now - lastTick;
  lastTick = now;
  $("timer-state").hidden = !(idle && current);
}, 1000);

function resetReviewClock() {
  activeMs = 0;
  lastTick = Date.now();
  markActive();
}

$("label-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!current) return;
  $("save").disabled = true;
  try {
    const done = current.id;
    const order = listOrder();
    const saved = await api(`/api/items/${done}/save`, {
      method: "POST",
      body: JSON.stringify({
        ...fieldValues(),
        active_seconds: Math.round(activeMs / 100) / 10,
        add_to_list: addToListChosen(),
      }),
    });
    skipped.delete(done);
    showUndo(done, saved.file + (saved.added_to_list
      ? ` · added ${fieldValues().name.trim()} to your ${saved.added_to_list} list` : ""));
    await refresh();
    const next = nextId(done, order);
    if (next) await open(next); else await open(done);
  } catch (err) {
    $("save-error").textContent = err.message;
    $("save").disabled = false;
  }
});

$("skip").addEventListener("click", () => {
  if (!current) return;
  skipped.add(current.id);
  const next = nextId(current.id);
  if (next) open(next);
});

for (const id of ["f-name", "f-type", "f-dates"]) $(id).addEventListener("input", updatePreview);

// Undo: offered for UNDO_SECONDS after each save. It puts the old filename
// back and reopens the file. Later corrections happen from the Saved group.
const UNDO_SECONDS = 10;
let undoFor = null;
let undoTimer = null;

function showUndo(id, file) {
  undoFor = id;
  $("toast-text").textContent = `Saved as ${file}`;
  $("undo").hidden = false;
  $("toast").hidden = false;
  clearTimeout(undoTimer);
  undoTimer = setTimeout(hideUndo, UNDO_SECONDS * 1000);
}

// A short message in the same bar, with nothing to undo.
function showNote(text) {
  undoFor = null;
  $("toast-text").textContent = text;
  $("undo").hidden = true;
  $("toast").hidden = false;
  clearTimeout(undoTimer);
  undoTimer = setTimeout(hideUndo, 5000);
}

function hideUndo() {
  undoFor = null;
  $("toast").hidden = true;
}

async function undoLastSave() {
  const id = undoFor;
  if (!id) return;
  hideUndo();
  try {
    await api(`/api/items/${id}/undo`, { method: "POST" });
    await refresh();
    await open(id);
  } catch (err) {
    alert(err.message);
  }
}

$("undo").addEventListener("click", undoLastSave);

document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") $("label-form").requestSubmit();
  // ⌘Z undoes the save, except while typing in a field (there it undoes typing).
  const typing = ["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement?.tagName);
  if ((e.metaKey || e.ctrlKey) && !e.shiftKey && e.key.toLowerCase() === "z" && undoFor && !typing) {
    e.preventDefault();
    undoLastSave();
  }
});

refresh();
