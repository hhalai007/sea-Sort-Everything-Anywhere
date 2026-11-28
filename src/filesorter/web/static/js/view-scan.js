// Scan view: root, extension allow-list (pre-scan), scan, classification and plan.
// All server-provided strings (extension names come from untrusted file names) are
// inserted with textContent only. No innerHTML anywhere.
import { get, post, pollJob, jobFailed, formatDetail, toast } from "/js/api.js";
import { emptyState, skeletonRows, setBusy as uiSetBusy, confirmDialog } from "/js/ui.js";

// ---------- pure helpers (exported for testing) ----------

const BAD_EXT = /[\s*?\\/\u0000-\u001f\u007f]/;

// Mirrors filesorter.extfilter.normalize_ext. The server stays authoritative.
export function normalizeExt(input) {
  let s = String(input).trim().normalize("NFC").toLowerCase();
  if (s === "" || s === "(none)" || s === "(no extension)") return "";
  if (!s.startsWith(".")) s = "." + s;
  if (s.length > 32) throw new Error("Extension is longer than 32 characters.");
  if (BAD_EXT.test(s)) throw new Error("Extension contains characters that are not allowed.");
  if (s === "." || s.includes("..") || s.slice(1).includes(".")) {
    throw new Error("Use a single extension such as .pdf (no inner dots).");
  }
  return s;
}

export function extLabel(ext) { return ext === "" ? "(no extension)" : ext; }

export function formatBytes(n) {
  let v = Number(n) || 0;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return (i === 0 ? String(v) : v.toFixed(1)) + " " + units[i];
}

export function startEnabled(state) {
  if (!state.root.trim()) return false;
  if (ageSpecErrors(state).length) return false;
  if (state.allConfirmed) return true;
  for (const e of state.exts.values()) if (e.selected) return true;
  return false;
}

export function buildExtFilter(state) {
  if (state.allConfirmed) return { mode: "all", extensions: [] };
  const list = [];
  for (const e of state.exts.values()) if (e.selected) list.push(e.ext);
  list.sort();
  return { mode: "allow", extensions: list };
}

// ---------- age / date filter (pure helpers) ----------
// They mirror filesorter.agefilter so mistakes show up before the request; the server stays
// authoritative and resolves the real cut-off when the scan starts.

export const AGE_UNITS = ["days", "weeks", "months", "years"];
export const AGE_MAX = { days: 18250, weeks: 2600, months: 600, years: 50 };
export const AGE_DATE_MIN = "1980-01-01";
export const AGE_DATE_MAX = "2099-12-31";
// older = first bucket index that is "older than" the preset; newer = last bucket index that is
// "newer than" it. Bucket 0 is always "unknown date" and is never captured.
export const AGE_PRESETS = [
  { key: "30d", value: 30, unit: "days", label: "30 days", older: 2, newer: 1 },
  { key: "90d", value: 90, unit: "days", label: "90 days", older: 3, newer: 2 },
  { key: "6m", value: 6, unit: "months", label: "6 months", older: 4, newer: 3 },
  { key: "1y", value: 1, unit: "years", label: "1 year", older: 5, newer: 4 },
  { key: "2y", value: 2, unit: "years", label: "2 years", older: 6, newer: 5 },
];
export const AGE_BUCKETS = ["unknown", "lt_30d", "d30_90d", "d90d_6m", "m6_1y", "y1_2y", "gt_2y"];
export const AGE_BUCKET_LABELS = [
  "Unknown date", "Under 30 days", "30 to 90 days", "90 days to 6 months",
  "6 months to 1 year", "1 to 2 years", "Over 2 years",
];
export const AGE_CREATED_HINT =
  "Created time is unreliable: it changes when a file is copied, and sorting a file resets it. " +
  "Modified is recommended.";
export const AGE_NO_RESTRICTION = "No age or date restriction.";

const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DAY_MS = 86400000;

export function ageOffFilter() {
  return { mode: "off", time_field: "modified", older_than: null, newer_than: null, date_from: null, date_to: null };
}

// "YYYY-MM-DD" -> {y, m, d} for a real calendar date, else null.
export function parseYmd(s) {
  if (typeof s !== "string" || !DATE_RE.test(s)) return null;
  const y = Number(s.slice(0, 4)), m = Number(s.slice(5, 7)), d = Number(s.slice(8, 10));
  const t = new Date(Date.UTC(y, m - 1, d));
  if (t.getUTCFullYear() !== y || t.getUTCMonth() !== m - 1 || t.getUTCDate() !== d) return null;
  return { y, m, d };
}

function localDayMs(p, plusDays) { return new Date(p.y, p.m - 1, p.d + (plusDays || 0)).getTime(); }

function fmtMs(ms) {
  const d = new Date(ms);
  return d.getDate() + " " + MONTH_NAMES[d.getMonth()] + " " + d.getFullYear();
}
function fmtYmd(p) { return p.d + " " + MONTH_NAMES[p.m - 1] + " " + p.y; }

// Cut-off of an amount before nowMs. Days and weeks are exact; months and years use the local
// calendar with the day clamped to the month length (31 Mar - 1 month = 28/29 Feb).
export function ageCutoffMs(nowMs, amount) {
  if (amount.unit === "days") return nowMs - amount.value * DAY_MS;
  if (amount.unit === "weeks") return nowMs - amount.value * 7 * DAY_MS;
  const d = new Date(nowMs);
  const idx = d.getFullYear() * 12 + d.getMonth() - amount.value * (amount.unit === "years" ? 12 : 1);
  const ty = Math.floor(idx / 12), tm = idx - ty * 12;
  const last = new Date(ty, tm + 1, 0).getDate();
  return new Date(ty, tm, Math.min(d.getDate(), last), d.getHours(), d.getMinutes(), d.getSeconds(), d.getMilliseconds()).getTime();
}

function parseAmount(value, unit, label) {
  const t = String(value == null ? "" : value).trim();
  if (t === "") return { ok: false, error: label + ": enter a whole number of 1 or more." };
  if (!/^\d+$/.test(t)) return { ok: false, error: label + ": use a whole number of 1 or more (no decimals or signs)." };
  const n = Number(t);
  if (!AGE_UNITS.includes(unit)) return { ok: false, error: label + ": choose days, weeks, months or years." };
  if (!Number.isSafeInteger(n) || n < 1) return { ok: false, error: label + ": the number must be at least 1." };
  if (n > AGE_MAX[unit]) return { ok: false, error: label + ": at most " + AGE_MAX[unit] + " " + unit + " is allowed." };
  return { ok: true, amount: { value: n, unit } };
}

function olderChoice(state) {
  const k = state.agePreset || "";
  if (k === "") return { none: true };
  if (k === "custom") return parseAmount(state.ageCustomValue, state.ageCustomUnit, "Older than");
  const p = AGE_PRESETS.find((x) => x.key === k);
  if (!p) return { ok: false, error: "Older than: unknown choice." };
  return { ok: true, amount: { value: p.value, unit: p.unit } };
}

function newerChoice(state) {
  if (!state.ageNewerOn) return { none: true };
  return parseAmount(state.ageNewerValue, state.ageNewerUnit, "Newer than");
}

function dateChoice(s, label) {
  const t = typeof s === "string" ? s : "";
  if (t === "") return { none: true };
  const p = parseYmd(t);
  if (!p) return { ok: false, error: label + ": pick a real calendar date." };
  if (t < AGE_DATE_MIN || t > AGE_DATE_MAX) return { ok: false, error: label + ": use a date from 1980 to 2099." };
  return { ok: true, p, text: t };
}

// "Older than A" and "newer than B" can only match when B reaches further back than A. Same-family
// amounts compare exactly; days/weeks versus months/years only when clearly apart (the server
// decides the borderline cases).
function olderNotBeyondNewer(older, newer) {
  const days = (a) => (a.unit === "days" ? a.value : a.unit === "weeks" ? a.value * 7 : null);
  const months = (a) => (a.unit === "months" ? a.value : a.unit === "years" ? a.value * 12 : null);
  if (days(older) !== null && days(newer) !== null) return days(newer) <= days(older);
  if (months(older) !== null && months(newer) !== null) return months(newer) <= months(older);
  const approx = (a) => (days(a) !== null ? days(a) : months(a) * 30.4375);
  return approx(newer) <= approx(older) - 3;
}

// Returns the list of problems (empty when off or valid). nowMs is injectable for tests.
export function ageSpecErrors(state, nowMs) {
  if (!state || !state.ageOn) return [];
  const now = nowMs === undefined ? Date.now() : nowMs;
  const errors = [];
  const older = olderChoice(state), newer = newerChoice(state);
  const from = dateChoice(state.ageFrom, "From date"), to = dateChoice(state.ageTo, "To date");
  for (const c of [older, newer, from, to]) if (c.ok === false) errors.push(c.error);
  if (state.ageField === "created" && state.ageCreatedSupported === false) {
    errors.push("Created time is not available on this computer. Use Modified.");
  }
  const any = !older.none || !newer.none || !from.none || !to.none;
  if (!any) errors.push("Choose at least one condition: older than, newer than, or a date.");
  if (errors.length) return errors;
  if (from.ok && to.ok && from.text > to.text) {
    return ["The From date must not be after the To date."];
  }
  if (older.ok && newer.ok && olderNotBeyondNewer(older.amount, newer.amount)) {
    return ["Older than and newer than contradict each other: no file can match both."];
  }
  const b = ageBounds(older, newer, from, to, now);
  if (b.lo !== null && b.hi !== null && b.lo >= b.hi) {
    return ["This age and date combination cannot match any file."];
  }
  if (b.lo !== null && b.lo > now) return ["The From date (or newer than) is in the future: no file can match."];
  return [];
}

function ageBounds(older, newer, from, to, now) {
  let lo = null, hi = null;
  if (newer.ok) lo = ageCutoffMs(now, newer.amount);
  if (from.ok) { const v = localDayMs(from.p, 0); lo = lo === null ? v : Math.max(lo, v); }
  if (older.ok) hi = ageCutoffMs(now, older.amount);
  if (to.ok) { const v = localDayMs(to.p, 1); hi = hi === null ? v : Math.min(hi, v); }
  return { lo, hi };
}

// Always returns an object. Off: the fixed "off" object. On: the full request spec; values that
// cannot be parsed are sent as-is (null for numbers) so the server answers 422 instead of the
// rule being dropped silently.
export function buildAgeFilter(state, utcOffsetMin) {
  if (!state || !state.ageOn) return ageOffFilter();
  const amt = (c, value, unit) => {
    if (c.none) return null;
    if (c.ok) return { value: c.amount.value, unit: c.amount.unit };
    const n = Number(String(value == null ? "" : value).trim());
    return { value: Number.isFinite(n) && String(value).trim() !== "" ? n : null, unit: String(unit) };
  };
  const older = olderChoice(state), newer = newerChoice(state);
  const olderRaw = state.agePreset === "custom" ? [state.ageCustomValue, state.ageCustomUnit] : [null, null];
  const date = (s) => (typeof s === "string" && s !== "" ? s : null);
  return {
    mode: "on",
    time_field: state.ageField === "created" ? "created" : "modified",
    older_than: amt(older, olderRaw[0], olderRaw[1]),
    newer_than: amt(newer, state.ageNewerValue, state.ageNewerUnit),
    date_from: date(state.ageFrom),
    date_to: date(state.ageTo),
    client_utc_offset_min: Number.isInteger(utcOffsetMin) ? utcOffsetMin : -new Date().getTimezoneOffset() || 0,
  };
}

function bodyOf(x) {
  return x && typeof x === "object" && (x.mode === "on" || x.mode === "off") ? x : buildAgeFilter(x);
}

