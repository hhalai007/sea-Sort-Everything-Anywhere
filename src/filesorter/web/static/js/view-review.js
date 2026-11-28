// Review view (T21): filter, decide and execute proposals.
// All server/file-derived text is rendered with textContent / value only.
import { get, post, patch, pollJob, jobFailed, toast } from "./api.js";

// ---------------------------------------------------------------- pure helpers

export const GUARD_TOOLTIPS = {
  OUTSIDE_ROOT: "The source or destination is outside the scanned root folder.",
  REPARSE_POINT: "The file or one of its folders is a symlink or junction. Links are never followed.",
  LOCKED: "The file is open in another program (or an Office lock file exists next to it).",
  SYSTEM_FILE: "The file is marked as a Windows system file or is hidden (when hidden files are blocked).",
  PROTECTED_LOCATION: "The file is in a protected folder (project, .git, node_modules, program files, etc.).",
  CLOUD_PLACEHOLDER: "The file is an online-only cloud placeholder. Moving it would trigger a download.",
  DEST_EXISTS: "A file already exists at the destination. Nothing is ever overwritten.",
  DISK_SPACE: "Not enough free disk space for a verified copy.",
  PATH_TOO_LONG: "The destination path is longer than the configured limit.",
  ILLEGAL_NAME: "The destination contains characters or a reserved name that Windows does not allow.",
  BUNDLE_BREAK: "The file belongs to a bundle of related files that must move together, but not all members are included.",
  CHANGED_SINCE_SCAN: "The file changed on disk since the scan. Re-scan to refresh this proposal.",
  RECENTLY_MODIFIED: "The file was modified very recently and may still be in use.",
  SAME_PATH: "The destination is the same as the current location.",
  DEST_PROTECTED: "The destination is inside a protected location or the quarantine folder.",
  READ_ONLY: "The file is read-only. The attribute is preserved when it is moved.",
  EXTENSION_NOT_SELECTED: "This file's extension was not selected for sorting in the scan, so it must not be touched.",
  BUNDLE_PARTIAL_SELECTION: "This file is part of a bundle (for example a web page and its assets) where some members have extensions you did not select. A bundle is never split, so it cannot be moved.",
  EXTENSION_CHANGED: "The edited destination has a different file extension than the source. Renaming into another extension is not allowed.",
  AGE_OUT_OF_RANGE: "This file's date is outside the scan's age/date filter, so it will not be moved.",
  BUNDLE_PARTIAL_AGE: "Some files in this bundle are outside the age/date filter, so the bundle is kept together and not moved.",
};

// ---- age / date filter display (all pure; server text is only ever shown via textContent) ----

// The server-built plain-language summary when the scan has an active age filter, else "".
export function ageFilterLine(scan) {
  try {
    const f = scan && scan.age_filter;
    if (!f || typeof f !== "object" || f.mode !== "on") return "";
    return typeof f.summary === "string" ? f.summary : "";
  } catch (e) {
    return "";
  }
}

// Extension part of the filter line, e.g. "Extensions: .pdf, .docx" / "Extensions: all".
export function extFilterLine(scan) {
  try {
    const f = scan && scan.ext_filter;
    if (!f || typeof f !== "object") return "";
    if (f.mode === "all") return "Extensions: all";
    if (f.mode === "allow" && Array.isArray(f.extensions)) {
      const list = f.extensions.filter((e) => typeof e === "string" && e).map((e) => (e.startsWith(".") ? e : "." + e));
      if (!list.length) return "Extensions: none";
      const shown = list.slice(0, 12).join(", ");
      return "Extensions: " + shown + (list.length > 12 ? " (+" + (list.length - 12) + " more)" : "");
    }
    return "";
  } catch (e) {
    return "";
  }
}

// "N files outside the age window were left untouched" or "".
export function ageLeftOutLine(scan) {
  const n = Number(scan && scan.age_filtered_count);
  if (!Number.isInteger(n) || n <= 0) return "";
  return n + (n === 1 ? " file" : " files") + " outside the age window " + (n === 1 ? "was" : "were") + " left untouched";
}

// "N skipped as protected" from the scan list's skipped_count, or "" when absent/zero/garbage.
export function protectedPart(scan) {
  const v = scan && scan.skipped_count;
  const n = typeof v === "number" ? v : (typeof v === "string" && /^\d{1,9}$/.test(v) ? Number(v) : NaN);
  if (!Number.isInteger(n) || n <= 0) return "";
  return n + " skipped as protected";
}

