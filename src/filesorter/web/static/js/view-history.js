// History view (T22). All server/file-derived text is inserted with textContent only.
import { get, post, pollJob, jobFailed, toast } from "./api.js";
import { emptyState, skeletonRows, skeletonBlock, confirmDialog } from "./ui.js";

// ---------- pure helpers (unit-tested under node) ----------

const UNDOABLE_OPS = new Set(["move", "quarantine"]);

export function normalizeList(data) {
  if (Array.isArray(data)) return data;
  if (data && typeof data === "object") {
    for (const k of ["items", "rows", "results", "batches", "entries", "journal"]) {
      if (Array.isArray(data[k])) return data[k];
    }
  }
  return [];
}

// Journal rows of a batch detail response: batch.journal | rows | entries | items.
export function journalRows(batch) {
  if (!batch || typeof batch !== "object") return [];
  for (const k of ["journal", "rows", "entries", "items"]) {
    if (Array.isArray(batch[k])) return batch[k];
  }
  return [];
}

// Undo is offered only for committed, reversible move/quarantine rows (never purge/mkdir/rmdir,
// never rows already undone, rolled back or failed).
export function canUndoRow(row) {
  if (!row) return false;
  return row.state === "committed" && Boolean(Number(row.reversible))
    && UNDOABLE_OPS.has(String(row.op));
}

// A whole batch can be undone if it is an execute batch that finished (completed/partial)
// and has at least one undoable row.
export function canUndoBatch(batch, rows) {
  if (!batch || batch.kind !== "execute") return false;
  if (batch.status !== "completed" && batch.status !== "partial") return false;
  return (rows || []).some(canUndoRow);
}

// Attention rows: failed with an error that starts with "needs_attention".
export function isAttention(row) {
  return Boolean(row) && row.state === "failed" && typeof row.error === "string"
    && row.error.startsWith("needs_attention");
}

export function attentionRows(list) {
  return normalizeList(list).filter(isAttention);
}

export function countByState(rows) {
  const out = {};
  for (const r of rows || []) {
    const s = String((r && r.state) || "unknown");
    out[s] = (out[s] || 0) + 1;
  }
  return out;
}

export function summarizeStates(rows) {
  const c = countByState(rows);
  return Object.keys(c).sort().map((k) => c[k] + " " + k).join(", ");
}

export function formatBytes(n) {
  const v = Number(n);
  if (!Number.isFinite(v) || v < 0) return "";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let x = v;
  let i = 0;
  while (x >= 1024 && i < units.length - 1) { x /= 1024; i++; }
  return (i === 0 ? String(x) : x.toFixed(1)) + " " + units[i];
}

// Age/date summary of a scan (server text), "" when the scan has no active age filter.
export function scanAgeSummary(scan) {
  try {
    const f = scan && scan.age_filter;
    if (!f || typeof f !== "object" || f.mode !== "on") return "";
    return typeof f.summary === "string" ? f.summary : "";
  } catch (e) {
    return "";
  }
}

// ---------- DOM helpers ----------

function el(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined && text !== null) e.textContent = String(text);
  if (cls) e.className = cls;
  return e;
}

function cell(text, cls, label) {
  const td = el("td", text, cls);
  if (label) td.setAttribute("data-label", label);
  return td;
}

function button(label, handler, cls) {
  const b = el("button", label);
  b.type = "button";
  if (cls) b.className = cls;
  b.addEventListener("click", handler);
  return b;
}

// Fixed vocabularies: only these values ever reach class names / data attributes.
const BATCH_STATUSES = new Set(["completed", "partial", "failed", "running"]);
const ENTRY_STATE_TONE = {
  committed: "ok", failed: "danger", rolled_back: "warn", undone: "neutral", pending: "neutral",
};
const KIND_TONE = { execute: "info", undo: "neutral", purge: "danger", restore: "ok" };

function badge(text, tone) {
  return el("span", text, "badge badge-" + tone);
}

function batchStatusPill(status) {
  const s = BATCH_STATUSES.has(status) ? status : "unknown";
  const p = el("span", status === undefined || status === null ? "unknown" : status, "status-pill");
  if (s !== "unknown") p.setAttribute("data-status", s);
  return p;
}

// ---------- view ----------