// Plain-language live summary. Accepts the scan-state form or a built request object.
export function describeAgeLocal(x, nowMs) {
  const body = bodyOf(x);
  if (body.mode !== "on") return AGE_NO_RESTRICTION;
  const now = nowMs === undefined ? Date.now() : nowMs;
  const valid = (a) => a && Number.isInteger(a.value) && a.value >= 1 && AGE_UNITS.includes(a.unit) && a.value <= AGE_MAX[a.unit];
  const clauses = [];
  if (valid(body.older_than)) clauses.push("before " + fmtMs(ageCutoffMs(now, body.older_than)));
  if (valid(body.newer_than)) clauses.push("on or after " + fmtMs(ageCutoffMs(now, body.newer_than)));
  const pf = parseYmd(body.date_from), pt = parseYmd(body.date_to);
  if (pf) clauses.push("on or after " + fmtYmd(pf));
  if (pt) clauses.push("on or before " + fmtYmd(pt));
  if (!clauses.length) return "";
  const what = body.time_field === "created" ? "created" : "last modified";
  return "Only files " + what + " " + clauses.join(" and ") + " will be sorted or quarantined. " +
    "All other files are left untouched. (The exact cut-off is fixed when the scan starts.)";
}
export const summarizeAgeSpec = describeAgeLocal;

function presetOfAmount(a) {
  if (!a) return null;
  return AGE_PRESETS.find((p) => p.value === a.value && p.unit === a.unit) || null;
}

// For the 7 histogram buckets: true/false when the current filter's capture is computable from
// the preset edges, null otherwise (custom amounts, calendar dates, off).
export function histogramCaptured(x) {
  const body = bodyOf(x);
  if (body.mode !== "on") return null;
  if (body.date_from || body.date_to) return null;
  let first = 1, last = 6;
  if (body.older_than) {
    const p = presetOfAmount(body.older_than);
    if (!p) return null;
    first = p.older;
  }
  if (body.newer_than) {
    const p = presetOfAmount(body.newer_than);
    if (!p) return null;
    last = p.newer;
  }
  if (!body.older_than && !body.newer_than) return null;
  return AGE_BUCKETS.map((_, i) => i >= first && i <= last && i !== 0);
}

export function clean7(a) {
  if (!Array.isArray(a) || a.length !== 7) return null;
  for (const v of a) if (!Number.isInteger(v) || v < 0 || v > 1e12) return null;
  return a.slice();
}

function selectedSet(selectedExts) {
  if (selectedExts === null || selectedExts === undefined) return null;
  return selectedExts instanceof Set ? selectedExts : new Set(selectedExts);
}

function eachHistRow(histogram, field, selectedExts, fn) {
  const sel = selectedSet(selectedExts);
  const rows = histogram && Array.isArray(histogram.by_ext) ? histogram.by_ext : [];
  for (const r of rows) {
    if (!r || typeof r.ext !== "string") continue;
    if (sel && !sel.has(r.ext)) continue;
    const arr = clean7(field === "created" ? r.created : r.modified);
    if (arr) fn(arr, r);
  }
}

// The 7 counts (about) summed over the selected extensions (null = every extension).
export function bucketRow(histogram, field, selectedExts) {
  const out = [0, 0, 0, 0, 0, 0, 0];
  eachHistRow(histogram, field, selectedExts, (arr) => { for (let i = 0; i < 7; i++) out[i] += arr[i]; });
  return out;
}

// Files older than a preset edge ("about"), unknown dates excluded. null for an unknown preset.
export function presetCount(histogram, field, presetKey, selectedExts) {
  const p = AGE_PRESETS.find((x) => x.key === presetKey);
  if (!p) return null;
  const row = bucketRow(histogram, field, selectedExts);
  let n = 0;
  for (let i = p.older; i < 7; i++) n += row[i];
  return n;
}

// Sum of the buckets a computable filter captures; null when not computable.
export function capturedCount(counts, flags) {
  if (!flags || !Array.isArray(counts)) return null;
  let n = 0;
  for (let i = 0; i < 7; i++) if (flags[i]) n += Number(counts[i]) || 0;
  return n;
}

// Builds {by_ext} from the scan-state extension list (mod/cre arrays) for the helpers above.
export function histogramFromExts(exts) {
  const by_ext = [];
  for (const e of exts || []) {
    const mod = clean7(e && e.mod), cre = clean7(e && e.cre);
    if (mod || cre) by_ext.push({ ext: e.ext, modified: mod, created: cre });
  }
  return { by_ext };
}

// Compares the server's resolved date bounds with the same calendar dates read in the browser's
// time zone. Only a date that is the effective bound (no competing relative rule) is compared.
// Returns true when they differ.
export function tzMismatch(serverAgeFilter, spec) {
  if (!serverAgeFilter || serverAgeFilter.mode !== "on") return false;
  const sp = spec || serverAgeFilter.spec || {};
  const lo = Date.parse(serverAgeFilter.lo), hi = Date.parse(serverAgeFilter.hi);
  const pf = parseYmd(sp.date_from), pt = parseYmd(sp.date_to);
  if (pf && !sp.newer_than && Number.isFinite(lo) && lo !== localDayMs(pf, 0)) return true;
  if (pt && !sp.older_than && Number.isFinite(hi) && hi !== localDayMs(pt, 1)) return true;
  return false;
}

// What the age controls look like for a state (pure so it can be tested without a DOM).
export function ageControlState(state) {
  const on = !!(state && state.ageOn);
  return {
    bodyVisible: on,
    createdDisabled: !!state && state.ageCreatedSupported === false,
    customVisible: on && state.agePreset === "custom",
    newerEnabled: on && !!state.ageNewerOn,
  };
}

// Request bodies. Both pre-scan and scan carry age_filter (always present). The pre-scan only
// reports a census, so an invalid spec is replaced by "off" there; the scan itself is blocked
// by startEnabled until the spec is valid.
export function buildScanRequest(state, options, nowMs) {
  return {
    root: state.root.trim(), options, ext_filter: buildExtFilter(state),
    age_filter: buildAgeFilter(state),
  };
}
export function buildPrescanRequest(state, options, nowMs) {
  const bad = ageSpecErrors(state, nowMs).length > 0;
  return { root: state.root.trim(), options, age_filter: bad ? ageOffFilter() : buildAgeFilter(state) };
}

export function splitGlobs(text) {
  return String(text).split(/[\n,;]+/).map((s) => s.trim()).filter(Boolean);
}

const MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._:[\]/-]{0,99}$/;
export const EFFORTS = ["low", "medium", "high", "xhigh", "max"];
export const MODEL_PRESETS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"];

export function isValidModel(m) { return MODEL_RE.test(m); }

// Decides what the Scan page does with the answer of POST /api/dialogs/pick-folder.
// resp is the parsed JSON (or null); err is the thrown ApiError (or null). Returns
// { type: "picked", path } | { type: "cancelled" } | { type: "refused", message } |
// { type: "error", message }. All text is shown with textContent only.
export const PICK_HINT = "A folder window opened - if you don't see it, check the taskbar.";
export function pickResultAction(resp, err) {
  if (err) {
    const m = err && typeof err.message === "string" && err.message ? err.message : "";
    return { type: "error", message: m || "The folder window could not be opened. Type the folder path instead." };
  }
  if (!resp || typeof resp !== "object") {
    return { type: "error", message: "Unexpected answer from the server. Type the folder path instead." };
  }
  if (resp.cancelled === true) return { type: "cancelled" };
  if (resp.ok === true && typeof resp.path === "string" && resp.path.trim()) {
    return { type: "picked", path: resp.path };
  }
  const reasons = Array.isArray(resp.reasons) ? resp.reasons.map((r) => String(r)).filter(Boolean) : [];
  return { type: "refused", message: "Folder refused: " + (reasons.join(" ") || "not allowed") };
}

// ---------- persistent scan state (pure, injectable storage) ----------
// One module-level store survives hash navigation; a mirror in sessionStorage survives a
// reload of the tab. Nothing secret is stored (no tokens, no file contents).

export const STATE_KEY = "fs-scan-state-v1";
export const STATE_VERSION = 2;   // v1 (no age fields) is migrated, never discarded
const MAX_STATE_CHARS = 400000;
const MAX_STORED_EXTS = 3000;
export const STALE_JOB_MSG = "The server no longer knows this job; check Past scans or start again.";
export const LOST_JOB_MSG = "Lost contact with the server while tracking this job; check Past scans or start again.";

const TERMINAL_OK = ["completed", "complete", "done", "succeeded", "success"];
const TERMINAL_FAIL = ["failed", "error"];
const TERMINAL_CANCEL = ["cancelled", "canceled"];
const JOB_STATUSES = ["idle", "selected", "running", "completed", "failed", "cancelled", "unknown"];

export function defaultState() {
  return {
    v: STATE_VERSION,
    root: "", includeHidden: true, maxDepth: "", excludeGlobs: "",
    exts: [], allConfirmed: false, sortAll: false, rootValid: false,
    scanId: null, scanJobId: null, scanStatus: "idle", scanFailed: false,
    scanError: "", scanNotice: "", scanProgress: null,
    planJobId: null, planScanId: null, planStatus: "idle",
    planError: "", planNotice: "", planProgress: null, planResult: null,
    provider: "", model: "", effort: "",
    ageOn: false, ageField: "modified", agePreset: "", ageCustomValue: "", ageCustomUnit: "days",
    ageNewerOn: false, ageNewerValue: "", ageNewerUnit: "days", ageFrom: "", ageTo: "",
    ageCreatedSupported: null,
  };
}

const AGE_PRESET_KEYS = ["", "custom", ...AGE_PRESETS.map((p) => p.key)];
const unitOf = (v) => (AGE_UNITS.includes(v) ? v : "days");
const digitsOf = (v) => (typeof v === "string" && /^\d{1,6}$/.test(v) ? v : "");
const dateOf = (v) => (typeof v === "string" && DATE_RE.test(v) ? v : "");

// Copies the (already type-checked) age fields of a v2 state; anything odd falls back.
function cleanAgeFields(raw, d) {
  d.ageOn = raw.ageOn === true;
  d.ageField = raw.ageField === "created" ? "created" : "modified";
  d.agePreset = AGE_PRESET_KEYS.includes(raw.agePreset) ? raw.agePreset : "";
  d.ageCustomValue = digitsOf(raw.ageCustomValue);
  d.ageCustomUnit = unitOf(raw.ageCustomUnit);
  d.ageNewerOn = raw.ageNewerOn === true;
  d.ageNewerValue = digitsOf(raw.ageNewerValue);
  d.ageNewerUnit = unitOf(raw.ageNewerUnit);
  d.ageFrom = dateOf(raw.ageFrom);
  d.ageTo = dateOf(raw.ageTo);
  d.ageCreatedSupported = typeof raw.ageCreatedSupported === "boolean" ? raw.ageCreatedSupported : null;
}

// v1 -> v2: everything is kept, the age filter is off.
export function migrateState(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  if (raw.v === 1) return Object.assign({}, raw, { v: 2, ageOn: false });
  if (raw.v === 2) return raw;
  return null;
}

const str = (v, max) => (typeof v === "string" ? v.slice(0, max || 4000) : "");
const optInt = (v) => (Number.isInteger(v) && v >= 0 ? v : null);
const optStr = (v) => (typeof v === "string" && v ? v.slice(0, 200) : null);
const jobStatus = (v) => (JOB_STATUSES.includes(v) ? v : "idle");

function cleanProgress(p) {
  if (!p || typeof p !== "object") return null;
  const done = Number(p.done), total = Number(p.total);
  return { done: Number.isFinite(done) && done > 0 ? done : 0, total: Number.isFinite(total) && total > 0 ? total : 0 };
}