// Locale date for an ISO timestamp, "" for null/invalid.
export function formatFileDate(iso) {
  if (typeof iso !== "string" || !iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  try { return d.toLocaleDateString(); } catch (e) { return ""; }
}

// Compact date line(s) for a proposal row: modified always, created only when the scan filters by
// created time. Returns [{label, text, title}] (empty when no dates are known).
export function fileDateParts(p, timeField) {
  const out = [];
  const add = (label, iso) => {
    const text = formatFileDate(iso);
    if (text) out.push({ label, text, title: label + ": " + iso });
  };
  if (!p || typeof p !== "object") return out;
  add("Modified", p.file_modified);
  if (timeField === "created") add("Created", p.file_created);
  return out;
}

// Scan date and cut-off reference, so a stale plan is obvious. "" when unknown.
export function scanDateLine(scan) {
  try {
    if (!scan) return "";
    const bits = [];
    const sd = formatFileDate(scan.finished_at || scan.started_at);
    if (sd) bits.push("Scanned " + sd);
    const f = scan.age_filter;
    if (f && f.mode === "on") {
      const rd = formatFileDate(f.reference);
      if (rd) bits.push("age cut-off fixed at " + rd);
    }
    return bits.join(", ");
  } catch (e) {
    return "";
  }
}

// Parts of the compact "Filter" line: [{text, muted}]. Never throws.
export function filterLineParts(scan) {
  const parts = [];
  const ext = extFilterLine(scan);
  if (ext) parts.push({ text: ext, muted: false });
  const age = ageFilterLine(scan);
  if (age) parts.push({ text: age, muted: false });
  else if (scan && scan.age_filter) parts.push({ text: "No age restriction", muted: true });
  return parts;
}

export function guardTooltip(finding) {
  const code = finding && finding.code ? String(finding.code) : "";
  const base = Object.prototype.hasOwnProperty.call(GUARD_TOOLTIPS, code) ? GUARD_TOOLTIPS[code] : "";
  const msg = finding && finding.message ? String(finding.message) : "";
  if (base && msg && msg !== base) return base + " (" + msg + ")";
  return base || msg || code || "Guard finding";
}

export function findingClass(finding) {
  return finding && finding.severity === "block" ? "block" : "warn";
}

export function isFallback(p) {
  const s = p && p.source ? String(p.source) : "";
  return s.indexOf("(fallback:") !== -1 || s.indexOf("fallback") === 0;
}

export function fallbackReason(p) {
  const m = /\(fallback:([^)]*)\)/.exec(p && p.source ? String(p.source) : "");
  return m ? m[1] : "";
}

// Blocked proposals can never be approved (the server enforces this too).
export function canApprove(p) {
  if (!p) return false;
  if (p.guard_status === "blocked") return false;
  return p.user_status === "pending" || p.user_status === "rejected";
}

export function canReject(p) {
  return !!p && (p.user_status === "pending" || p.user_status === "approved");
}

export function isEditable(p) {
  return !!p && (p.user_status === "pending" || p.user_status === "rejected" || p.user_status === "approved");
}

export const BUNDLE_EDIT_TIP = "Bundle members move together - approve or reject the whole bundle";

// Action, category and destination of a bundle member cannot be edited on its own
// (the server answers 409). Approve/Reject stay available.
export function canEditMember(p) {
  if (!isEditable(p)) return false;
  const k = p.group_key;
  return !(typeof k === "string" && k.startsWith("bundle:"));
}

// Build the list query string. Empty values are omitted.
export function buildQuery(scanId, filters, page, pageSize) {
  const params = new URLSearchParams();
  params.set("scan_id", String(scanId));
  for (const k of ["user_status", "guard_status", "action", "category", "q"]) {
    const v = filters && filters[k];
    if (v !== undefined && v !== null && String(v).trim() !== "") params.set(k, String(v).trim());
  }
  params.set("page", String(page || 1));
  params.set("page_size", String(pageSize || 50));
  return params.toString();
}

// The bulk "filter" object (no paging) matching the current filters.
export function buildBulkFilter(scanId, filters) {
  const f = { scan_id: Number(scanId) };
  for (const k of ["user_status", "guard_status", "action", "category", "q"]) {
    const v = filters && filters[k];
    if (v !== undefined && v !== null && String(v).trim() !== "") f[k] = String(v).trim();
  }
  return f;
}

// Group items that share a group_key (bundles). Returns [{key, items, bundle}] in
// first-appearance order. Singletons are bundle=false.
export function groupItems(items) {
  const order = [];
  const map = new Map();
  for (const p of items || []) {
    const key = p.group_key === undefined || p.group_key === null ? "f" + p.id : "g" + p.group_key;
    if (!map.has(key)) { map.set(key, []); order.push(key); }
    map.get(key).push(p);
  }
  return order.map((key) => {
    const list = map.get(key);
    return { key, items: list, bundle: list.length > 1 };
  });
}

export function groupCanApprove(items) {
  return items.length > 0 && items.every((p) => p.guard_status !== "blocked") &&
    items.some((p) => canApprove(p));
}

export function formatConfidence(c) {
  const n = Number(c);
  if (!isFinite(n)) return "";
  return Math.round(Math.max(0, Math.min(1, n)) * 100) + "%";
}

export function totalPages(total, pageSize) {
  return Math.max(1, Math.ceil((Number(total) || 0) / Math.max(1, Number(pageSize) || 1)));
}

export function summarizeCounts(counts) {
  // counts: {move, quarantine, keep}
  const move = counts.move || 0;
  const quarantine = counts.quarantine || 0;
  const keep = counts.keep || 0;
  return { move, quarantine, keep, total: move + quarantine + keep };
}

// wantedId (from the URL) wins, then preferredId (the scan whose plan the Scan page just ran
// or is running), then the highest completed id.
export function pickDefaultScan(scans, wantedId, preferredId) {
  const list = Array.isArray(scans) ? scans : [];
  for (const want of [wantedId, preferredId]) {
    if (want !== undefined && want !== null) {
      const hit = list.find((s) => String(s.id) === String(want));
      if (hit) return hit;
    }
  }
  const done = list.filter((s) => s.status === "completed");
  const pool = done.length ? done : list;
  return pool.reduce((best, s) => (!best || Number(s.id) > Number(best.id) ? s : best), null);
}

// ---- Scan page state (written by view-scan.js into sessionStorage; read-only here) ----
export const SCAN_STATE_KEY = "fs-scan-state-v1";
const PLAN_STATUSES = ["idle", "selected", "running", "completed", "failed", "cancelled", "unknown"];