export async function render(root) {
  let busy = false;
  const detailCache = new Map(); // batch id -> journal rows
  const expanded = new Set();
  const scanCache = new Map(); // scan id -> Promise of the scan (existing GET /api/scans/{id})

  const h = el("h2", "History", "page-title");
  const sub = el("p", "Every action is journaled and can be undone.", "page-subtitle muted");
  const titleBox = el("div");
  titleBox.append(h, sub);
  const pageActions = el("div", null, "page-actions");
  pageActions.appendChild(button("Refresh", () => loadAll(), "ghost"));
  const header = el("div", null, "page-header");
  header.append(titleBox, pageActions);

  const status = el("div");
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");

  const attnBox = el("div", null, "qh-attention");
  const batchCard = el("section", null, "card");
  root.replaceChildren(header, status, attnBox, batchCard);

  function setStatus(msg, kind) {
    status.replaceChildren();
    if (msg) status.appendChild(el("p", msg, "msg" + (kind ? " " + kind : "")));
  }

  async function runJob(startPromise, label) {
    if (busy) return;
    busy = true;
    try {
      const started = await startPromise;
      const jobId = started && (started.job_id || started.id);
      if (!jobId) throw new Error("Server did not return a job id.");
      setStatus(label + " running...");
      const job = await pollJob(jobId, (j) => {
        const p = j && j.progress;
        if (p && p.total) setStatus(label + ": " + p.done + " / " + p.total);
      });
      if (jobFailed(job)) {
        setStatus(label + " failed: " + (job.error || "unknown error"), "err");
        toast(label + " failed", "err");
      } else {
        setStatus(label + " finished.", "ok");
      }
    } catch (e) {
      setStatus(label + " failed: " + e.message, "err");
    } finally {
      busy = false;
    }
    detailCache.clear();
    await loadAll(true);
  }

  async function undoBatch(b) {
    const ok = await confirmDialog({
      title: "Undo batch " + b.id + "?",
      body: "Every reversible committed entry will be moved "
        + "back to its original location. Entries that were modified since, or whose original path "
        + "is occupied, are skipped and reported.",
      okText: "Undo batch",
      tone: "warn",
    });
    if (!ok) return;
    runJob(post("/api/batches/" + encodeURIComponent(b.id) + "/undo", undefined, { quiet: true }),
      "Undo batch " + b.id);
  }

  async function undoEntry(r) {
    const ok = await confirmDialog({
      title: "Undo journal entry " + r.id + "?",
      body: "Undo journal entry " + r.id + "?",
      okText: "Undo entry",
      tone: "warn",
    });
    if (!ok) return;
    runJob(post("/api/journal/" + encodeURIComponent(r.id) + "/undo", undefined, { quiet: true }),
      "Undo entry " + r.id);
  }

  function journalTable(rows) {
    const table = el("table", null, "table-dense table-cards");
    const hr = el("tr");
    for (const [t, c] of [["#", "num"], ["Op"], ["From"], ["To"], ["Size", "num"], ["State"],
      ["Error"], ["Reversible"], ["Action"]]) {
      hr.appendChild(el("th", t, c));
    }
    const thead = el("thead");
    thead.appendChild(hr);
    const tbody = el("tbody");
    for (const r of rows) {
      const tr = el("tr");
      const opTd = cell(null, null, "Op");
      opTd.appendChild(badge(r.op, "neutral"));
      const stTd = cell(null, null, "State");
      stTd.appendChild(badge(r.state, ENTRY_STATE_TONE[r.state] || "neutral"));
      const revTd = cell(null, null, "Reversible");
      const rev = Boolean(Number(r.reversible));
      revTd.appendChild(badge(rev ? "yes" : "no", rev ? "ok" : "neutral"));
      tr.append(
        cell(r.id, "num", "#"), opTd,
        cell(r.src_path, "cell-path", "From"), cell(r.dst_path, "cell-path", "To"),
        cell(formatBytes(r.size), "num", "Size"), stTd,
        cell(r.error || "", r.error ? "qh-error" : null, "Error"), revTd,
      );
      const act = cell(null, null, "Action");
      if (canUndoRow(r)) {
        const b = button("Undo", () => undoEntry(r), "secondary btn-sm");
        b.setAttribute("aria-label", "Undo entry " + r.id);
        b.disabled = busy;
        act.appendChild(b);
      }
      tr.appendChild(act);
      tbody.appendChild(tr);
    }
    table.append(thead, tbody);
    const wrap = el("div", null, "tablewrap");
    if (rows.length === 0) {
      return emptyState({ icon: "inbox", title: "No journal entries", text: "This batch has no recorded entries." });
    }
    wrap.appendChild(table);
    return wrap;
  }

  function drawAttention(list) {
    const rows = attentionRows(list);
    if (rows.length === 0) {
      const ok = el("p", "Nothing needs attention.", "qh-attention-ok");
      attnBox.replaceChildren(ok);
      return;
    }
    const card = el("section", null, "card qh-attention-card");
    const hd = el("div", null, "card-header");
    hd.append(el("h2", "Needs attention", "card-title"), badge(String(rows.length), "warn"));
    const warn = el("p", "These entries could not be safely repaired automatically (for example "
      + "the file on disk no longer matches the recorded hash). Nothing was deleted. Check the "
      + "files manually.", "msg warn");
    warn.setAttribute("role", "alert");
    card.append(hd, warn, journalTable(rows));
    attnBox.replaceChildren(card);
  }

  function drawBatches(batches) {
    const hd = el("div", null, "card-header");
    hd.appendChild(el("h2", "Batches", "card-title"));
    batchCard.replaceChildren(hd);
    if (batches.length === 0) {
      batchCard.appendChild(emptyState({
        icon: "clock", title: "No batches yet",
        text: "Executed batches appear here with a full journal.",
      }));
      return;
    }
    const list = el("div", null, "qh-timeline");
    batchCard.appendChild(list);
    for (const b of batches) {
      const det = el("details", null, "qh-batch");
      if (BATCH_STATUSES.has(b.status)) det.setAttribute("data-status", b.status);
      const sum = el("summary", null, "qh-batch-summary");
      sum.appendChild(el("span", null, "qh-dot"));
      const main = el("span", null, "qh-batch-main");
      main.appendChild(el("strong", "Batch #" + b.id, "qh-batch-id"));
      main.appendChild(el("span", String(b.kind), "badge badge-" + (KIND_TONE[b.kind] || "neutral")));
      main.appendChild(batchStatusPill(b.status));
      const times = el("span", "created " + b.created_at
        + (b.finished_at ? ", finished " + b.finished_at : ""), "qh-times muted");
      main.appendChild(times);
      if (b.undo_of_batch_id) main.appendChild(el("span", "undo of #" + b.undo_of_batch_id, "muted"));
      sum.appendChild(main);
      if (b.kind === "execute" && (b.status === "completed" || b.status === "partial")) {
        const ub = button("Undo batch", (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          undoBatch(b);
        }, "secondary btn-sm");
        ub.setAttribute("aria-label", "Undo batch " + b.id);
        ub.disabled = busy;
        sum.appendChild(ub);
      }
      const holder = el("div", null, "qh-batch-body");
      const filterNote = el("p", null, "qh-scan-filter muted");
      filterNote.hidden = true;
      det.append(sum, filterNote, holder);
      list.appendChild(det);

      let loaded = false;
      let loading = false;
      // The scan's age/date summary, fetched once per scan and cached; failures are silent.
      async function showScanFilter() {
        if (b.scan_id === undefined || b.scan_id === null) return;
        if (!scanCache.has(b.scan_id)) {
          scanCache.set(b.scan_id, get("/api/scans/" + encodeURIComponent(b.scan_id), { quiet: true }).catch(() => null));
        }
        const text = scanAgeSummary(await scanCache.get(b.scan_id));
        if (text) {
          filterNote.textContent = "Scan #" + b.scan_id + " filter: " + text;
          filterNote.hidden = false;
        }
      }
      async function ensureLoaded() {
        if (loaded || loading) return;
        loading = true;
        holder.replaceChildren(skeletonBlock(3));
        showScanFilter();
        try {
          let rows = detailCache.get(b.id);
          if (!rows) {
            const detail = await get("/api/batches/" + encodeURIComponent(b.id));
            rows = journalRows(detail);
            detailCache.set(b.id, rows);
          }
          holder.replaceChildren(journalTable(rows));
          loaded = true;
        } catch (e) {
          holder.replaceChildren(el("p", "Could not load entries: " + e.message, "msg err"));
        } finally {
          loading = false;
        }
      }
      det.addEventListener("toggle", () => {
        if (det.open) {
          expanded.add(b.id);
          ensureLoaded();
        } else {
          expanded.delete(b.id);
        }
      });
      if (expanded.has(b.id)) {
        // Re-open after a refresh (the toggle event then finds the entries already loading).
        det.open = true;
        ensureLoaded();
      }
    }
  }

  async function loadAll(keepStatus) {
    if (!keepStatus) setStatus("Loading...");
    try {
      const [batches, attention] = await Promise.all([
        get("/api/batches"),
        get("/api/attention"),
      ]);
      drawAttention(attention);
      drawBatches(normalizeList(batches));
      if (!keepStatus) setStatus("");
    } catch (e) {
      setStatus("Could not load history: " + e.message, "err");
    }
  }

  batchCard.appendChild(skeletonBlock(4));
  await loadAll();
}