export function cleanPlanResult(r) {
  if (!r || typeof r !== "object") return null;
  const out = {};
  if (r.provider_used != null) out.provider_used = String(r.provider_used).slice(0, 100);
  if (Number.isFinite(Number(r.fallback_count)) && r.fallback_count !== null) out.fallback_count = Number(r.fallback_count);
  if (Number.isFinite(Number(r.proposal_count)) && r.proposal_count !== null) out.proposal_count = Number(r.proposal_count);
  out.warnings = Array.isArray(r.warnings) ? r.warnings.slice(0, 50).map((w) => String(w).slice(0, 500)) : [];
  return out;
}

// Coerces untrusted JSON into a well-formed state (wrong types fall back to defaults).
export function sanitizeState(input) {
  const d = defaultState();
  const raw = migrateState(input);
  if (!raw) return d;
  cleanAgeFields(raw, d);
  d.root = str(raw.root);
  d.includeHidden = raw.includeHidden !== false;
  d.maxDepth = str(raw.maxDepth, 10);
  d.excludeGlobs = str(raw.excludeGlobs);
  d.allConfirmed = raw.allConfirmed === true;
  d.sortAll = d.allConfirmed && raw.sortAll !== false;
  d.rootValid = raw.rootValid === true;
  if (Array.isArray(raw.exts)) {
    for (const e of raw.exts.slice(0, MAX_STORED_EXTS)) {
      if (!e || typeof e.ext !== "string" || e.ext.length > 40) continue;
      const item = { ext: e.ext, count: Number(e.count) || 0, bytes: Number(e.bytes) || 0, selected: e.selected === true };
      const mod = clean7(e.mod), cre = clean7(e.cre);
      if (mod) item.mod = mod;
      if (cre) item.cre = cre;
      d.exts.push(item);
    }
  }
  d.scanId = optInt(raw.scanId);
  d.scanJobId = optStr(raw.scanJobId);
  d.scanStatus = jobStatus(raw.scanStatus);
  d.scanFailed = raw.scanFailed === true;
  d.scanError = str(raw.scanError, 1000);
  d.scanNotice = str(raw.scanNotice, 1000);
  d.scanProgress = cleanProgress(raw.scanProgress);
  d.planJobId = optStr(raw.planJobId);
  d.planScanId = optInt(raw.planScanId);
  d.planStatus = jobStatus(raw.planStatus);
  d.planError = str(raw.planError, 1000);
  d.planNotice = str(raw.planNotice, 1000);
  d.planProgress = cleanProgress(raw.planProgress);
  d.planResult = cleanPlanResult(raw.planResult);
  d.provider = str(raw.provider, 100);
  d.model = str(raw.model, 100);
  d.effort = str(raw.effort, 50);
  // A "running" job without an id can never be tracked.
  if (d.scanStatus === "running" && !d.scanJobId) d.scanStatus = "unknown";
  if (d.planStatus === "running" && !d.planJobId) d.planStatus = "unknown";
  if (d.scanId === null) { d.scanJobId = null; d.scanStatus = "idle"; d.scanFailed = false; }
  return d;
}

// Never throws. Corrupt, oversized or wrong-version data yields a fresh default state.
export function loadState(storage) {
  try {
    if (!storage) return defaultState();
    const text = storage.getItem(STATE_KEY);
    if (typeof text !== "string" || !text || text.length > MAX_STATE_CHARS) return defaultState();
    return sanitizeState(JSON.parse(text));
  } catch (e) {
    return defaultState();
  }
}

// Never throws. Returns true if the state was written.
export function saveState(storage, state) {
  try {
    if (!storage || !state) return false;
    const copy = Object.assign({}, state, { v: STATE_VERSION, exts: (state.exts || []).slice(0, MAX_STORED_EXTS) });
    let text = JSON.stringify(copy);
    if (text.length > MAX_STATE_CHARS) {
      // The age histogram arrays are the bulkiest part and can be re-fetched by Discover.
      copy.exts = copy.exts.map((e) => ({ ext: e.ext, count: e.count, bytes: e.bytes, selected: e.selected }));
      text = JSON.stringify(copy);
    }
    if (text.length > MAX_STATE_CHARS) return false;
    storage.setItem(STATE_KEY, text);
    return true;
  } catch (e) {
    return false;
  }
}

export function isTerminalStatus(status) {
  const s = String(status || "").toLowerCase();
  return TERMINAL_OK.includes(s) || TERMINAL_FAIL.includes(s) || TERMINAL_CANCEL.includes(s);
}

function errText(e) {
  if (e == null) return "";
  if (typeof e === "string") return e;
  if (typeof e === "object") return String(e.message || e.code || JSON.stringify(e));
  return String(e);
}

// Folds one GET /api/jobs/{id} answer into the store. kind is "scan" or "plan".
// If jobId is given and it is no longer the stored job, the update is ignored.
export function mergeJobUpdate(state, kind, job, jobId) {
  if (!state || !job || (kind !== "scan" && kind !== "plan")) return state;
  if (jobId && state[kind + "JobId"] !== jobId) return state;
  const s = String(job.status || "").toLowerCase();
  const prog = cleanProgress(job.progress);
  if (TERMINAL_OK.includes(s)) {
    state[kind + "JobId"] = null;
    state[kind + "Status"] = "completed";
    state[kind + "Progress"] = null;
    if (kind === "plan") state.planResult = cleanPlanResult(job.result) || { warnings: [] };
  } else if (TERMINAL_FAIL.includes(s)) {
    state[kind + "JobId"] = null;
    state[kind + "Status"] = "failed";
    state[kind + "Progress"] = null;
    state[kind + "Error"] = errText(job.error) || s;
    if (kind === "scan") state.scanFailed = true;
  } else if (TERMINAL_CANCEL.includes(s)) {
    state[kind + "JobId"] = null;
    state[kind + "Status"] = "cancelled";
    state[kind + "Progress"] = null;
  } else {
    state[kind + "Status"] = "running";
    state[kind + "Progress"] = prog;
  }
  return state;
}

// The job could not be read: 404 means the server forgot it (restart); anything else is a
// lost connection. Either way the stale job id is cleared.
export function mergeJobError(state, kind, jobId, err) {
  if (!state || (kind !== "scan" && kind !== "plan")) return state;
  if (jobId && state[kind + "JobId"] !== jobId) return state;
  state[kind + "JobId"] = null;
  state[kind + "Status"] = "unknown";
  state[kind + "Progress"] = null;
  state[kind + "Notice"] = err && err.status === 404 ? STALE_JOB_MSG : LOST_JOB_MSG;
  return state;
}

// Resets scan/plan fields when a new scan starts (form fields are kept).
export function beginScan(state, scanId, jobId) {
  state.scanId = scanId;
  state.scanJobId = jobId;
  state.scanStatus = "running";
  state.scanFailed = false;
  state.scanError = "";
  state.scanNotice = "";
  state.scanProgress = { done: 0, total: 0 };
  state.planJobId = null;
  state.planScanId = null;
  state.planStatus = "idle";
  state.planError = "";
  state.planNotice = "";
  state.planProgress = null;
  state.planResult = null;
  return state;
}

export function beginPlan(state, jobId) {
  state.planJobId = jobId;
  state.planScanId = state.scanId;
  state.planStatus = "running";
  state.planError = "";
  state.planNotice = "";
  state.planProgress = { done: 0, total: 0 };
  state.planResult = null;
  return state;
}

export function planFinishedFor(state) {
  return state.planStatus === "completed" && state.planScanId !== null && state.planScanId === state.scanId;
}

// ---------- "skipped as protected" visibility (pure helpers; text only, never HTML) ----------

export const PROTECTED_SHOW_MAX = 200;   // never render more rows than this, whatever the server sends

function nonNegInt(v) {
  const n = typeof v === "number" ? v : (typeof v === "string" && /^\d{1,9}$/.test(v) ? Number(v) : NaN);
  return Number.isInteger(n) && n >= 0 ? n : null;
}

// "1 item" / "3 items".
export function itemsCount(n) { return n + (n === 1 ? " item" : " items"); }

// Plain wording for a server protection reason, completing "... because it <text>".
// Examples: "looks like an installed application folder (contains .exe and .dll; ...)".
export function protectedReasonText(reason) {
  const r = typeof reason === "string" ? reason.trim().slice(0, 300) : "";
  if (!r) return "is protected";
  let m = /^application folder(?:\s*\((.*)\))?$/s.exec(r);
  if (m) return "looks like an installed application folder" + (m[1] ? " (" + m[1] + ")" : "");
  m = /^project root(?:\s*\((?:contains\s+)?(.*)\))?$/s.exec(r);
  if (m) return "looks like a software project" + (m[1] ? " (contains " + m[1] + ")" : "");
  m = /^virtualenv(?:\s*\((.*)\))?$/s.exec(r);
  if (m) return "looks like a Python virtual environment" + (m[1] ? " (" + m[1] + ")" : "");
  m = /^protected folder name:\s*(.+)$/s.exec(r);
  if (m) return "has a protected folder name (" + m[1] + ")";
  m = /^protected by settings:\s*(.+)$/s.exec(r);
  if (m) return "is protected by your settings (" + m[1] + ")";
  if (/^inside /i.test(r)) return "is " + r;
  return "is protected (" + r + ")";
}

// Banner shown instead of the extension table when the scan root itself is protected.
export function rootProtectedMessage(reason) {
  const t = protectedReasonText(reason);
  let msg = "This whole folder was skipped because it " + t + ". Nothing in it can be sorted.";
  if (/application folder/.test(t) || /software project/.test(t)) {
    msg += " If it is not a program or project folder, move the program files into their own subfolder and run Discover again.";
  }
  return msg;
}

// Normalises a prescan job result or a scan detail response into
// {total, items: [{path, reason}], more, root} (root: null or the reason string, possibly "").
// Old servers send only protected_skipped (or nothing); garbage fields are ignored. Never throws.
export function protectedSummary(result) {
  const out = { total: 0, items: [], more: 0, root: null };
  try {
    if (!result || typeof result !== "object") return out;
    const items = [];
    if (Array.isArray(result.protected_items)) {
      for (const it of result.protected_items) {
        if (items.length >= PROTECTED_SHOW_MAX) break;
        if (!it || typeof it !== "object" || typeof it.rel_path !== "string" || !it.rel_path) continue;
        items.push({ path: it.rel_path.slice(0, 500), reason: typeof it.reason === "string" ? it.reason.slice(0, 300) : "" });
      }
    }
    let total = nonNegInt(result.protected_total);
    if (total === null) total = nonNegInt(result.protected_skipped);
    if (total === null) total = 0;
    if (total < items.length) total = items.length;
    out.items = items;
    out.total = total;
    out.more = total - items.length;
    const rp = result.root_protected;
    if (rp && typeof rp === "object") out.root = typeof rp.reason === "string" ? rp.reason : "";
    else if (typeof result.root_protected_reason === "string" && result.root_protected_reason) out.root = result.root_protected_reason;
    if (out.root !== null && out.total < 1) out.total = 1;
  } catch (e) { /* keep the empty summary */ }
  return out;
}

export function protectedNote(total) {
  const n = nonNegInt(total);
  return n ? itemsCount(n) + " skipped as protected" : "";
}
export function protectedListTitle(total) { return "Skipped as protected (" + (nonNegInt(total) || 0) + ")"; }
export function protectedMoreText(more) {
  const n = nonNegInt(more);
  return n ? "and " + n + " more" : "";
}
export function protectedItemText(item) {
  const p = item && typeof item.path === "string" && item.path !== "." ? item.path : "(this folder)";
  return item && item.reason ? p + " - " + item.reason : p;
}

// ---------- module-level store and job watchers (independent of any DOM) ----------

// Protected-entry list from the last Discover. Kept in memory only (not in the persisted store).
let lastProtected = null;

function getStorage() {
  try { return globalThis.sessionStorage || null; } catch (e) { return null; }
}