// Never throws. Returns null when nothing usable is stored.
export function readStoredScan(storage) {
  try {
    if (!storage) return null;
    const text = storage.getItem(SCAN_STATE_KEY);
    if (typeof text !== "string" || !text || text.length > 400000) return null;
    const raw = JSON.parse(text);
    if (!raw || typeof raw !== "object" || raw.v !== 1) return null;
    const int = (v) => (Number.isInteger(v) && v >= 0 ? v : null);
    return {
      scanId: int(raw.scanId),
      planScanId: int(raw.planScanId),
      planJobId: typeof raw.planJobId === "string" && raw.planJobId ? raw.planJobId : null,
      planStatus: PLAN_STATUSES.includes(raw.planStatus) ? raw.planStatus : "idle",
    };
  } catch (e) {
    return null;
  }
}

// The scan Review should open by default: the one whose plan is running or just finished,
// otherwise the scan last used on the Scan page. null when there is no stored hint.
export function preferredScanId(stored) {
  if (!stored) return null;
  if (stored.planScanId !== null && (stored.planStatus === "running" || stored.planStatus === "completed")) {
    return stored.planScanId;
  }
  return stored.scanId;
}

// Is a plan job in progress for this scan? {running, jobId}
export function planInProgress(stored, scanId) {
  if (stored && stored.planStatus === "running" && stored.planJobId && scanId !== null && scanId !== undefined &&
      stored.planScanId !== null && String(stored.planScanId) === String(scanId)) {
    return { running: true, jobId: stored.planJobId };
  }
  return { running: false, jobId: null };
}

function getStorage() {
  try { return globalThis.sessionStorage || null; } catch (e) { return null; }
}

export function scanListFrom(resp) {
  if (Array.isArray(resp)) return resp;
  if (resp && Array.isArray(resp.items)) return resp.items;
  if (resp && Array.isArray(resp.scans)) return resp.scans;
  return [];
}

// ---------------------------------------------------------------- DOM helpers

// True for children that must render nothing (null/undefined/false).
function isEmptyKid(kid) {
  return kid === null || kid === undefined || kid === false;
}

// Replace a parent's children, skipping null/undefined/false. Native replaceChildren()
// would stringify them into literal "null"/"undefined"/"false" text nodes.
export function setChildren(parent, ...kids) {
  parent.replaceChildren(...kids.filter((k) => !isEmptyKid(k)));
}

