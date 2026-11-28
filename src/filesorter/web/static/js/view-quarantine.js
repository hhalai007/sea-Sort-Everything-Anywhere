// Quarantine view (T22). All server/file-derived text is inserted with textContent only.
import { get, post, pollJob, jobFailed, toast } from "./api.js";
import { emptyState, skeletonRows } from "./ui.js";

// ---------- pure helpers (unit-tested under node) ----------

export const STATES = ["active", "restored", "purged"];

// Accepts a bare array or a wrapper object ({items|rows|results|quarantine: [...]}).
export function normalizeList(data) {
  if (Array.isArray(data)) return data;
  if (data && typeof data === "object") {
    for (const k of ["items", "rows", "results", "quarantine", "entries"]) {
      if (Array.isArray(data[k])) return data[k];
    }
  }
  return [];
}

export function purgePhrase(n) {
  return "PURGE " + Number(n) + " FILES";
}

// Exact, case-sensitive, no trimming: the server requires the exact phrase.
export function phraseMatches(typed, n) {
  return Number(n) > 0 && typeof typed === "string" && typed === purgePhrase(n);
}

export function rowState(row) {
  if (row && row.purged_at) return "purged";
  if (row && row.restored_at) return "restored";
  return "active";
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

export function shortHash(h) {
  return typeof h === "string" && h ? h.slice(0, 12) : "";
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

const EMPTY_TEXT = {
  active: ["Quarantine is empty",
    "Files you mark for deletion land here and can be restored until purged."],
  restored: ["No restored items", "Items you restore from quarantine are listed here."],
  purged: ["No purged items", "Items you permanently delete are listed here."],
};

// ---------- view ----------

export async function render(root) {
  let state = "active";
  const selected = new Set();
  let rows = [];
  let busy = false;

  const h = el("h2", "Quarantine", "page-title");
  const intro = el("p", "Files moved here by a sorting run. Restore puts a file back at its original "
    + "location. Purge permanently deletes it.", "page-subtitle muted");
  const titleBox = el("div");
  titleBox.append(h, intro);
  const refreshBtn = button("Refresh", () => load(), "ghost");
  const pageActions = el("div", null, "page-actions");
  pageActions.appendChild(refreshBtn);
  const header = el("div", null, "page-header");
  header.append(titleBox, pageActions);

  const status = el("div");
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");
  const progress = el("progress", null, "hidden");
  progress.max = 100;

  // Segmented control: radio group, drives the same `state` variable and load().
  const seg = el("fieldset", null, "qh-seg");
  seg.appendChild(el("legend", "Show", "qh-seg-legend"));
  for (const s of STATES) {
    const lbl = el("label", null, "qh-seg-opt");
    const rb = el("input");
    rb.type = "radio";
    rb.name = "q-state";
    rb.value = s;
    rb.checked = s === state;
    rb.addEventListener("change", () => { if (rb.checked) { state = s; load(); } });
    lbl.append(rb, el("span", s));
    seg.appendChild(lbl);
  }

  const restoreBtn = button("Restore selected", () => doRestore());
  const purgeBtn = button("Purge selected...", () => openPurge(), "danger-outline");
  const dangerBox = el("div", null, "qh-danger-zone");
  dangerBox.setAttribute("role", "group");
  dangerBox.setAttribute("aria-label", "Danger zone");
  dangerBox.append(el("span", "Danger zone", "qh-danger-label"), purgeBtn);
  const bar = el("div", null, "qh-toolbar");
  bar.append(seg, restoreBtn, el("span", null, "spacer"), dangerBox);

  let body = el("tbody");
  const allBox = el("input");
  allBox.type = "checkbox";
  allBox.setAttribute("aria-label", "Select all rows");
  const head = el("tr");
  const th0 = el("th");
  th0.appendChild(allBox);
  head.appendChild(th0);
  for (const [t, c] of [["Original path"], ["Quarantine path"], ["Size", "num"], ["Hash"],
    ["Quarantined"], ["State"]]) {
    head.appendChild(el("th", t, c));
  }
  const thead = el("thead");
  thead.appendChild(head);
  const table = el("table", null, "table-dense table-cards");
  table.append(thead, body);
  const wrap = el("div", null, "tablewrap");
  wrap.appendChild(table);
  const emptyBox = el("div", null, "hidden");

  const card = el("section", null, "card");
  card.append(bar, status, progress, wrap, emptyBox);
  root.replaceChildren(header, card);

  function swapBody(next) {
    body.replaceWith(next);
    body = next;
  }

  function setStatus(msg, kind) {
    status.replaceChildren();
    if (msg) status.appendChild(el("p", msg, "msg" + (kind ? " " + kind : "")));
  }

  function syncButtons() {
    const active = state === "active";
    const n = selected.size;
    restoreBtn.disabled = busy || !active || n === 0;
    purgeBtn.disabled = busy || !active || n === 0;
    restoreBtn.textContent = "Restore selected" + (n ? " (" + n + ")" : "");
    purgeBtn.textContent = "Purge selected..." + (n ? " (" + n + ")" : "");
    allBox.disabled = !active || rows.length === 0;
    allBox.checked = active && rows.length > 0 && selected.size === rows.length;
  }

  function showSkeleton() {
    emptyBox.classList.add("hidden");
    wrap.classList.remove("hidden");
    swapBody(skeletonRows(7, 5));
  }

  function draw() {
    const next = el("tbody");
    if (rows.length === 0) {
      const [title, text] = EMPTY_TEXT[state] || EMPTY_TEXT.active;
      wrap.classList.add("hidden");
      emptyBox.replaceChildren(emptyState({ icon: "shield", title, text }));
      emptyBox.classList.remove("hidden");
    } else {
      wrap.classList.remove("hidden");
      emptyBox.classList.add("hidden");
    }
    for (const r of rows) {
      const tr = el("tr");
      if (selected.has(r.id)) tr.className = "row-selected";
      const td0 = el("td");
      td0.setAttribute("data-label", "Select");
      if (state === "active") {
        const cb = el("input");
        cb.type = "checkbox";
        cb.checked = selected.has(r.id);
        cb.setAttribute("aria-label", "Select item " + r.id);
        cb.addEventListener("change", () => {
          if (cb.checked) selected.add(r.id); else selected.delete(r.id);
          tr.classList.toggle("row-selected", cb.checked);
          syncButtons();
        });
        td0.appendChild(cb);
      }
      tr.appendChild(td0);
      tr.appendChild(cell(r.original_path, "cell-path", "Original path"));
      tr.appendChild(cell(r.quarantine_path, "cell-path", "Quarantine path"));
      tr.appendChild(cell(formatBytes(r.size), "num", "Size"));
      const hc = cell(shortHash(r.sha256), "qh-hash", "Hash");
      if (r.sha256) {
        hc.title = String(r.sha256);
        hc.setAttribute("aria-label", "SHA-256 " + String(r.sha256));
      }
      tr.appendChild(hc);
      tr.appendChild(cell(r.quarantined_at, null, "Quarantined"));
      const st = rowState(r);
      let when = "";
      if (st === "restored" && r.restored_at) when = r.restored_at;
      if (st === "purged" && r.purged_at) when = r.purged_at;
      const stTd = cell(null, null, "State");
      const pill = el("span", st, "status-pill");
      pill.setAttribute("data-status", st);
      stTd.appendChild(pill);
      if (when) stTd.appendChild(el("span", " " + when, "qh-when muted"));
      tr.appendChild(stTd);
      next.appendChild(tr);
    }
    swapBody(next);
    syncButtons();
  }

  async function load() {
    selected.clear();
    setStatus("");
    showSkeleton();
    syncButtons();
    try {
      const data = await get("/api/quarantine?state=" + encodeURIComponent(state));
      rows = normalizeList(data);
    } catch (e) {
      rows = [];
      setStatus("Could not load quarantine: " + e.message, "err");
    }
    draw();
  }

  async function runJob(startPromise, label) {
    busy = true;
    syncButtons();
    progress.removeAttribute("value");
    progress.setAttribute("aria-label", label + " progress");
    progress.classList.remove("hidden");
    try {
      const started = await startPromise;
      const jobId = started && (started.job_id || started.id);
      if (!jobId) throw new Error("Server did not return a job id.");
      setStatus(label + " running...");
      const job = await pollJob(jobId, (j) => {
        const p = j && j.progress;
        if (p && p.total) {
          progress.max = Number(p.total);
          progress.value = Number(p.done) || 0;
          setStatus(label + ": " + p.done + " / " + p.total);
        }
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
      progress.classList.add("hidden");
    }
    const kept = status.firstChild;
    await load();
    if (kept && !status.firstChild) status.appendChild(kept);
  }

  function doRestore() {
    const ids = [...selected];
    if (ids.length === 0) return;
    runJob(post("/api/quarantine/restore", { ids }, { quiet: true }), "Restore");
  }

  function openPurge() {
    const ids = [...selected];
    if (ids.length === 0) return;
    const n = ids.length;
    const phrase = purgePhrase(n);
    let totalBytes = 0;
    let known = false;
    for (const r of rows) {
      if (selected.has(r.id) && Number.isFinite(Number(r.size))) {
        totalBytes += Number(r.size);
        known = true;
      }
    }
    const opener = document.activeElement;

    const dlg = el("dialog", null, "dialog-danger");
    dlg.setAttribute("aria-labelledby", "purge-title");
    const dh = el("div", null, "dialog-header");
    const title = el("h2", "Permanently delete " + n + " file" + (n === 1 ? "" : "s") + "?", "dialog-title");
    title.id = "purge-title";
    dh.appendChild(title);
    const warn = el("div", null, "remote-warning");
    warn.setAttribute("role", "alert");
    warn.append(
      el("strong", "This cannot be undone."),
      el("p", "Purging permanently deletes the selected quarantined files from disk. "
        + "They are not sent to the Recycle Bin and cannot be restored afterwards."),
    );
    const summary = el("p", n + " file" + (n === 1 ? "" : "s")
      + (known ? ", " + formatBytes(totalBytes) + " in total" : "") + " selected.", "qh-purge-summary");
    const ask = el("p", "To confirm, type exactly this phrase (case-sensitive):");
    const phraseBox = el("code", phrase, "phrase");
    const input = el("input");
    input.type = "text";
    input.className = "wide";
    input.id = "purge-confirm";
    input.autocomplete = "off";
    input.spellcheck = false;
    input.setAttribute("aria-describedby", "purge-live");
    const lbl = el("label", "Confirmation phrase");
    lbl.htmlFor = "purge-confirm";
    const live = el("p", "", "qh-phrase-state");
    live.id = "purge-live";
    live.setAttribute("aria-live", "polite");
    const cancel = button("Cancel", () => dlg.close(), "secondary");
    const go = button("Purge permanently", async () => {
      if (!phraseMatches(input.value, n)) return;
      go.disabled = true;
      cancel.disabled = true;
      dlg.close();
      await runJob(post("/api/quarantine/purge", { ids, confirm: input.value }, { quiet: true }), "Purge");
    }, "danger");
    go.disabled = true;
    input.addEventListener("input", () => {
      const ok = phraseMatches(input.value, n);
      go.disabled = !ok;
      if (!input.value) {
        input.removeAttribute("data-match");
        input.removeAttribute("aria-invalid");
        live.textContent = "";
      } else if (ok) {
        input.setAttribute("data-match", "yes");
        input.removeAttribute("aria-invalid");
        live.textContent = "Phrase matches";
      } else {
        input.setAttribute("data-match", "no");
        input.setAttribute("aria-invalid", "true");
        live.textContent = "Phrase does not match yet";
      }
    });
    const actions = el("div", null, "dialog-actions");
    actions.append(cancel, go);
    const dbody = el("div", null, "dialog-body qh-purge-body");
    dbody.append(warn, summary, ask, phraseBox, lbl, input, live);
    dlg.append(dh, dbody, actions);
    dlg.addEventListener("close", () => {
      dlg.remove();
      if (opener && typeof opener.focus === "function" && opener.isConnected) opener.focus();
    });
    document.body.appendChild(dlg);
    dlg.showModal();
    input.focus();
  }

  allBox.addEventListener("change", () => {
    selected.clear();
    if (allBox.checked) rows.forEach((r) => selected.add(r.id));
    draw();
  });

  await load();
}