let store = null;
function getStore() {
  if (!store) store = loadState(getStorage());
  return store;
}
function persist() { saveState(getStorage(), getStore()); }

let activeView = null;     // { alive(), refresh() } of the currently mounted Scan view
const watchers = new Map(); // jobId -> promise
const POLL_MS = 700;
const MAX_POLL_FAILS = 5;

function viewAlive() {
  try { return !!activeView && activeView.alive(); } catch (e) { return false; }
}

function notifyView() {
  if (!viewAlive()) return;
  try { activeView.refresh(); } catch (e) { /* a broken view must not stop tracking */ }
}

function onReviewPage() {
  return typeof location !== "undefined" && /^#\/review/.test(location.hash || "");
}

function announceTerminal(kind) {
  const st = getStore();
  if (onReviewPage()) return;   // Review shows its own toast for a plan it is watching
  if (kind === "scan") {
    if (st.scanStatus === "completed") toast("Scan " + st.scanId + " completed.", "ok");
    else if (st.scanStatus === "failed") toast("Scan failed: " + (st.scanError || "unknown error"), "err");
  } else if (kind === "plan") {
    if (st.planStatus === "completed") toast("Plan complete. Open Review to see the proposals.", "ok");
    else if (st.planStatus === "failed") toast("Planning failed: " + (st.planError || "unknown error"), "err");
  }
}

// One watcher per job id. It polls GET /api/jobs/{id}, updates the store on every tick and
// tells the mounted Scan view (if any) to redraw.
function watchJob(kind, jobId) {
  if (!jobId) return null;
  if (watchers.has(jobId)) return watchers.get(jobId);
  const p = (async () => {
    let fails = 0;
    try {
      for (;;) {
        let job;
        try {
          job = await get("/api/jobs/" + encodeURIComponent(jobId), { quiet: true });
          fails = 0;
        } catch (e) {
          if (e && e.status === 404) { mergeJobError(getStore(), kind, jobId, e); persist(); notifyView(); return; }
          if (e && e.status === 401) { return; }
          fails += 1;
          if (fails >= MAX_POLL_FAILS) { mergeJobError(getStore(), kind, jobId, e); persist(); notifyView(); return; }
          await new Promise((res) => setTimeout(res, POLL_MS * 3));
          continue;
        }
        const st = getStore();
        if (st[kind + "JobId"] !== jobId) return;   // superseded by a newer job
        mergeJobUpdate(st, kind, job, jobId);
        persist();
        notifyView();
        if (isTerminalStatus(job.status)) { announceTerminal(kind); return; }
        await new Promise((res) => setTimeout(res, POLL_MS));
      }
    } finally {
      watchers.delete(jobId);
    }
  })();
  watchers.set(jobId, p);
  return p;
}

// ---------- DOM helpers ----------

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (v === true) el.setAttribute(k, "");
      else el.setAttribute(k, v);
    }
  }
  for (const kid of kids) if (kid != null) el.append(kid);
  return el;
}

let uid = 0;

// A labelled field (label associated through for/id). The control gets the id.
function ff(labelText, control, help) {
  const id = "f" + (++uid);
  control.id = id;
  const kids = [
    h("label", { class: "field-label", for: id, text: labelText }),
    h("div", { class: "field-control" }, control),
  ];
  if (help) {
    const hid = id + "-help";
    kids.push(h("div", { class: "field-help", id: hid, text: help }));
    control.setAttribute("aria-describedby", hid);
  }
  return h("div", { class: "field" }, ...kids);
}

function setMsg(box, text, kind) {
  box.textContent = text || "";
  box.className = "msg" + (kind ? " " + kind : "") + (text ? "" : " hidden");
}

// Fixed vocabulary for status pills (never build class names from server text).
function statusKey(status) {
  const s = String(status || "").toLowerCase();
  if (["completed", "complete", "done", "succeeded", "success"].includes(s)) return "completed";
  if (["failed", "error"].includes(s)) return "failed";
  if (["running", "queued", "pending", "started"].includes(s)) return "running";
  if (["cancelled", "canceled", "partial"].includes(s)) return "partial";
  return "";
}

function statusPill(status) {
  const key = statusKey(status);
  const text = String(status || "");
  if (key) return h("span", { class: "status-pill", "data-status": key, text });
  return h("span", { class: "badge badge-neutral", text });
}

function progressLabelText(p, unit) {
  if (p && p.total) return (p.done || 0) + " of " + p.total + (unit ? " " + unit : "");
  if (p && p.done) return p.done + (unit ? " " + unit : "");
  return "Working...";
}

function tile(label, value, warn) {
  const kids = [
    h("span", { class: "sc-tile-value num", text: String(value) }),
    h("span", { class: "sc-tile-label", text: label }),
  ];
  if (warn) kids.push(h("span", { class: "badge badge-warn", text: "Partial" }));
  return h("div", { class: "sc-tile" + (warn ? " sc-tile-warn" : "") }, ...kids);
}

// Collapsible "Skipped as protected (N)" list, or null when there is nothing to list.
function protectedListEl(sum) {
  if (!sum || !sum.items.length) return null;   // counts alone (old servers) have nothing to list
  const list = h("ul", { class: "sc-protected-list" });
  for (const it of sum.items) list.append(h("li", { class: "cell-path", text: protectedItemText(it) }));
  const more = protectedMoreText(sum.more);
  if (more) list.append(h("li", { class: "muted", text: more }));
  return h("details", { class: "sc-protected" }, h("summary", { text: protectedListTitle(sum.total) }), list);
}

function rootBannerEl(sum) {
  if (!sum || sum.root === null) return null;
  return h("p", { class: "msg warn", role: "status", text: rootProtectedMessage(sum.root) });
}

// ---------- view ----------