export function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  if (props) {
    for (const [k, v] of Object.entries(props)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = String(v);
      else if (k === "title") el.title = String(v);
      else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
      else if (k in el) el[k] = v;
      else el.setAttribute(k, String(v));
    }
  }
  for (const kid of kids) {
    if (isEmptyKid(kid)) continue;
    el.appendChild(typeof kid === "object" ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

function ensureCss() {
  if (document.getElementById("review-css")) return;
  const l = document.createElement("link");
  l.id = "review-css";
  l.rel = "stylesheet";
  l.href = "/css/review.css";
  document.head.appendChild(l);
}

// Generic badge. `tone` is one of a fixed vocabulary (never data-derived).
const BADGE_TONES = ["ok", "warn", "danger", "info", "neutral"];
function badge(text, tone, tip) {
  const t = BADGE_TONES.indexOf(tone) !== -1 ? tone : "neutral";
  return h("span", { class: "badge badge-" + t, text, title: tip || "" });
}

const USER_STATUSES = ["pending", "approved", "rejected", "executed", "failed", "stale"];
const GUARD_STATUSES = ["ok", "warn", "blocked"];
let describeSeq = 0;

// Focusable guard badge: the code stays visible, the tooltip text is exposed via a
// visually-hidden description (title alone is not keyboard/AT accessible).
function guardBadge(guard, text, tip) {
  const g = GUARD_STATUSES.indexOf(guard) !== -1 ? guard : "warn";
  describeSeq += 1;
  const id = "rv-guard-tip-" + describeSeq;
  return h("span", { class: "rv-guard" },
    h("span", { class: "guard-badge", "data-guard": g, tabindex: 0, title: tip || "", "aria-describedby": id, text }),
    h("span", { class: "visually-hidden", id, text: tip || "" }));
}

function confClass(c) {
  const n = Number(c);
  if (c === null || c === undefined || c === "" || !isFinite(n)) return "";
  return n >= 0.8 ? "rv-conf-high" : (n >= 0.5 ? "rv-conf-mid" : "rv-conf-low");
}

function emptyState(icon, titleText, text, ...actions) {
  return h("div", { class: "empty-state" },
    h("span", { class: "empty-icon", "data-icon": icon, "aria-hidden": "true" }),
    h("div", { class: "empty-title", text: titleText }),
    h("p", { class: "empty-text", text }),
    actions.length ? h("div", { class: "empty-actions" }, ...actions) : null);
}

function skeletonTable(cols, rows) {
  const body = h("tbody");
  for (let i = 0; i < rows; i++) {
    const tr = h("tr", { class: "skeleton-row" });
    for (let c = 0; c < cols; c++) tr.appendChild(h("td", null, h("span", { class: "skeleton skeleton-line" + (c % 2 ? " short" : "") })));
    body.appendChild(tr);
  }
  return h("div", { "aria-busy": "true" },
    h("span", { class: "visually-hidden", text: "Loading proposals..." }),
    h("table", { class: "skeleton-table rv-table" }, body));
}

function statTile(label, value) {
  return h("div", { class: "rv-stat" },
    h("span", { class: "rv-stat-value", text: String(value) }),
    h("span", { class: "rv-stat-label", text: label }));
}

function option(value, label, selected) {
  const o = h("option", { value, text: label });
  if (selected) o.selected = true;
  return o;
}

// ---------------------------------------------------------------- view

export async function render(el) {
  ensureCss();
  const state = {
    scans: [],
    scanId: null,
    filters: { user_status: "pending", guard_status: "", action: "", category: "", q: "" },
    page: 1,
    pageSize: 50,
    total: 0,
    items: [],
    selected: new Set(),
    busy: false,
    noPlan: false,
    plan: null,   // { jobId, scanId, done, total } while a plan job is being watched
  };

  const scanBox = h("div", { class: "page-actions rv-scanpick" });
  const header = h("div", { class: "page-header" },
    h("div", null,
      h("h2", { class: "page-title", text: "Review proposals" }),
      h("p", { class: "page-subtitle", text: "Approve or reject each suggestion. Blocked items can never be approved." })),
    scanBox);
  const msg = h("p", { class: "msg hidden", role: "status" });
  const planBox = h("div", { class: "rv-planbox" });
  const scanInfo = h("div", { class: "rv-scaninfo", "aria-label": "Scan filter" });
  const filterBox = h("section", { class: "rv-filterbar sticky-top", "aria-label": "Filters" });
  const bulkBox = h("div", { class: "rv-bulk" });
  const tableBox = h("div", { class: "rv-tablewrap" });
  const pagerBox = h("div", { class: "rv-pager" });
  const executeBox = h("section", { class: "card rv-execute" });
  const dialog = h("dialog", { "aria-labelledby": "rv-dlg-title" });
  el.replaceChildren(header, msg, planBox, scanInfo, filterBox, h("section", { class: "card rv-main" }, bulkBox, tableBox, pagerBox), executeBox, dialog);

  function say(text, kind) {
    msg.textContent = text || "";
    msg.className = "msg " + (kind || "") + (text ? "" : " hidden");
  }

  function currentScan() {
    return state.scans.find((s) => String(s.id) === String(state.scanId)) || null;
  }

  // Compact "Filter" line for the selected scan (extension filter, age/date summary, scan date).
  function drawScanInfo() {
    const scan = currentScan();
    if (!scan) { scanInfo.replaceChildren(); return; }
    const kids = [h("span", { class: "rv-scaninfo-label", text: "Filter" })];
    for (const part of filterLineParts(scan)) {
      kids.push(h("span", { class: "rv-scaninfo-part" + (part.muted ? " muted" : ""), text: part.text }));
    }
    const left = ageLeftOutLine(scan);
    if (left) kids.push(h("span", { class: "rv-scaninfo-part rv-scaninfo-left", text: left }));
    const prot = protectedPart(scan);
    if (prot) kids.push(h("span", { class: "rv-scaninfo-part", text: prot }));
    const when = scanDateLine(scan);
    if (when) kids.push(h("span", { class: "rv-scaninfo-part muted", text: when }));
    setChildren(scanInfo, h("p", { class: "rv-scaninfo-line" }, ...kids));
  }

  // ---- loading
  async function loadScans() {
    try {
      state.scans = scanListFrom(await get("/api/scans"));
    } catch (e) {
      state.scans = [];
    }
    const m = /[?&]scan=(\d+)/.exec(location.hash);
    const pick = pickDefaultScan(state.scans, m ? m[1] : null, preferredScanId(readStoredScan(getStorage())));
    state.scanId = pick ? pick.id : null;
  }

  async function loadProposals(opts) {
    if (state.scanId === null) {
      state.items = []; state.total = 0;
      drawTable();
      return;
    }
    // Skeleton rows while loading (skipped for refreshes after an action so rows do not jump).
    if (!opts || opts.skeleton !== false) {
      tableBox.replaceChildren(skeletonTable(9, Math.min(8, state.pageSize)));
    }
    try {
      const r = await get("/api/proposals?" + buildQuery(state.scanId, state.filters, state.page, state.pageSize));
      state.items = Array.isArray(r.items) ? r.items : [];
      state.total = Number(r.total) || 0;
      state.noPlan = false;
      if (!state.items.length) {
        const unfiltered = !Object.values(state.filters).some((v) => String(v || "").trim() !== "");
        if (unfiltered) state.noPlan = state.total === 0;
        else {
          try {
            const all = await get("/api/proposals?" + buildQuery(state.scanId, {}, 1, 1));
            state.noPlan = (Number(all.total) || 0) === 0;
          } catch (e) { state.noPlan = false; }
        }
      }
      const ids = new Set(state.items.map((p) => p.id));
      for (const id of Array.from(state.selected)) if (!ids.has(id)) state.selected.delete(id);
      say("");
    } catch (e) {
      state.items = []; state.total = 0; state.noPlan = false;
      say("Could not load proposals: " + e.message, "err");
    }
    drawTable();
    refreshExecute();
  }

  // ---- filter bar
  function drawFilters() {
    const scanSel = h("select", { id: "rv-scan", "aria-label": "Scan" });
    if (!state.scans.length) scanSel.appendChild(option("", "No scans yet", true));
    for (const s of state.scans) {
      const label = "#" + s.id + (s.root_path ? " " + s.root_path : "") + (s.status ? " (" + s.status + ")" : "");
      scanSel.appendChild(option(String(s.id), label, String(s.id) === String(state.scanId)));
    }
    scanSel.addEventListener("change", () => {
      state.scanId = Number(scanSel.value);
      state.page = 1; state.selected.clear();
      drawPlanBanner();
      drawScanInfo();
      checkPlan();
      loadProposals();
    });

    const sel = (id, label, key, opts) => {
      const s = h("select", { id });
      for (const [v, l] of opts) s.appendChild(option(v, l, state.filters[key] === v));
      s.addEventListener("change", () => { state.filters[key] = s.value; state.page = 1; loadProposals(); });
      return h("label", { class: "rv-field" }, h("span", { class: "rv-field-label", text: label }), s);
    };
    const cat = h("input", { type: "text", id: "rv-category", value: state.filters.category, size: 12 });
    const q = h("input", { type: "text", id: "rv-q", value: state.filters.q, size: 18, placeholder: "file name or path" });
    const apply = h("button", { type: "button", class: "secondary", text: "Apply", onclick: () => {
      state.filters.category = cat.value; state.filters.q = q.value; state.page = 1; loadProposals();
    } });
    for (const inp of [cat, q]) inp.addEventListener("keydown", (e) => { if (e.key === "Enter") apply.click(); });
    const size = h("select", { id: "rv-size" });
    for (const n of [25, 50, 100, 200]) size.appendChild(option(String(n), String(n), n === state.pageSize));
    size.addEventListener("change", () => { state.pageSize = Number(size.value); state.page = 1; loadProposals(); });

    scanBox.replaceChildren(h("label", { class: "rv-field rv-field-inline" }, h("span", { class: "rv-field-label", text: "Scan" }), scanSel));

    // Less-used filters live in "More filters": collapsed below 900 px, always open above.
    const more = h("details", { class: "rv-more" },
      h("summary", { text: "More filters" }),
      h("div", { class: "rv-more-body" },
        h("label", { class: "rv-field" }, h("span", { class: "rv-field-label", text: "Category" }), cat),
        h("label", { class: "rv-field" }, h("span", { class: "rv-field-label", text: "Per page" }), size)));
    if (typeof window.matchMedia === "function") {
      const mq = window.matchMedia("(min-width: 900px)");
      more.open = mq.matches;
      if (typeof mq.addEventListener === "function") mq.addEventListener("change", () => { more.open = mq.matches; });
    }

    filterBox.replaceChildren(
      h("div", { class: "rv-filters" },
        sel("rv-status", "Decision", "user_status", [
          ["", "All"], ["pending", "Pending"], ["approved", "Approved"], ["rejected", "Rejected"],
          ["executed", "Executed"], ["failed", "Failed"], ["stale", "Stale"]]),
        sel("rv-guard", "Guard", "guard_status", [["", "All"], ["ok", "OK"], ["warn", "Warning"], ["blocked", "Blocked"]]),
        sel("rv-action", "Action", "action", [["", "All"], ["move", "Move"], ["quarantine", "Quarantine"], ["keep", "Keep"]]),
        h("label", { class: "rv-field rv-field-search" }, h("span", { class: "rv-field-label", text: "Search" }), q),
        more,
        apply,
      ),
    );
  }

  // Reset filters to the initial defaults and reload with the existing loader (client-only).
  function clearFilters() {
    state.filters = { user_status: "pending", guard_status: "", action: "", category: "", q: "" };
    state.page = 1;
    drawFilters();
    loadProposals();
  }

  // ---- bulk bar
  function drawBulk() {
    const n = state.selected.size;
    const mk = (text, fn, disabled, cls) => h("button", { type: "button", text, class: cls || "", disabled, onclick: fn });
    bulkBox.className = "rv-bulk" + (n > 0 ? " sticky-bottom rv-bulk-active" : "");
    setChildren(bulkBox,
      h("span", { class: "rv-count muted", text: state.total + " matching proposals, " + n + " selected on this page." }),
      n > 0 ? h("strong", { class: "rv-selected", text: n + " selected" }) : null,
      h("span", { class: "rv-bulk-main" },
        mk("Approve selected", () => bulkIds("approved"), n === 0 || state.busy, "btn-sm"),
        mk("Reject selected", () => bulkIds("rejected"), n === 0 || state.busy, "secondary btn-sm")),
      h("span", { class: "rv-bulk-filtered" },
        mk("Approve all filtered (" + state.total + ")", () => bulkFiltered("approved"), state.total === 0 || state.busy, "secondary btn-sm"),
        mk("Reject all filtered", () => bulkFiltered("rejected"), state.total === 0 || state.busy, "secondary btn-sm")),
    );
  }

  function reportBulk(r, verb) {
    const skipped = (r.skipped_blocked || 0) + (r.skipped_other || 0);
    say(verb + ": " + (r.updated || 0) + " updated, " + (r.skipped_blocked || 0) +
      " blocked skipped, " + (r.skipped_other || 0) + " other skipped" + (skipped ? "." : "."), skipped ? "warn" : "ok");
  }

  async function bulkIds(status) {
    const ids = Array.from(state.selected);
    if (!ids.length) return;
    await runBusy(async () => {
      const r = await post("/api/proposals/bulk", { ids, user_status: status });
      reportBulk(r, status === "approved" ? "Approved selected" : "Rejected selected");
      state.selected.clear();
    });
  }

  async function bulkFiltered(status) {
    if (state.scanId === null) return;
    const verb = status === "approved" ? "approve" : "reject";
    const ok = await confirmDialog(
      "Confirm bulk " + verb,
      ["This will " + verb + " all " + state.total + " proposals matching the current filters" +
        (status === "approved" ? ". Blocked proposals are skipped." : ".")],
      "Yes, " + verb + " " + state.total);
    if (!ok) return;
    await runBusy(async () => {
      const r = await post("/api/proposals/bulk", { filter: buildBulkFilter(state.scanId, state.filters), user_status: status });
      reportBulk(r, status === "approved" ? "Approved filtered" : "Rejected filtered");
      state.selected.clear();
    });
  }

  async function runBusy(fn) {
    state.busy = true;
    drawBulk();
    let failure = null;
    try { await fn(); } catch (e) { failure = e; }
    state.busy = false;
    await loadProposals({ skeleton: false });
    // Show the server's detail (e.g. a 409) after the reload, which would otherwise clear it.
    if (failure) say(failure.message, "err");
  }

  // ---- table
  function drawTable() {
    drawBulk();
    if (!state.items.length) {
      tableBox.replaceChildren(state.scanId === null
        ? emptyState("folder", "No scan selected", "Run a scan and plan first, then come back to review the proposals.",
            h("a", { class: "button-like", href: "#/scan", text: "Go to Scan" }))
        : state.noPlan
          ? emptyState("inbox", "No plan yet for this scan",
              state.plan && state.plan.scanId === state.scanId
                ? "Planning is still running. Proposals appear here when it finishes."
                : "No plan yet for this scan - run Plan on the Scan page.",
              h("a", { class: "button-like", href: "#/scan", text: "Go to Scan" }))
        : emptyState("inbox", "No proposals match these filters", "Try a different decision, guard or search, or reset the filters.",
            h("button", { type: "button", class: "secondary", text: "Clear filters", onclick: clearFilters })));
      drawPager();
      return;
    }
    const allBox = h("input", { type: "checkbox", "aria-label": "Select all on this page" });
    const selectable = state.items.filter((p) => p.guard_status !== "blocked");
    allBox.checked = selectable.length > 0 && selectable.every((p) => state.selected.has(p.id));
    allBox.addEventListener("change", () => {
      for (const p of selectable) { if (allBox.checked) state.selected.add(p.id); else state.selected.delete(p.id); }
      drawTable();
    });
    const head = h("tr", null,
      h("th", null, allBox), h("th", { text: "File" }), h("th", { text: "Action" }),
      h("th", { text: "Category" }), h("th", { text: "Destination" }), h("th", { class: "num", text: "Conf." }),
      h("th", { text: "Guard" }), h("th", { text: "Status" }), h("th", { text: "" }));
    const body = h("tbody");
    for (const g of groupItems(state.items)) {
      if (g.bundle) body.appendChild(groupHeader(g));
      g.items.forEach((p, i) => body.appendChild(row(p, g.bundle, g.bundle && i === g.items.length - 1)));
    }
    tableBox.replaceChildren(h("table", { class: "table-dense table-cards rv-table" }, h("thead", null, head), body));
    drawPager();
  }

  function groupHeader(g) {
    const ok = groupCanApprove(g.items);
    const anyOpen = g.items.some((p) => canReject(p));
    const approve = ok ? h("button", { type: "button", class: "btn-sm", text: "Approve bundle", onclick: () => decideMany(g.items.filter(canApprove).map((p) => p.id), "approved") }) : null;
    const reject = anyOpen ? h("button", { type: "button", class: "secondary btn-sm", text: "Reject bundle", onclick: () => decideMany(g.items.filter(canReject).map((p) => p.id), "rejected") }) : null;
    const blocked = g.items.some((p) => p.guard_status === "blocked");
    return h("tr", { class: "rv-group" },
      h("td", { colSpan: 9 },
        h("div", { class: "rv-group-inner" },
          h("span", { class: "rv-group-title", text: "Bundle of " + g.items.length + " files - moves together or not at all" }),
          blocked ? badge("blocked member", "danger", "At least one file in this bundle is blocked, so the bundle cannot be approved.") : null,
          h("span", { class: "rv-actions" }, approve, reject))));
  }

  function row(p, inBundle, lastMember) {
    const blocked = p.guard_status === "blocked";
    const tr = h("tr", { class: (inBundle ? "rv-member" : "") + (lastMember ? " rv-last" : "") +
      (blocked ? " rv-blocked" : "") + (p.user_status === "approved" ? " rv-approved" : "") +
      (p.user_status === "rejected" ? " rv-rejected" : "") + (state.selected.has(p.id) ? " row-selected" : "") });
    const cb = h("input", { type: "checkbox", "aria-label": "Select " + (p.file_rel_path || p.file_name || p.id), disabled: blocked });
    cb.checked = state.selected.has(p.id);
    cb.addEventListener("change", () => {
      if (cb.checked) state.selected.add(p.id); else state.selected.delete(p.id);
      tr.classList.toggle("row-selected", cb.checked);
      drawBulk();
    });

    const editable = canEditMember(p);
    const tip = isEditable(p) && !editable ? BUNDLE_EDIT_TIP : "";
    const cat = h("input", { type: "text", class: "rv-cat", value: p.category || "", disabled: !editable, title: tip, "aria-label": "Category" });
    const dest = h("input", { type: "text", class: "rv-dest", value: p.dest_rel_path || "", disabled: !editable || p.action === "keep", title: tip, "aria-label": "Destination (relative to root)" });
    const act = h("select", { class: "rv-act", disabled: !editable, title: tip, "aria-label": "Action" });
    for (const a of ["move", "quarantine", "keep"]) act.appendChild(option(a, a, p.action === a));
    const save = h("button", { type: "button", class: "secondary btn-sm", text: "Save edit", disabled: !editable, title: tip, onclick: () => saveEdit(p, { category: cat.value, dest_rel_path: dest.value, action: act.value }) });

    const guard = h("td", { "data-label": "Guard", class: "rv-guards" });
    const findings = Array.isArray(p.guard_findings) ? p.guard_findings : [];
    if (!findings.length) guard.appendChild(guardBadge(p.guard_status || "ok", p.guard_status || "ok", "Guard status: " + (p.guard_status || "ok")));
    for (const f of findings) guard.appendChild(guardBadge(findingClass(f) === "block" ? "blocked" : "warn", f.code || "?", guardTooltip(f)));

    const fullPath = p.file_rel_path || p.file_name || ("file " + p.file_id);
    const shortName = p.file_name || String(fullPath).split(/[\\/]/).pop();
    const fileCell = h("td", { class: "rv-file", "data-label": "File" },
      h("div", { class: "rv-filename", text: shortName, title: fullPath }),
      h("div", { class: "cell-path rv-path", text: fullPath, title: fullPath }));
    if (isFallback(p)) {
      const why = fallbackReason(p);
      fileCell.appendChild(badge("rules fallback", "info", "The chosen AI provider could not classify this file, so the offline rules were used" + (why ? " (" + why + ")" : "") + "."));
    }
    const field = (currentScan() && currentScan().age_filter && currentScan().age_filter.time_field) || "modified";
    const dates = fileDateParts(p, field);
    if (dates.length) {
      const line = h("div", { class: "rv-dates muted" });
      for (const d of dates) line.appendChild(h("span", { class: "rv-date", text: d.label + " " + d.text, title: d.title }));
      fileCell.appendChild(line);
    }
    if (p.rationale) {
      fileCell.appendChild(h("div", { class: "rv-rationale muted", text: String(p.rationale) }));
    }

    const actions = h("div", { class: "rv-actions" });
    if (canApprove(p)) actions.appendChild(h("button", { type: "button", class: "btn-sm", text: "Approve", onclick: () => decideMany([p.id], "approved") }));
    if (canReject(p)) actions.appendChild(h("button", { type: "button", class: "secondary btn-sm", text: "Reject", onclick: () => decideMany([p.id], "rejected") }));
    if (blocked) actions.appendChild(badge("cannot approve", "danger", "Blocked proposals cannot be approved."));

    const status = USER_STATUSES.indexOf(p.user_status) !== -1 ? p.user_status : "unknown";
    const lbl = (text, ...kids) => h("td", { "data-label": text }, ...kids);
    tr.append(
      lbl("Select", cb),
      fileCell,
      lbl("Action", act),
      lbl("Category", cat),
      lbl("Destination", h("div", { class: "rv-destbox" }, dest, save)),
      h("td", { class: ("num " + confClass(p.confidence)).trim(), "data-label": "Conf.", text: formatConfidence(p.confidence), title: p.source ? "Source: " + p.source : "" }),
      guard,
      lbl("Status", h("span", { class: "status-pill", "data-status": status, text: p.user_status || "" })),
      lbl("Actions", actions),
    );
    return tr;
  }

  function drawPager() {
    const pages = totalPages(state.total, state.pageSize);
    pagerBox.replaceChildren(
      h("span", { class: "rv-total muted", text: state.total + " total" }),
      h("button", { type: "button", class: "secondary btn-sm", text: "Previous", disabled: state.page <= 1, onclick: () => { state.page--; loadProposals(); } }),
      h("span", { class: "rv-page", text: "Page " + state.page + " of " + pages }),
      h("button", { type: "button", class: "secondary btn-sm", text: "Next", disabled: state.page >= pages, onclick: () => { state.page++; loadProposals(); } }),
    );
  }

  async function decideMany(ids, status) {
    if (!ids.length) return;
    await runBusy(async () => {
      if (ids.length === 1) {
        await patch("/api/proposals/" + encodeURIComponent(ids[0]), { user_status: status });
      } else {
        const r = await post("/api/proposals/bulk", { ids, user_status: status });
        reportBulk(r, status === "approved" ? "Approved" : "Rejected");
      }
    });
  }

  async function saveEdit(p, edit) {
    const body = {};
    if (edit.category !== (p.category || "")) body.category = edit.category;
    if (edit.action !== p.action) body.action = edit.action;
    if (p.action !== "keep" && edit.dest_rel_path !== (p.dest_rel_path || "")) body.dest_rel_path = edit.dest_rel_path;
    if (!Object.keys(body).length) { say("Nothing changed.", ""); return; }
    await runBusy(async () => {
      await patch("/api/proposals/" + encodeURIComponent(p.id), body);
      say("Saved. The guard preview was re-checked; review the badges before approving.", "ok");
    });
  }

  // ---- execute
  function refreshExecute() {
    const btn = h("button", { type: "button", text: "Execute approved...", onclick: openExecute, disabled: state.scanId === null || state.busy });
    executeBox.replaceChildren(
      h("div", { class: "rv-execute-inner" },
        h("div", { class: "rv-execute-text" },
          h("h2", { text: "Execute" }),
          h("p", { class: "muted", text: "Runs all approved proposals of the selected scan as one batch. Every move is verified and can be undone from History." })),
        btn));
  }

  async function countApproved() {
    const counts = {};
    for (const a of ["move", "quarantine", "keep"]) {
      const r = await get("/api/proposals?" + buildQuery(state.scanId, { user_status: "approved", action: a }, 1, 1));
      counts[a] = Number(r.total) || 0;
    }
    return summarizeCounts(counts);
  }

  async function openExecute() {
    let c;
    try { c = await countApproved(); } catch (e) { say("Could not count approved proposals: " + e.message, "err"); return; }
    if (c.total === 0) { say("There are no approved proposals to execute.", "warn"); return; }
    const lines = [
      c.move + " file(s) will be moved into sorted folders.",
      c.quarantine + " file(s) will be moved to quarantine (restorable until purged).",
      c.keep + " file(s) are marked keep and will not be touched.",
      "Every action is checked again by the safety guard right before it runs. Items that fail are skipped and reported.",
    ];
    const tiles = [["Move", c.move], ["Quarantine", c.quarantine], ["Keep", c.keep]];
    const ok = await confirmDialog("Execute " + c.total + " approved proposal(s)?", lines, "Execute batch", true, tiles);
    if (!ok) return;
    await runExecute();
  }

  async function runExecute() {
    state.busy = true; drawBulk(); refreshExecute();
    const prog = h("progress", { max: 1, value: 0 });
    const label = h("span", { class: "progress-label", text: "Starting..." });
    executeBox.appendChild(h("div", { class: "progress-row" }, prog, label));
    try {
      const started = await post("/api/batches", { scan_id: Number(state.scanId) });
      const job = await pollJob(started.job_id, (j) => {
        const pr = j.progress || {};
        if (pr.total) { prog.max = pr.total; prog.value = pr.done || 0; }
        label.textContent = (j.status || "") + (pr.total ? " " + (pr.done || 0) + "/" + pr.total : "");
      });
      if (jobFailed(job)) {
        say("Batch failed: " + (job.error || "unknown error") + ". See History for details.", "err");
      } else {
        const res = job.result || {};
        const bits = [];
        for (const k of ["committed", "failed", "skipped", "rolled_back"]) if (res[k] !== undefined) bits.push(k + ": " + res[k]);
        say("Batch finished" + (started.batch_id ? " (#" + started.batch_id + ")" : "") + (bits.length ? ". " + bits.join(", ") : "") + ". See History for the journal.", "ok");
        toast("Batch finished");
      }
    } catch (e) {
      say("Could not run batch: " + e.message, "err");
    }
    state.busy = false;
    refreshExecute();
    await loadProposals({ skeleton: false });
  }

  // ---- confirmation dialog (text only)
  function confirmDialog(titleText, lines, okText, emphasise, tiles) {
    return new Promise((resolve) => {
      const invoker = document.activeElement;
      const ok = h("button", { type: "button", text: okText });
      const cancel = h("button", { type: "button", class: "secondary", text: "Cancel" });
      const list = h("ul", { class: "rv-counts" });
      for (const l of lines) list.appendChild(h("li", { text: l }));
      dialog.className = "rv-dialog" + (emphasise ? " dialog-warn" : "");
      dialog.replaceChildren(
        h("div", { class: "dialog-header" }, h("h3", { class: "dialog-title", id: "rv-dlg-title", text: titleText })),
        h("div", { class: "dialog-body" },
          emphasise ? h("p", { class: "msg warn", text: "Files on disk will be changed." }) : null,
          tiles && tiles.length ? h("div", { class: "rv-stats" }, ...tiles.map((t) => statTile(t[0], t[1]))) : null,
          list),
        h("div", { class: "dialog-actions rv-dialog-actions" }, cancel, ok));
      let done = false;
      const finish = (v) => {
        if (done) return; done = true;
        if (dialog.open) dialog.close();
        if (invoker && typeof invoker.focus === "function" && invoker.isConnected) invoker.focus();
        resolve(v);
      };
      ok.addEventListener("click", () => finish(true));
      cancel.addEventListener("click", () => finish(false));
      dialog.addEventListener("close", () => finish(false), { once: true });
      if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.setAttribute("open", "");
      cancel.focus();
    });
  }

  // ---- plan in progress (the Scan page keeps the job id in sessionStorage)
  const sleep = (ms) => new Promise((res) => setTimeout(res, ms));
  const planProg = h("progress", { max: 100, "aria-label": "Planning progress" });
  const planLabel = h("span", { class: "progress-label", text: "Working..." });

  function drawPlanBanner() {
    if (!state.plan || state.plan.scanId !== state.scanId) { planBox.replaceChildren(); return; }
    const p = state.plan;
    if (p.total) { planProg.max = p.total; planProg.value = p.done || 0; } else planProg.removeAttribute("value");
    planLabel.textContent = p.total ? (p.done || 0) + " of " + p.total + " files" : (p.done ? p.done + " files" : "Working...");
    planBox.replaceChildren(h("div", { class: "msg info rv-planning", role: "status" },
      h("strong", { text: "Planning in progress" }),
      h("p", { text: "Proposals for this scan are being created. This list refreshes automatically when planning finishes." }),
      h("div", { class: "progress-row" }, planProg, planLabel)));
  }

  function checkPlan() {
    const info = planInProgress(readStoredScan(getStorage()), state.scanId);
    if (info.running && (!state.plan || state.plan.jobId !== info.jobId)) watchPlan(info.jobId, state.scanId);
  }

  async function watchPlan(jobId, scanId) {
    state.plan = { jobId, scanId, done: 0, total: 0 };
    drawPlanBanner();
    let sawRunning = false, fails = 0;
    for (;;) {
      if (!planBox.isConnected || !state.plan || state.plan.jobId !== jobId) return;
      let job;
      try {
        job = await get("/api/jobs/" + encodeURIComponent(jobId), { quiet: true });
        fails = 0;
      } catch (e) {
        fails += 1;
        if ((e && e.status === 404) || fails >= 5) { stopPlan(jobId); return; }
        await sleep(2000);
        continue;
      }
      if (!planBox.isConnected || !state.plan || state.plan.jobId !== jobId) return;
      const status = String(job.status || "").toLowerCase();
      if (["completed", "done", "succeeded", "failed", "error", "cancelled", "canceled"].indexOf(status) !== -1) {
        stopPlan(jobId);
        if (jobFailed(job)) {
          say("Planning failed: " + (typeof job.error === "string" ? job.error : "unknown error"), "err");
        } else if (status.indexOf("cancel") === -1) {
          if (sawRunning) toast("Plan complete. Proposals refreshed.", "ok");
          if (state.scanId === scanId) await loadProposals({ skeleton: false });
        }
        return;
      }
      sawRunning = true;
      const pr = job.progress || {};
      state.plan.done = Number(pr.done) || 0;
      state.plan.total = Number(pr.total) || 0;
      drawPlanBanner();
      await sleep(1000);
    }
  }

  function stopPlan(jobId) {
    if (state.plan && state.plan.jobId === jobId) { state.plan = null; drawPlanBanner(); }
  }

  // ---- boot
  await loadScans();
  drawFilters();
  drawScanInfo();
  refreshExecute();
  checkPlan();
  await loadProposals();
}