export async function render(el) {
  const st0 = getStore();
  const state = {
    root: st0.root, exts: new Map(), allConfirmed: st0.allConfirmed,
    sortKey: "count", sortDir: -1, filter: "",
    scanId: st0.scanId, busy: false, picking: false,
    providers: [], settings: {},
    // presentation-only flags used to derive the stepper
    rootValid: st0.rootValid, scanStarted: st0.scanId != null, scanFailed: st0.scanFailed,
    planDone: planFinishedFor(st0),
    // age and date filter (off by default; remembered in the scan-state store)
    ageOn: !!st0.ageOn, ageField: st0.ageField || "modified", agePreset: st0.agePreset || "",
    ageCustomValue: st0.ageCustomValue || "", ageCustomUnit: st0.ageCustomUnit || "days",
    ageNewerOn: !!st0.ageNewerOn, ageNewerValue: st0.ageNewerValue || "", ageNewerUnit: st0.ageNewerUnit || "days",
    ageFrom: st0.ageFrom || "", ageTo: st0.ageTo || "",
    ageCreatedSupported: typeof st0.ageCreatedSupported === "boolean" ? st0.ageCreatedSupported : null,
    protectedSum: lastProtected,   // last Discover's protected entries (memory only, not persisted)
    ageServer: null,   // server echo of the last pre-scan or scan start (summary, tz_hint); not persisted
  };
  for (const e of st0.exts) {
    const item = { ext: e.ext, count: e.count, bytes: e.bytes, selected: e.selected };
    if (e.mod) item.mod = e.mod;
    if (e.cre) item.cre = e.cre;
    state.exts.set(e.ext, item);
  }

  const pageHeader = h("div", { class: "page-header" },
    h("div", null,
      h("h2", { class: "page-title", text: "Scan" }),
      h("p", { class: "page-subtitle",
        text: "Pick a folder, choose file types, scan, then plan. Nothing moves until you approve and execute in Review." })));

  // --- Root panel ---
  const rootInput = h("input", { type: "text", class: "wide sc-root-input", autocomplete: "off", spellcheck: "false", id: "sc-root" });
  const rootMsg = h("div", { class: "msg hidden", role: "status" });
  const btnBrowse = h("button", { type: "button", class: "secondary sc-browse", text: "Browse...", "aria-label": "Browse for a folder" });
  const btnValidate = h("button", { type: "button", class: "secondary", text: "Validate" });
  const optHidden = h("input", { type: "checkbox", class: "switch", id: "sc-hidden" });
  optHidden.checked = st0.includeHidden;
  const optDepth = h("input", { type: "number", min: "0", max: "100" });
  const optGlobs = h("input", { type: "text", class: "wide", placeholder: "*.tmp, build" });
  optDepth.value = st0.maxDepth;
  optGlobs.value = st0.excludeGlobs;
  rootInput.value = st0.root;
  const optionsBox = h("details", { class: "sc-options" },
    h("summary", { text: "Options" }),
    h("div", { class: "form-grid sc-options-body" },
      h("div", { class: "field" },
        h("label", { class: "field-label", for: "sc-hidden", text: "Include hidden files" }),
        h("div", { class: "field-control" }, optHidden)),
      ff("Max depth", optDepth, "Empty means unlimited."),
      ff("Exclude globs", optGlobs, "Comma or line separated patterns, for example *.tmp, build.")));
  const rootH = h("h2", { id: "h-root", tabindex: "-1", text: "Folder" });
  const rootPanel = h("section", { class: "card sc-panel", "aria-labelledby": "h-root" },
    rootH,
    h("div", { class: "field" },
      h("label", { class: "field-label", for: "sc-root", text: "Root folder" }),
      h("div", { class: "sc-inline" }, rootInput, btnBrowse, btnValidate)),
    rootMsg, optionsBox);

  // --- Extensions panel ---
  const btnDiscover = h("button", { type: "button", text: "Discover extensions" });
  const prescanProg = h("progress", { max: "100", value: "0", "aria-label": "Pre-scan progress" });
  const prescanLabel = h("span", { class: "progress-label", text: "" });
  const prescanRow = h("div", { class: "progress-row hidden" }, prescanProg, prescanLabel);
  const extMsg = h("div", { class: "msg hidden", role: "status" });
  const protBox = h("div", { class: "sc-protected-box" });
  const extFilterInput = h("input", { type: "search", placeholder: "Filter list", "aria-label": "Filter extensions", class: "sc-filter" });
  const btnAll = h("button", { type: "button", class: "secondary btn-sm", text: "Select all" });
  const btnNone = h("button", { type: "button", class: "secondary btn-sm", text: "Select none" });
  const addInput = h("input", { type: "text", placeholder: ".pdf", size: "10", id: "sc-add" });
  const addErr = h("div", { class: "field-error", id: "sc-add-err", role: "alert" });
  const btnAdd = h("button", { type: "button", class: "secondary", text: "Add extension" });
  const allToggle = h("input", { type: "checkbox", class: "switch switch-warn", id: "sc-all" });
  allToggle.checked = st0.allConfirmed;
  const extCount = h("span", { class: "badge badge-neutral", role: "status" });
  const chips = h("div", { class: "sc-chips hidden", role: "group", "aria-label": "Selected extensions" });
  const tbody = h("tbody");
  const sortBtns = {};
  const th = (key, label, num) => {
    const b = h("button", { type: "button", class: "sort", text: label });
    sortBtns[key] = b;
    b.addEventListener("click", () => {
      if (state.sortKey === key) state.sortDir = -state.sortDir;
      else { state.sortKey = key; state.sortDir = key === "ext" ? 1 : -1; }
      renderTable();
    });
    return h("th", { scope: "col", class: num ? "num" : null, "aria-sort": "none" }, b);
  };
  const checkAllHead = h("th", { scope: "col", text: "Sort" });
  const thExt = th("ext", "Extension");
  const thCount = th("count", "Files", true);
  const thBytes = th("bytes", "Total size", true);
  const thAge = h("th", { scope: "col", class: "num hidden", text: "Matches age (about)" });
  const table = h("table", { class: "table-dense sc-ext-table" },
    h("caption", { class: "visually-hidden", text: "Extensions found in the folder" }),
    h("thead", null, h("tr", null, checkAllHead, thExt, thCount, thBytes, thAge)), tbody);
  const tableWrap = h("div", { class: "tablewrap sc-extwrap hidden" }, table);
  const extEmpty = emptyState({
    icon: "folder",
    title: "No extensions yet",
    text: "Run Discover extensions to count file types in the folder, or add one manually.",
  });
  const extH = h("h2", { id: "h-ext", tabindex: "-1", text: "Extensions to sort" });
  const extPanel = h("section", { class: "card sc-panel", "aria-labelledby": "h-ext" },
    extH,
    h("p", { class: "muted", text: "Only files with the ticked extensions are sorted. All other files are left untouched." }),
    h("div", { class: "cluster sc-toolbar" }, btnDiscover, extFilterInput, btnAll, btnNone, extCount),
    prescanRow,
    extMsg,
    protBox,
    chips,
    tableWrap, extEmpty,
    h("div", { class: "field sc-add" },
      h("label", { class: "field-label", for: "sc-add", text: "Add an extension manually" }),
      h("div", { class: "sc-inline" }, addInput, btnAdd),
      addErr),
    h("div", { class: "sc-all-row checkbox-row" },
      allToggle,
      h("label", { for: "sc-all", text: "Sort all extensions (asks for confirmation)" })));

  // --- Age and date panel (optional, off by default) ---
  const ageOnBox = h("input", { type: "checkbox", class: "switch", id: "sc-age-on" });
  ageOnBox.checked = state.ageOn;
  const radioMod = h("input", { type: "radio", name: "sc-age-field", id: "sc-age-mod", value: "modified" });
  const radioCre = h("input", { type: "radio", name: "sc-age-field", id: "sc-age-cre", value: "created" });
  radioMod.checked = state.ageField !== "created";
  radioCre.checked = state.ageField === "created";
  const ageFieldHelp = h("p", { class: "field-help", id: "sc-age-field-help", text: AGE_CREATED_HINT });
  radioMod.setAttribute("aria-describedby", "sc-age-field-help");
  radioCre.setAttribute("aria-describedby", "sc-age-field-help");
  const ageOlder = h("select");
  ageOlder.append(h("option", { value: "", text: "No 'older than' rule" }));
  for (const p of AGE_PRESETS) ageOlder.append(h("option", { value: p.key, text: "Older than " + p.label }));
  ageOlder.append(h("option", { value: "custom", text: "Older than (custom)..." }));
  ageOlder.value = state.agePreset;
  const unitSelect = () => {
    const s = h("select");
    for (const u of AGE_UNITS) s.append(h("option", { value: u, text: u }));
    return s;
  };
  const ageCustomVal = h("input", { type: "number", min: "1", step: "1", inputmode: "numeric", class: "sc-age-num" });
  const ageCustomUnit = unitSelect();
  ageCustomVal.value = state.ageCustomValue;
  ageCustomUnit.value = state.ageCustomUnit;
  ageCustomVal.setAttribute("aria-label", "Older than, number");
  ageCustomUnit.setAttribute("aria-label", "Older than, unit");
  const ageCustomRow = h("div", { class: "sc-inline sc-age-custom hidden" }, ageCustomVal, ageCustomUnit);
  const ageNewerBox = h("input", { type: "checkbox", id: "sc-age-newer-on" });
  ageNewerBox.checked = state.ageNewerOn;
  const ageNewerVal = h("input", { type: "number", min: "1", step: "1", inputmode: "numeric", class: "sc-age-num" });
  const ageNewerUnit = unitSelect();
  ageNewerVal.value = state.ageNewerValue;
  ageNewerUnit.value = state.ageNewerUnit;
  ageNewerVal.setAttribute("aria-label", "Newer than, number");
  ageNewerUnit.setAttribute("aria-label", "Newer than, unit");
  const ageFrom = h("input", { type: "date", min: AGE_DATE_MIN, max: AGE_DATE_MAX });
  const ageTo = h("input", { type: "date", min: AGE_DATE_MIN, max: AGE_DATE_MAX });
  ageFrom.value = state.ageFrom;
  ageTo.value = state.ageTo;
  const ageErrors = h("ul", { class: "msg err sc-age-errors hidden", role: "alert" });
  const ageSummary = h("p", { class: "msg info sc-age-summary", "aria-live": "polite" });
  const ageServerMsg = h("div", { class: "msg hidden", role: "status" });
  const ageHistBox = h("div", { class: "sc-age-hist" });
  const ageBody = h("div", { class: "stack sc-age-body hidden" },
    h("fieldset", { class: "sc-fieldset" },
      h("legend", { text: "Which date to use" }),
      h("div", { class: "checkbox-row" }, radioMod, h("label", { for: "sc-age-mod", text: "Modified (last changed)" })),
      h("div", { class: "checkbox-row" }, radioCre, h("label", { for: "sc-age-cre", text: "Created" })),
      ageFieldHelp),
    ff("Older than", ageOlder, "Only files whose date is before the cut-off are used."),
    ageCustomRow,
    h("div", { class: "field" },
      h("div", { class: "checkbox-row" }, ageNewerBox, h("label", { for: "sc-age-newer-on", text: "Also only files newer than" })),
      h("div", { class: "sc-inline" }, ageNewerVal, ageNewerUnit)),
    h("div", { class: "grid-2" },
      ff("From date (included)", ageFrom, "Optional. The whole day counts."),
      ff("To date (included)", ageTo, "Optional. The whole day counts.")),
    ageErrors, ageSummary, ageServerMsg, ageHistBox);
  const ageH = h("h2", { id: "h-age", tabindex: "-1", text: "Age and date (optional)" });
  const agePanel = h("section", { class: "card sc-panel", "aria-labelledby": "h-age" },
    ageH,
    h("p", { class: "muted", text: "Optionally sort or quarantine only files of a certain age or date, together with the extensions above. All other files are left untouched." }),
    h("div", { class: "sc-all-row checkbox-row sc-age-toggle" },
      ageOnBox,
      h("label", { for: "sc-age-on", text: "Only sort or quarantine files by age or date" })),
    ageBody);

  // --- Classification panel ---
  const provSel = h("select");
  const provInfo = h("div", { class: "msg hidden", role: "status" });
  const modelSel = h("select");
  const modelCustom = h("input", { type: "text", placeholder: "model id", class: "hidden", "aria-label": "Custom model id" });
  const effortSel = h("select");
  const claudeRow = h("div", { class: "grid-2 hidden" },
    h("div", { class: "field" },
      h("label", { class: "field-label", for: "sc-model", text: "Model" }),
      h("div", { class: "field-control stack" }, modelSel, modelCustom)),
    ff("Effort", effortSel));
  modelSel.id = "sc-model";
  const remoteWarn = h("div", { class: "remote-warning sc-remote hidden", role: "alert" },
    h("strong", { text: "Remote service: Claude CLI" }),
    h("p", { text: "Claude CLI sends data to a remote service. It uses your Claude login and quota." }),
    h("p", { class: "sc-remote-lead", text: "Sent for each file:" }),
    h("ul", null,
      h("li", { text: "file name" }), h("li", { text: "extension" }), h("li", { text: "size bucket" }),
      h("li", { text: "MIME type" }), h("li", { text: "parent folder name" })),
    h("p", { class: "sc-remote-lead", text: "Never sent:" }),
    h("ul", null,
      h("li", { text: "file contents" }), h("li", { text: "full paths" })));
  const remoteOff = h("div", { class: "msg warn hidden" },
    document.createTextNode("Remote AI is not enabled. "),
    h("a", { href: "#/settings", text: "Enable it in Settings." }));
  const clsMsg = h("div", { class: "msg hidden", role: "status" });
  const btnPlan = h("button", { type: "button", text: "Plan (dry run)", disabled: true });
  const planProg = h("progress", { max: "100", value: "0", "aria-label": "Plan progress" });
  const planLabel = h("span", { class: "progress-label", text: "" });
  const planRow = h("div", { class: "progress-row hidden" }, planProg, planLabel);
  const planResult = h("div", { "aria-live": "polite", class: "stack" });
  const clsH = h("h2", { id: "h-cls", tabindex: "-1", text: "Classification" });
  const clsPanel = h("section", { class: "card sc-panel", "aria-labelledby": "h-cls" },
    clsH,
    h("div", { class: "form-grid" }, ff("Provider", provSel)),
    provInfo, remoteOff, remoteWarn, claudeRow, clsMsg,
    h("p", { class: "msg info", text: "Planning only suggests moves. Nothing is changed on disk until you approve and execute in Review." }),
    h("div", { class: "cluster" }, btnPlan), planRow, planResult);

  // --- Run panel ---
  const btnStart = h("button", { type: "button", class: "sc-start", text: "Start scan", disabled: true });
  const btnCancel = h("button", { type: "button", class: "secondary", text: "Cancel", disabled: true });
  const scanProg = h("progress", { max: "100", "aria-label": "Scan progress" });
  const scanLabel = h("span", { class: "progress-label", text: "" });
  const scanRow = h("div", { class: "progress-row hidden" }, scanProg, scanLabel);
  const scanMsg = h("div", { class: "msg hidden", role: "status" });
  const scanDetail = h("div", { class: "stack" });
  const runH = h("h2", { id: "h-run", tabindex: "-1", text: "Scan" });
  const runPanel = h("section", { class: "card sc-panel", "aria-labelledby": "h-run" },
    runH,
    h("div", { class: "cluster" }, btnStart, btnCancel), scanRow, scanMsg, scanDetail);

  // --- Past scans ---
  const pastBody = h("tbody");
  const pastTable = h("table", { class: "table-dense table-cards sc-past" },
    h("caption", { class: "visually-hidden", text: "Past scans" }),
    h("thead", null, h("tr", null,
      h("th", { scope: "col", text: "ID" }), h("th", { scope: "col", text: "Root" }),
      h("th", { scope: "col", text: "Status" }), h("th", { scope: "col", class: "num", text: "Files" }),
      h("th", { scope: "col" }, h("span", { class: "visually-hidden", text: "Actions" })))),
    pastBody);
  const pastWrap = h("div", { class: "tablewrap sc-pastwrap" }, pastTable);
  const pastEmpty = emptyState({
    icon: "clock",
    title: "No scans yet",
    text: "Scans you run appear here so you can pick one up again.",
  });
  pastEmpty.classList.add("hidden");
  const pastH = h("h2", { id: "h-past", tabindex: "-1", text: "Past scans" });
  const pastPanel = h("section", { class: "card sc-panel", "aria-labelledby": "h-past" },
    pastH, pastWrap, pastEmpty);

  // --- Stepper (state is derived; steps only scroll and focus) ---
  const stepDefs = [
    { label: "Folder", target: rootH, panel: rootPanel },
    { label: "Extensions", target: extH, panel: extPanel },
    { label: "Scan", target: runH, panel: runPanel },
    { label: "Classify and plan", target: clsH, panel: clsPanel },
  ];
  const stepEls = stepDefs.map((d, i) => {
    const num = h("span", { class: "sc-step-num", "aria-hidden": "true", text: String(i + 1) });
    const lab = h("span", { class: "sc-step-label", text: d.label });
    const st = h("span", { class: "visually-hidden", text: "" });
    const b = h("button", { type: "button", class: "sc-step secondary", "data-state": "todo" }, num, lab, st);
    b.addEventListener("click", () => {
      d.panel.scrollIntoView({ block: "start" });
      d.target.focus({ preventScroll: true });
    });
    return { b, st };
  });
  const stepper = h("ol", { class: "sc-stepper" }, ...stepEls.map((s) => h("li", null, s.b)));
  const stepperNav = h("nav", { class: "sc-stepnav", "aria-label": "Scan steps" }, stepper);

  el.replaceChildren(pageHeader, stepperNav, rootPanel, extPanel, agePanel, runPanel, clsPanel, pastPanel);

  // The one mounted Scan view; watchers redraw it (a detached view is ignored).
  const view = { alive: () => rootPanel.isConnected, refresh: () => refreshAll() };
  activeView = view;

  // ---------- behaviour ----------

  // Copies the form into the module store (and sessionStorage). Job fields are owned by
  // the watchers and are never written here.
  function syncStore() {
    if (activeView !== view) return;   // a detached view must never overwrite newer state
    const s = getStore();
    s.root = state.root;
    s.rootValid = state.rootValid;
    s.includeHidden = optHidden.checked;
    s.maxDepth = optDepth.value;
    s.excludeGlobs = optGlobs.value;
    s.allConfirmed = state.allConfirmed;
    s.sortAll = state.allConfirmed;
    s.exts = [...state.exts.values()].map((e) => {
      const item = { ext: e.ext, count: e.count, bytes: e.bytes, selected: !!e.selected };
      if (e.mod) item.mod = e.mod;
      if (e.cre) item.cre = e.cre;
      return item;
    });
    s.ageOn = state.ageOn; s.ageField = state.ageField; s.agePreset = state.agePreset;
    s.ageCustomValue = state.ageCustomValue; s.ageCustomUnit = state.ageCustomUnit;
    s.ageNewerOn = state.ageNewerOn; s.ageNewerValue = state.ageNewerValue; s.ageNewerUnit = state.ageNewerUnit;
    s.ageFrom = state.ageFrom; s.ageTo = state.ageTo; s.ageCreatedSupported = state.ageCreatedSupported;
    if (provSel.value) s.provider = provSel.value;
    if (modelSel.value) s.model = modelSel.value === "__custom__" ? modelCustom.value.trim() : modelSel.value;
    if (effortSel.value) s.effort = effortSel.value;
    persist();
  }
  for (const inp of [optHidden, optDepth, optGlobs, modelCustom]) {
    inp.addEventListener("input", () => syncStore());
    inp.addEventListener("change", () => syncStore());
  }

  function updateStepper() {
    syncStore();
    const done = [
      state.rootValid || state.scanStarted,
      startEnabled(state),
      state.scanId != null && !state.scanFailed,
      state.planDone,
    ];
    let current = done.findIndex((d) => !d);
    if (current < 0) current = -1;
    stepEls.forEach((s, i) => {
      const st = done[i] ? "done" : (i === current ? "current" : "todo");
      s.b.dataset.state = st;
      if (st === "current") s.b.setAttribute("aria-current", "step");
      else s.b.removeAttribute("aria-current");
      s.st.textContent = st === "done" ? ", done" : (st === "current" ? ", current step" : ", to do");
    });
  }

  function visibleExts() {
    const f = state.filter.trim().toLowerCase();
    const arr = [...state.exts.values()].filter((e) => !f || extLabel(e.ext).toLowerCase().includes(f));
    const k = state.sortKey, d = state.sortDir;
    arr.sort((a, b) => {
      const av = a[k], bv = b[k];
      const c = typeof av === "string" ? av.localeCompare(bv) : av - bv;
      return c * d || a.ext.localeCompare(b.ext);
    });
    return arr;
  }

  // ---- age and date panel ----
  function readAgeFromDom() {
    state.ageOn = ageOnBox.checked;
    state.ageField = radioCre.checked && !radioCre.disabled ? "created" : "modified";
    state.agePreset = ageOlder.value;
    state.ageCustomValue = ageCustomVal.value;
    state.ageCustomUnit = ageCustomUnit.value;
    state.ageNewerOn = ageNewerBox.checked;
    state.ageNewerValue = ageNewerVal.value;
    state.ageNewerUnit = ageNewerUnit.value;
    state.ageFrom = ageFrom.value;
    state.ageTo = ageTo.value;
  }

  function ageSelection() {
    return state.allConfirmed ? null : new Set([...state.exts.values()].filter((e) => e.selected).map((e) => e.ext));
  }

  function ageHistNodes() {
    const hist = histogramFromExts([...state.exts.values()]);
    if (!hist.by_ext.length) {
      return [h("p", { class: "muted", text: "Run Discover extensions to see about how many files fall into each age group." })];
    }
    const field = state.ageField === "created" ? "created" : "modified";
    const sel = ageSelection();
    const counts = bucketRow(hist, field, sel);
    const flags = histogramCaptured(state);
    const rows = counts.map((n, i) => h("tr", null,
      h("td", { class: "cell-path", text: AGE_BUCKET_LABELS[i] }),
      h("td", { class: "num", text: "about " + n }),
      h("td", { text: flags ? (flags[i] ? "Included" : "Left out") : "Counted when you scan" })));
    const total = counts.reduce((a, b) => a + b, 0);
    const cap = capturedCount(counts, flags);
    rows.push(h("tr", { class: "sc-age-total" },
      h("th", { scope: "row", text: "All selected files" }),
      h("td", { class: "num", text: "about " + total }),
      h("td", { text: cap === null ? "" : "about " + cap + " included" })));
    const tbl = h("table", { class: "table-dense sc-age-table" },
      h("caption", { text: "Files by " + (field === "created" ? "created" : "modified") + " date (about, from the folder check)" }),
      h("thead", null, h("tr", null,
        h("th", { scope: "col", text: "Age group" }), h("th", { scope: "col", class: "num", text: "Files" }),
        h("th", { scope: "col", text: "With the current rule" }))),
      h("tbody", null, ...rows));
    const list = h("ul", { class: "sc-age-presets" },
      ...AGE_PRESETS.map((p) => h("li", { text: "Older than " + p.label + ": about " + presetCount(hist, field, p.key, sel) + " files" })));
    const nodes = [h("div", { class: "tablewrap" }, tbl), list];
    nodes.push(h("p", { class: "muted", text: flags || !state.ageOn
      ? "Counts are approximate: they come from the folder check, not from the scan."
      : "Custom amounts, newer-than and calendar dates are counted when you scan. Counts shown are approximate." }));
    return nodes;
  }

  let lastAgeKey = "";
  function updateAgeUi() {
    const c = ageControlState(state);
    // Created time may not exist on this computer: disable the choice and fall back to Modified.
    radioCre.disabled = c.createdDisabled;
    if (c.createdDisabled && state.ageField === "created") {
      state.ageField = "modified";
      radioMod.checked = true;
      radioCre.checked = false;
    }
    ageFieldHelp.textContent = c.createdDisabled
      ? "Created time is not available on this computer, so only Modified can be used."
      : AGE_CREATED_HINT;
    ageBody.classList.toggle("hidden", !c.bodyVisible);
    ageCustomRow.classList.toggle("hidden", !c.customVisible);
    ageNewerVal.disabled = !c.newerEnabled;
    ageNewerUnit.disabled = !c.newerEnabled;
    const errs = ageSpecErrors(state);
    ageErrors.replaceChildren(...errs.map((t) => h("li", { text: t })));
    ageErrors.classList.toggle("hidden", errs.length === 0);
    const body = buildAgeFilter(state);
    ageSummary.textContent = errs.length ? "" : describeAgeLocal(body);
    ageSummary.classList.toggle("hidden", !c.bodyVisible || errs.length > 0);
    const srv = state.ageServer;
    if (srv && srv.mode === "on" && c.bodyVisible) {
      const parts = [String(srv.summary || "")];
      if (srv.tz_hint) parts.push(String(srv.tz_hint));
      else if (tzMismatch(srv, body)) parts.push("The dates the server uses differ from the same dates in your browser's time zone. Calendar dates are read in the time zone of the computer running File Sorter.");
      setMsg(ageServerMsg, "Server: " + parts.filter(Boolean).join(" "), srv.tz_hint ? "warn" : "ok");
    } else {
      setMsg(ageServerMsg, "");
    }
    // The histogram only changes with the selection or the age inputs.
    const key = JSON.stringify([c.bodyVisible, state.ageField, state.agePreset, state.ageCustomValue, state.ageCustomUnit,
      state.ageNewerOn, state.ageNewerValue, state.ageNewerUnit, state.ageFrom, state.ageTo,
      state.allConfirmed, [...state.exts.values()].map((e) => [e.ext, e.selected, !!e.mod, !!e.cre, e.count])]);
    if (key !== lastAgeKey) {
      lastAgeKey = key;
      ageHistBox.replaceChildren(...(c.bodyVisible ? ageHistNodes() : []));
    }
  }

  for (const inp of [ageOnBox, radioMod, radioCre, ageOlder, ageCustomVal, ageCustomUnit,
    ageNewerBox, ageNewerVal, ageNewerUnit, ageFrom, ageTo]) {
    const onAge = () => { readAgeFromDom(); state.ageServer = null; renderTable(); };
    inp.addEventListener("input", onAge);
    inp.addEventListener("change", onAge);
  }

  function updateStart() {
    updateAgeUi();
    btnStart.disabled = state.busy || state.picking || !startEnabled(state);
    const sel = [...state.exts.values()].filter((e) => e.selected).length;
    extCount.textContent = state.allConfirmed
      ? "All extensions will be sorted."
      : sel + " of " + state.exts.size + " selected";
    updateStepper();
  }

  function renderChips() {
    if (state.allConfirmed) {
      chips.replaceChildren(h("span", { class: "badge badge-warn sc-chip-all", text: "All extensions" }));
      chips.classList.remove("hidden");
      return;
    }
    const sel = [...state.exts.values()].filter((e) => e.selected)
      .sort((a, b) => a.ext.localeCompare(b.ext));
    chips.replaceChildren(...sel.map((e) => {
      const b = h("button", {
        type: "button", class: "sc-chip",
        text: extLabel(e.ext),
        "aria-label": "Remove " + extLabel(e.ext) + " from selection",
      });
      b.addEventListener("click", () => { e.selected = false; renderTable(); });
      return b;
    }));
    chips.classList.toggle("hidden", sel.length === 0);
  }

  function renderTable() {
    for (const [key, b] of Object.entries(sortBtns)) {
      b.parentElement.setAttribute("aria-sort",
        key === state.sortKey ? (state.sortDir > 0 ? "ascending" : "descending") : "none");
    }
    tbody.classList.remove("skeleton-table");
    tbody.removeAttribute("aria-busy");
    const showAge = state.ageOn && [...state.exts.values()].some((e) => e.mod || e.cre);
    thAge.classList.toggle("hidden", !showAge);
    const ageField = state.ageField === "created" ? "created" : "modified";
    const ageFlags = showAge ? histogramCaptured(state) : null;
    const ageCell = (e) => {
      const arr = ageField === "created" ? e.cre : e.mod;
      if (!arr) return h("td", { class: "num", text: "-" });
      const cap = capturedCount(arr, ageFlags);
      const tip = arr.map((n, i) => AGE_BUCKET_LABELS[i] + ": " + n).join("; ");
      return h("td", { class: "num", title: tip, text: cap === null ? "n/a" : "about " + cap });
    };
    const rows = visibleExts().map((e) => {
      const cb = h("input", { type: "checkbox", "aria-label": "Sort files with extension " + extLabel(e.ext) });
      cb.checked = e.selected;
      cb.disabled = state.allConfirmed;
      const tr = h("tr", { class: "sc-row" + (e.selected ? " row-selected" : "") + (state.allConfirmed ? " sc-row-off" : "") },
        h("td", null, cb),
        h("td", { class: "cell-path", text: extLabel(e.ext) }),
        h("td", { class: "num", text: String(e.count) }),
        h("td", { class: "num", text: formatBytes(e.bytes) }),
        showAge ? ageCell(e) : null);
      const applyToggle = () => {
        e.selected = cb.checked;
        tr.classList.toggle("row-selected", e.selected);
        renderChips();
        updateStart();
      };
      cb.addEventListener("change", applyToggle);
      tr.addEventListener("click", (ev) => {
        if (cb.disabled || ev.target === cb) return;
        if (ev.target.closest && ev.target.closest("button, a, input, label")) return;
        cb.checked = !cb.checked;
        applyToggle();
      });
      return tr;
    });
    if (!rows.length && state.exts.size) {
      rows.push(h("tr", null, h("td", { colspan: showAge ? "5" : "4", class: "muted", text: "No extensions match the filter." })));
    }
    tbody.replaceChildren(...rows);
    const has = state.exts.size > 0;
    const rootBlocked = !!state.protectedSum && state.protectedSum.root !== null && !has;
    tableWrap.classList.toggle("hidden", !has);
    extEmpty.classList.toggle("hidden", has || rootBlocked);
    renderChips();
    updateStart();
  }

  function currentOptions() {
    const o = { include_hidden: optHidden.checked };
    const d = optDepth.value.trim();
    if (d !== "") o.max_depth = Number(d);
    const g = splitGlobs(optGlobs.value);
    if (g.length) o.exclude_globs = g;
    return o;
  }

  // Banner (root protected) and collapsible list of protected entries from the last Discover.
  function drawProtected() {
    const sum = state.protectedSum;
    const kids = [];
    const banner = rootBannerEl(sum);
    if (banner) kids.push(banner);
    const list = protectedListEl(sum);
    if (list) kids.push(list);
    protBox.replaceChildren(...kids);
  }
  drawProtected();

  rootInput.addEventListener("input", () => {
    state.root = rootInput.value;
    state.rootValid = false;
    if (state.protectedSum) { state.protectedSum = null; lastProtected = null; drawProtected(); renderTable(); }
    setMsg(rootMsg, "");
    updateStart();
  });

  btnValidate.addEventListener("click", async () => {
    if (!state.root.trim()) { setMsg(rootMsg, "Enter a folder path first.", "err"); return; }
    try {
      const r = await post("/api/roots/validate", { path: state.root.trim() }, { quiet: true });
      if (r.ok) {
        state.rootValid = true;
        setMsg(rootMsg, "Folder accepted: " + (r.normalized || state.root), "ok");
      } else {
        state.rootValid = false;
        setMsg(rootMsg, "Folder refused: " + ((r.reasons || []).join(" ") || "not allowed"), "err");
      }
    } catch (e) { setMsg(rootMsg, e.message, "err"); }
    updateStepper();
  });

  btnBrowse.addEventListener("click", async () => {
    if (state.picking || state.busy || btnDiscover.classList.contains("is-busy")) return;
    const before = state.root;
    state.picking = true;
    uiSetBusy(btnBrowse, true, "Waiting...");
    btnDiscover.disabled = true;
    btnValidate.disabled = true;
    updateStart();
    setMsg(rootMsg, PICK_HINT, "info");
    let resp = null, err = null;
    try {
      resp = await post("/api/dialogs/pick-folder", { initial: before.trim() || null }, { quiet: true });
    } catch (e) { err = e; }
    state.picking = false;
    uiSetBusy(btnBrowse, false);
    btnDiscover.disabled = false;
    btnValidate.disabled = false;
    updateStart();
    if (!rootPanel.isConnected) return;
    const act = pickResultAction(resp, err);
    if (act.type === "cancelled") {
      setMsg(rootMsg, "");
    } else if (act.type === "picked") {
      // Same path as typing: the input handler stores the root. Extensions found for an
      // earlier root are kept, exactly as when a new root is typed.
      rootInput.value = act.path;
      rootInput.dispatchEvent(new Event("input", { bubbles: true }));
      rootInput.dispatchEvent(new Event("change", { bubbles: true }));
      btnValidate.click();
    } else {
      setMsg(rootMsg, act.message, "err");
    }
  });

  btnDiscover.addEventListener("click", async () => {
    if (!state.root.trim()) { setMsg(extMsg, "Enter a folder path first.", "err"); return; }
    setMsg(extMsg, "");
    state.protectedSum = null; lastProtected = null; drawProtected();
    uiSetBusy(btnDiscover, true, "Discovering...");
    prescanRow.classList.remove("hidden");
    prescanLabel.textContent = "Counting files...";
    prescanProg.removeAttribute("value");
    // skeleton rows while the pre-scan runs (only when there is nothing to show yet)
    if (!state.exts.size) {
      const sk = skeletonRows(4, 5);
      tbody.replaceChildren(...sk.children);
      tbody.classList.add("skeleton-table");
      tbody.setAttribute("aria-busy", "true");
      tableWrap.classList.remove("hidden");
      extEmpty.classList.add("hidden");
    }
    try {
      const started = await post("/api/scans/prescan", buildPrescanRequest(state, currentOptions()), { quiet: true });
      const job = await pollJob(started.job_id, (j) => {
        if (!rootPanel.isConnected) return;
        const p = j.progress || {};
        if (p.total) { prescanProg.max = p.total; prescanProg.value = p.done || 0; }
        prescanLabel.textContent = progressLabelText(p, "files");
      });
      if (jobFailed(job) || !job.result) {
        setMsg(extMsg, "Discovery failed: " + (formatDetail(job.error) || job.status), "err");
      } else {
        const res = job.result;
        const old = state.exts;
        const fresh = new Map();
        const defaults = new Set((state.settings.default_include_extensions || []).map((x) => {
          try { return normalizeExt(x); } catch (e) { return null; }
        }));
        const hist = res.age_histogram && typeof res.age_histogram === "object" ? res.age_histogram : null;
        const ageByExt = new Map();
        if (hist && Array.isArray(hist.by_ext)) {
          for (const r of hist.by_ext) if (r && typeof r.ext === "string") ageByExt.set(r.ext, r);
        }
        for (const x of res.extensions || []) {
          const ext = String(x.ext);
          const prev = old.get(ext);
          const item = {
            ext, count: Number(x.count) || 0, bytes: Number(x.bytes) || 0,
            selected: prev ? prev.selected : defaults.has(ext),
          };
          const a = ageByExt.get(ext);
          const mod = a ? clean7(a.modified) : null, cre = a ? clean7(a.created) : null;
          if (mod) item.mod = mod;
          if (cre) item.cre = cre;
          fresh.set(ext, item);
        }
        if (hist && typeof hist.created_supported === "boolean") {
          state.ageCreatedSupported = hist.created_supported;
          getStore().ageCreatedSupported = hist.created_supported;
        }
        state.ageServer = res.age_filter && typeof res.age_filter === "object" ? res.age_filter : null;
        state.exts = fresh;
        // Record in the module store even if the user has left this view meanwhile.
        getStore().exts = [...fresh.values()];
        persist();
        const psum = protectedSummary(res);
        state.protectedSum = psum; lastProtected = psum;
        drawProtected();
        if (psum.root !== null) {
          // The banner replaces the (empty) extension table; no "0 extensions" note.
          setMsg(extMsg, "");
        } else {
          let note = (res.total_files || 0) + " files, " + state.exts.size + " extensions.";
          if (psum.total) note += " " + protectedNote(psum.total) + ".";
          if (res.truncated) note += " The count was capped, so the list may be incomplete.";
          setMsg(extMsg, note, res.truncated ? "warn" : "ok");
        }
      }
    } catch (e) {
      setMsg(extMsg, e.message, "err");
    } finally {
      uiSetBusy(btnDiscover, false);
      prescanRow.classList.add("hidden");
      renderTable();
    }
  });

  extFilterInput.addEventListener("input", () => { state.filter = extFilterInput.value; renderTable(); });
  btnAll.addEventListener("click", () => { visibleExts().forEach((e) => { e.selected = true; }); renderTable(); });
  btnNone.addEventListener("click", () => { visibleExts().forEach((e) => { e.selected = false; }); renderTable(); });

  function setAddErr(text) {
    addErr.textContent = text || "";
    if (text) addInput.setAttribute("aria-invalid", "true");
    else addInput.removeAttribute("aria-invalid");
    addInput.setAttribute("aria-describedby", "sc-add-err");
  }

  btnAdd.addEventListener("click", () => {
    try {
      const ext = normalizeExt(addInput.value);
      const cur = state.exts.get(ext);
      if (cur) cur.selected = true;
      else state.exts.set(ext, { ext, count: 0, bytes: 0, selected: true });
      addInput.value = "";
      setAddErr("");
      setMsg(extMsg, "");
      renderTable();
    } catch (e) { setAddErr(e.message); }
  });
  addInput.addEventListener("keydown", (ev) => { if (ev.key === "Enter") btnAdd.click(); });

  allToggle.addEventListener("change", async () => {
    if (allToggle.checked) {
      const ok = await confirmDialog({
        title: "Sort all extensions?",
        body: "Every file type in the folder will be considered for sorting, including types you may not expect. " +
          "You still review every proposal before anything moves.",
        okText: "Sort all",
        tone: "warn",
      });
      state.allConfirmed = ok;
      allToggle.checked = ok;
    } else {
      state.allConfirmed = false;
    }
    renderTable();
  });

  // --- scan run ---
  function setBusy(b) {
    state.busy = b;
    btnCancel.disabled = !b;
    updateStart();
  }

  // ---- redraw from the module store (the single source of truth for jobs) ----
  let detailKey = null;
  let planKey = "";
  let lastScanText = "";
  let lastPlanText = "";

  function progressInto(prog, label, p, unit, idle) {
    if (p && p.total) { prog.max = p.total; prog.value = p.done || 0; }
    else prog.removeAttribute("value");
    label.textContent = p && (p.total || p.done) ? progressLabelText(p, unit) : idle;
  }

  function refreshScanUi() {
    const s = getStore();
    state.scanId = s.scanId;
    state.scanStarted = s.scanId != null;
    state.scanFailed = s.scanFailed;
    const running = s.scanStatus === "running";
    uiSetBusy(btnStart, running, "Scanning...");
    setBusy(running);
    scanRow.classList.toggle("hidden", !running);
    let text = "", kind = "";
    if (running) {
      const p = s.scanProgress || {};
      progressInto(scanProg, scanLabel, p, "files", "Scanning...");
      scanLabel.textContent = p.done ? p.done + " files" : "Scanning...";
      text = "Scan " + s.scanId + ": running" + (p.done ? " (" + p.done + " files)" : "");
    } else if (s.scanStatus === "completed") {
      text = "Scan " + s.scanId + " completed."; kind = "ok";
    } else if (s.scanStatus === "cancelled") {
      text = "Scan " + s.scanId + " cancelled."; kind = "warn";
    } else if (s.scanStatus === "failed") {
      text = "Scan failed: " + (s.scanError || "unknown error"); kind = "err";
    } else if (s.scanNotice) {
      text = s.scanNotice; kind = "warn";
    }
    if (text !== lastScanText) { lastScanText = text; setMsg(scanMsg, text, kind); }
    const wantDetail = s.scanId != null && ["completed", "cancelled", "selected", "unknown"].includes(s.scanStatus);
    const key = wantDetail ? s.scanId + ":" + s.scanStatus : null;
    if (key !== detailKey) {
      detailKey = key;
      if (key) { showScanDetail(s.scanId); loadPast(); }
      else scanDetail.replaceChildren();
    }
  }

  function refreshPlanUi() {
    const s = getStore();
    state.planDone = planFinishedFor(s);
    const running = s.planStatus === "running";
    const relevant = s.planScanId !== null && s.planScanId === s.scanId;
    uiSetBusy(btnPlan, running, "Planning...");
    planRow.classList.toggle("hidden", !running);
    let text = "", kind = "";
    if (running) {
      progressInto(planProg, planLabel, s.planProgress, "files", "Working...");
    } else if (relevant && s.planStatus === "failed") {
      text = "Planning failed: " + (s.planError || "unknown error"); kind = "err";
    } else if (s.planNotice && relevant) {
      text = s.planNotice; kind = "warn";
    }
    if (text !== lastPlanText) { lastPlanText = text; setMsg(clsMsg, text, kind); }
    const key = state.planDone ? "done:" + s.planScanId : "";
    if (key !== planKey) {
      planKey = key;
      if (key) showPlanResult(s.planResult || {});
      else planResult.replaceChildren();
    }
    btnPlan.disabled = s.scanId == null || s.scanStatus === "running" || running;
  }

  function refreshAll() {
    refreshScanUi();
    refreshPlanUi();
    updateStepper();
  }

  btnStart.addEventListener("click", async () => {
    setMsg(scanMsg, "");
    lastScanText = "";
    const body = buildScanRequest(state, currentOptions());   // always carries age_filter
    state.busy = true;
    updateStart();
    try {
      const started = await post("/api/scans", body, { quiet: true });
      if (started && started.age_filter && typeof started.age_filter === "object") {
        state.ageServer = started.age_filter;
        updateAgeUi();
      }
      beginScan(getStore(), started.scan_id, started.job_id);
      syncStore();
      persist();
      detailKey = null; planKey = "";
      watchJob("scan", started.job_id);
    } catch (e) {
      setMsg(scanMsg, e.message, "err");
    } finally {
      state.busy = false;
    }
    refreshAll();
  });

  btnCancel.addEventListener("click", async () => {
    const id = getStore().scanId;
    if (id == null) return;
    try { await post("/api/scans/" + encodeURIComponent(id) + "/cancel", {}); toast("Cancel requested."); }
    catch (e) { /* toast already shown */ }
  });

  // Picking a past scan: only the scan id changes; plan fields stay tied to their own scan.
  function selectScan(id) {
    const s = getStore();
    if (s.scanStatus === "running" || s.planStatus === "running") {
      toast("Wait for the running job to finish first.", "info");
      return;
    }
    if (s.scanId !== id) {
      s.scanId = id; s.scanJobId = null; s.scanStatus = "selected";
      s.scanFailed = false; s.scanError = ""; s.scanNotice = ""; s.scanProgress = null;
      persist();
    }
    detailKey = null;
    refreshAll();
  }

  async function showScanDetail(id) {
    try {
      const s = await get("/api/scans/" + encodeURIComponent(id), { quiet: true });
      const f = s.ext_filter || {};
      const partial = s.partial_bundle_count != null ? s.partial_bundle_count : 0;
      const af = s.age_filter && typeof s.age_filter === "object" ? s.age_filter : null;
      const ageOnScan = !!af && af.mode === "on";
      const rows = [
        ["Scan", String(s.id != null ? s.id : id)],
        ["Status", String(s.status)],
        ["Root", String(s.root_path != null ? s.root_path : "")],
        ["Filter", f.mode === "all" ? "All extensions" : (f.extensions || []).map(extLabel).join(", ")],
      ];
      if (ageOnScan) rows.push(["Age and date", String(af.summary || "")]);
      const dl = h("dl", { class: "kv" });
      for (const [k, v] of rows) {
        const dd = h("dd", k === "Status" ? null : { class: k === "Root" ? "cell-path" : null, text: v });
        if (k === "Status") dd.append(statusPill(v));
        dl.append(h("dt", { text: k }), dd);
      }
      const tileList = [
        tile("Files recorded", String(s.file_count != null ? s.file_count : "")),
        tile("Filtered out (not selected)", String(s.filtered_count != null ? s.filtered_count : 0)),
      ];
      const ageLeft = Number(s.age_filtered_count) || 0;
      if (ageOnScan || ageLeft > 0) tileList.push(tile("Left out by age/date", String(ageLeft)));
      tileList.push(tile("Bundles with partial selection", String(partial), Number(partial) > 0));
      const psum = protectedSummary(s);
      if (s.protected_total !== undefined || psum.total > 0) {
        const pt = h("div", { class: "sc-tile" + (psum.total > 0 ? " sc-tile-warn" : "") },
          h("span", { class: "sc-tile-value num", text: String(psum.total) }),
          h("span", { class: "sc-tile-label", text: "Skipped as protected" }));
        tileList.push(pt);
      }
      const nodes = [];
      const rb = rootBannerEl(psum);
      if (rb) nodes.push(rb);
      nodes.push(h("div", { class: "sc-tiles" }, ...tileList), dl);
      const pl = protectedListEl(psum);
      if (pl) nodes.push(pl);
      if (ageOnScan && tzMismatch(af)) {
        nodes.push(h("p", { class: "msg warn",
          text: "The calendar dates this scan used differ from the same dates in your browser's time zone. " +
            "Dates are read in the time zone of the computer running File Sorter." }));
      }
      scanDetail.replaceChildren(...nodes);
    } catch (e) {
      scanDetail.replaceChildren(h("p", { class: "msg err", text: e.message }));
    }
  }

  async function loadPast() {
    let list = [];
    try {
      const r = await get("/api/scans", { quiet: true });
      list = Array.isArray(r) ? r : (r.items || r.scans || []);
    } catch (e) { /* 401 banner already shown */ }
    pastBody.classList.remove("skeleton-table");
    pastBody.removeAttribute("aria-busy");
    pastBody.replaceChildren(...list.map((s) => {
      const b = h("button", { type: "button", class: "secondary btn-sm", text: "Select", "aria-label": "Select scan " + s.id });
      b.addEventListener("click", () => selectScan(s.id));
      const rootText = String(s.root_path || "");
      return h("tr", null,
        h("td", { "data-label": "ID", text: String(s.id) }),
        h("td", { "data-label": "Root", class: "cell-path", title: rootText, text: rootText }),
        h("td", { "data-label": "Status" }, statusPill(s.status)),
        h("td", { "data-label": "Files", class: "num", text: String(s.file_count ?? "") }),
        h("td", { "data-label": "Action" }, b));
    }));
    pastWrap.classList.toggle("hidden", list.length === 0);
    pastEmpty.classList.toggle("hidden", list.length !== 0);
  }

  // --- classification ---
  function selectedProvider() {
    return state.providers.find((p) => p.name === provSel.value);
  }

  function updateProviderUi() {
    const p = selectedProvider();
    const remote = !!p && p.is_local === false;
    remoteWarn.classList.toggle("hidden", !remote);
    claudeRow.classList.toggle("hidden", !(p && p.name === "claude_cli"));
    modelCustom.classList.toggle("hidden", modelSel.value !== "__custom__" || !(p && p.name === "claude_cli"));
    if (p && !p.available && p.reason) setMsg(provInfo, p.name + " unavailable: " + p.reason +
      (p.flags_missing && p.flags_missing.length ? " (missing flags: " + p.flags_missing.join(", ") + ")" : ""), "warn");
    else setMsg(provInfo, "");
  }

  function fillProviders() {
    const allowRemote = !!state.settings.allow_remote_ai;
    provSel.replaceChildren();
    let anyRemoteBlocked = false;
    const list = state.providers.length ? state.providers : [{ name: "rules", is_local: true, available: true }];
    for (const p of list) {
      const remoteBlocked = p.is_local === false && !allowRemote;
      if (remoteBlocked) anyRemoteBlocked = true;
      const o = h("option", { value: p.name, text: p.name + (p.is_local === false ? " (remote)" : "") });
      if (!p.available || remoteBlocked) o.disabled = true;
      provSel.append(o);
    }
    remoteOff.classList.toggle("hidden", !anyRemoteBlocked);
    const st = getStore();
    const want = st.provider || state.settings.provider || "rules";
    const opt = [...provSel.options].find((o) => o.value === want && !o.disabled);
    provSel.value = opt ? want : "rules";

    const cli = list.find((p) => p.name === "claude_cli") || {};
    const presets = (cli.models_presets && cli.models_presets.length) ? cli.models_presets : MODEL_PRESETS;
    modelSel.replaceChildren(...presets.map((m) => h("option", { value: m, text: m })),
      h("option", { value: "__custom__", text: "Custom..." }));
    const m = st.model || state.settings.claude_model;
    if (m && presets.includes(m)) modelSel.value = m;
    else if (m) { modelSel.value = "__custom__"; modelCustom.value = m; }
    const efforts = (cli.efforts && cli.efforts.length) ? cli.efforts : EFFORTS;
    effortSel.replaceChildren(...efforts.map((x) => h("option", { value: x, text: x })));
    const eff = st.effort || state.settings.claude_effort;
    if (eff && efforts.includes(eff)) effortSel.value = eff;
    updateProviderUi();
  }

  provSel.addEventListener("change", () => { updateProviderUi(); syncStore(); });
  modelSel.addEventListener("change", () => { updateProviderUi(); syncStore(); });
  effortSel.addEventListener("change", () => syncStore());

  btnPlan.addEventListener("click", async () => {
    if (state.scanId == null) return;
    setMsg(clsMsg, "");
    planResult.replaceChildren();
    const p = selectedProvider() || { name: provSel.value };
    const body = { provider: p.name };
    if (p.name === "claude_cli") {
      const model = modelSel.value === "__custom__" ? modelCustom.value.trim() : modelSel.value;
      if (!isValidModel(model)) { setMsg(clsMsg, "Model id is not valid.", "err"); return; }
      body.model = model;
      body.effort = effortSel.value;
    }
    uiSetBusy(btnPlan, true, "Planning...");
    lastPlanText = "";
    planKey = "";
    try {
      const started = await post("/api/scans/" + encodeURIComponent(state.scanId) + "/plan", body, { quiet: true });
      beginPlan(getStore(), started.job_id);
      persist();
      watchJob("plan", started.job_id);
    } catch (e) {
      const msg = e.status === 409 ? "Cannot plan: " + e.message : e.message;
      setMsg(clsMsg, msg, "err");
    }
    uiSetBusy(btnPlan, false);
    refreshAll();
  });

  function showPlanResult(r) {
    const nodes = [];
    const tiles = [];
    if (r.provider_used) tiles.push(tile("Provider used", String(r.provider_used)));
    if (r.proposal_count != null) tiles.push(tile("Proposals", String(r.proposal_count)));
    if (r.fallback_count != null) tiles.push(tile("Rules fallback", String(r.fallback_count)));
    nodes.push(h("p", { class: "msg ok", text: "Plan complete." }));
    if (tiles.length) nodes.push(h("div", { class: "sc-tiles" }, ...tiles));
    if (r.fallback_count > 0) {
      nodes.push(h("p", { class: "msg warn", text: r.fallback_count + " file(s) were classified by the offline rules instead of the selected provider." }));
    }
    const warns = Array.isArray(r.warnings) ? r.warnings : [];
    if (warns.length) {
      const ul = h("ul");
      for (const w of warns) ul.append(h("li", { text: String(w) }));
      nodes.push(h("div", { class: "msg warn" }, h("strong", { text: "Warnings" }), ul));
    }
    nodes.push(h("p", null, h("a", { href: "#/review", class: "button-like", text: "Go to Review" })));
    planResult.replaceChildren(...nodes);
  }

  // ---------- init ----------
  {
    const sk = skeletonRows(5, 3);
    pastBody.replaceChildren(...sk.children);
    pastBody.classList.add("skeleton-table");
    pastBody.setAttribute("aria-busy", "true");
  }
  renderTable();
  loadPast();
  // Restore job panels from the store and resume tracking anything still unfinished.
  refreshAll();
  {
    const st = getStore();
    if (st.scanStatus === "running" && st.scanJobId) watchJob("scan", st.scanJobId);
    if (st.planStatus === "running" && st.planJobId) watchJob("plan", st.planJobId);
  }
  const [settings, providers] = await Promise.all([
    get("/api/settings", { quiet: true }).catch(() => ({})),
    get("/api/providers", { quiet: true }).catch(() => []),
  ]);
  state.settings = settings || {};
  state.providers = Array.isArray(providers) ? providers : (providers.items || []);
  fillProviders();
  syncStore();
}
