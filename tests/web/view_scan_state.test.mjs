// Node test for the persistent scan state of js/view-scan.js (store round-trip, job merge).
// Run: node tests/web/view_scan_state.test.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL, fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const jsDir = path.resolve(here, "../../src/filesorter/web/static/js");
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "scstate-"));
fs.copyFileSync(path.join(jsDir, "api.js"), path.join(tmp, "api.mjs"));
fs.writeFileSync(path.join(tmp, "ui.mjs"),
  "export const emptyState = () => null; export const skeletonRows = () => null;\n" +
  "export const setBusy = () => null; export const confirmDialog = async () => true;\n");
const src = fs.readFileSync(path.join(jsDir, "view-scan.js"), "utf8")
  .replace('"/js/api.js"', '"./api.mjs"').replace('"/js/ui.js"', '"./ui.mjs"');
fs.writeFileSync(path.join(tmp, "view-scan.mjs"), src);
const m = await import(pathToFileURL(path.join(tmp, "view-scan.mjs")).href);

function fakeStorage(init) {
  const data = new Map(Object.entries(init || {}));
  return {
    data,
    getItem: (k) => (data.has(k) ? data.get(k) : null),
    setItem: (k, v) => { data.set(k, String(v)); },
  };
}
const throwing = (which) => ({
  getItem() { if (which !== "set") throw new Error("denied"); return null; },
  setItem() { if (which !== "get") throw new Error("quota"); },
});

assert.equal(m.STATE_KEY, "fs-scan-state-v1");

// ---- round trip
{
  const s = m.defaultState();
  s.root = "C:\\Users\\x\\Downloads";
  s.includeHidden = false;
  s.maxDepth = "3";
  s.excludeGlobs = "*.tmp, build";
  s.exts = [{ ext: ".pdf", count: 4, bytes: 100, selected: true }, { ext: "", count: 1, bytes: 5, selected: false }];
  s.allConfirmed = true; s.sortAll = true;
  s.scanId = 12; s.scanJobId = "job-s"; s.scanStatus = "running"; s.scanProgress = { done: 10, total: 0 };
  s.planScanId = 12; s.planJobId = "job-p"; s.planStatus = "running";
  s.provider = "claude_cli"; s.model = "claude-sonnet-5-5"; s.effort = "medium";
  const st = fakeStorage();
  assert.equal(m.saveState(st, s), true);
  const back = m.loadState(st);
  assert.deepEqual(back, s);
  assert.ok(!/token|csrf/i.test(st.data.get(m.STATE_KEY)), "nothing secret stored");
}

// ---- invalid inputs are ignored
{
  const def = m.defaultState();
  assert.deepEqual(m.loadState(null), def);
  assert.deepEqual(m.loadState(fakeStorage()), def);
  assert.deepEqual(m.loadState(fakeStorage({ [m.STATE_KEY]: "{not json" })), def);
  assert.deepEqual(m.loadState(fakeStorage({ [m.STATE_KEY]: JSON.stringify({ v: 99, root: "x" }) })), def);
  assert.deepEqual(m.loadState(fakeStorage({ [m.STATE_KEY]: JSON.stringify([1, 2]) })), def);
  assert.deepEqual(m.loadState(fakeStorage({ [m.STATE_KEY]: "x".repeat(500000) })), def);
  // wrong field types fall back to defaults instead of leaking through
  const weird = m.loadState(fakeStorage({ [m.STATE_KEY]: JSON.stringify({
    v: 1, root: 5, scanId: "7", exts: "no", scanStatus: "bogus", scanJobId: { a: 1 }, planResult: "x" }) }));
  assert.equal(weird.root, "");
  assert.equal(weird.scanId, null);
  assert.deepEqual(weird.exts, []);
  assert.equal(weird.scanStatus, "idle");
  assert.equal(weird.planResult, null);
  // running without a job id cannot be tracked
  const orphan = m.loadState(fakeStorage({ [m.STATE_KEY]: JSON.stringify({ v: 1, scanId: 3, scanStatus: "running" }) }));
  assert.equal(orphan.scanStatus, "unknown");
}

// ---- storage that throws
{
  assert.deepEqual(m.loadState(throwing("get")), m.defaultState());
  assert.equal(m.saveState(throwing("set"), m.defaultState()), false);
  assert.equal(m.saveState(null, m.defaultState()), false);
  const huge = m.defaultState();
  huge.root = "r"; huge.excludeGlobs = "g".repeat(4000);
  huge.exts = Array.from({ length: 5000 }, (_, i) => ({ ext: "." + i, count: 1, bytes: 1, selected: true }));
  const st = fakeStorage();
  assert.equal(m.saveState(st, huge), true);                      // capped, not dropped
  assert.ok(m.loadState(st).exts.length <= 3000);
}

// ---- job merge: scan running -> completed
{
  const s = m.beginScan(m.defaultState(), 5, "j1");
  assert.equal(s.scanStatus, "running");
  m.mergeJobUpdate(s, "scan", { status: "running", progress: { done: 40, total: 0 } }, "j1");
  assert.equal(s.scanStatus, "running");
  assert.deepEqual(s.scanProgress, { done: 40, total: 0 });
  assert.equal(s.scanJobId, "j1");
  m.mergeJobUpdate(s, "scan", { status: "completed", progress: { done: 90, total: 90 }, result: {} }, "j1");
  assert.equal(s.scanStatus, "completed");
  assert.equal(s.scanJobId, null);
  assert.equal(s.scanFailed, false);
  assert.equal(s.scanProgress, null);
  // an update for a superseded job is ignored
  m.beginScan(s, 6, "j2");
  m.mergeJobUpdate(s, "scan", { status: "failed", error: "old" }, "j1");
  assert.equal(s.scanStatus, "running");
  assert.equal(s.scanId, 6);
  assert.equal(s.planStatus, "idle");
}

// ---- job merge: plan completed keeps only the summary
{
  const s = m.beginScan(m.defaultState(), 5, "j1");
  m.mergeJobUpdate(s, "scan", { status: "completed" }, "j1");
  m.beginPlan(s, "p1");
  assert.equal(s.planScanId, 5);
  assert.equal(s.planStatus, "running");
  assert.equal(m.planFinishedFor(s), false);
  m.mergeJobUpdate(s, "plan", { status: "completed", result: {
    provider_used: "rules", fallback_count: 2, proposal_count: 30, warnings: ["w1", 7], extra: "dropped" } }, "p1");
  assert.equal(s.planStatus, "completed");
  assert.equal(s.planJobId, null);
  assert.deepEqual(s.planResult, { provider_used: "rules", fallback_count: 2, proposal_count: 30, warnings: ["w1", "7"] });
  assert.equal(m.planFinishedFor(s), true);
  s.scanId = 9;                                  // another scan selected: plan belongs to scan 5
  assert.equal(m.planFinishedFor(s), false);
  // a restored finished state survives a round trip
  const st = fakeStorage();
  s.scanId = 5;
  m.saveState(st, s);
  assert.equal(m.planFinishedFor(m.loadState(st)), true);
}

// ---- job merge: failed and cancelled
{
  const s = m.beginScan(m.defaultState(), 1, "j");
  m.mergeJobUpdate(s, "scan", { status: "failed", error: "disk on fire" }, "j");
  assert.equal(s.scanStatus, "failed");
  assert.equal(s.scanFailed, true);
  assert.equal(s.scanError, "disk on fire");
  assert.equal(s.scanJobId, null);
  m.beginScan(s, 2, "k");
  m.mergeJobUpdate(s, "scan", { status: "cancelled" }, "k");
  assert.equal(s.scanStatus, "cancelled");
  assert.equal(s.scanFailed, false);
  m.beginPlan(s, "pp");
  m.mergeJobUpdate(s, "plan", { status: "failed", error: { message: "bad provider" } }, "pp");
  assert.equal(s.planStatus, "failed");
  assert.equal(s.planError, "bad provider");
}

// ---- 404 / lost connection clears the stale job id
{
  const s = m.beginScan(m.defaultState(), 3, "gone");
  m.mergeJobError(s, "scan", "gone", { status: 404 });
  assert.equal(s.scanJobId, null);
  assert.equal(s.scanStatus, "unknown");
  assert.equal(s.scanNotice, m.STALE_JOB_MSG);
  assert.match(m.STALE_JOB_MSG, /no longer knows this job; check Past scans or start again/);
  assert.equal(s.scanId, 3);                     // the scan itself is kept
  m.beginPlan(s, "pgone");
  m.mergeJobError(s, "plan", "pgone", new Error("net"));
  assert.equal(s.planJobId, null);
  assert.equal(s.planNotice, m.LOST_JOB_MSG);
  // not the current job: untouched
  m.beginPlan(s, "new");
  m.mergeJobError(s, "plan", "old", { status: 404 });
  assert.equal(s.planJobId, "new");
  assert.equal(s.planStatus, "running");
}

// ---- existing helpers still behave
assert.equal(m.normalizeExt("PDF"), ".pdf");
assert.equal(m.startEnabled({ root: "x", allConfirmed: false, exts: new Map([[".a", { selected: true }]]) }), true);
assert.equal(m.startEnabled({ root: " ", allConfirmed: true, exts: new Map() }), false);
assert.deepEqual(m.buildExtFilter({ allConfirmed: true, exts: new Map() }), { mode: "all", extensions: [] });

// ---- folder picker response -> UI decision
{
  const a = m.pickResultAction({ path: "C:\Data\Pics", cancelled: false, ok: true, reasons: [] });
  assert.deepEqual(a, { type: "picked", path: "C:\Data\Pics" });
  assert.deepEqual(m.pickResultAction({ path: null, cancelled: true, ok: false, reasons: [] }), { type: "cancelled" });
  const r = m.pickResultAction({ path: null, cancelled: false, ok: false, reasons: ["inside app home", "reserved"] });
  assert.equal(r.type, "refused");
  assert.equal(r.message, "Folder refused: inside app home reserved");
  assert.equal(m.pickResultAction({ ok: false, cancelled: false }).message, "Folder refused: not allowed");
  // ok without a usable path is never accepted
  assert.equal(m.pickResultAction({ ok: true, path: "  ", cancelled: false, reasons: [] }).type, "refused");
  assert.equal(m.pickResultAction({ ok: true, path: null, cancelled: false }).type, "refused");
  // error shapes: server message is passed through, otherwise a generic hint
  const e409 = m.pickResultAction(null, { status: 409, message: "A folder window is already open." });
  assert.deepEqual(e409, { type: "error", message: "A folder window is already open." });
  assert.equal(m.pickResultAction(null, { status: 503 }).type, "error");
  assert.match(m.pickResultAction(null, new Error("")).message, /Type the folder path/);
  assert.equal(m.pickResultAction(null).type, "error");
  assert.equal(m.pickResultAction("junk").type, "error");
  assert.equal(m.pickResultAction(undefined, undefined).type, "error");
  assert.ok(m.PICK_HINT.includes("taskbar"));
}

// =====================================================================================
// Age and date filter: pure helpers, state v1 -> v2, request bodies
// =====================================================================================
const NOW = new Date(2026, 10, 28, 12, 0, 0).getTime();            // 28 Nov 2026 12:00 local
const ageState = (over) => Object.assign(m.defaultState(), { exts: new Map() }, over);
const withAge = (over) => ageState(Object.assign({ ageOn: true }, over));
const OFF = { mode: "off", time_field: "modified", older_than: null, newer_than: null, date_from: null, date_to: null };

// ---- state version and migration
{
  assert.equal(m.STATE_VERSION, 2);
  assert.equal(m.STATE_KEY, "fs-scan-state-v1");               // the key never changes
  const v1 = { v: 1, root: "C:\\r", includeHidden: false, maxDepth: "2", excludeGlobs: "*.tmp",
    exts: [{ ext: ".pdf", count: 3, bytes: 9, selected: true }], allConfirmed: false, rootValid: true,
    scanId: 4, scanStatus: "completed", provider: "rules" };
  const back = m.loadState(fakeStorage({ [m.STATE_KEY]: JSON.stringify(v1) }));
  assert.equal(back.v, 2);
  assert.equal(back.root, "C:\\r");
  assert.equal(back.includeHidden, false);
  assert.equal(back.maxDepth, "2");
  assert.deepEqual(back.exts, [{ ext: ".pdf", count: 3, bytes: 9, selected: true }]);
  assert.equal(back.scanId, 4);
  assert.equal(back.scanStatus, "completed");
  assert.equal(back.ageOn, false);
  assert.equal(back.agePreset, "");
  assert.equal(back.ageCreatedSupported, null);
  // a v1 object smuggling age fields is migrated as "age off"
  const sneaky = m.sanitizeState({ v: 1, root: "x", ageOn: true, agePreset: "30d" });
  assert.equal(sneaky.ageOn, false);
  assert.equal(m.migrateState({ v: 3 }), null);
  assert.equal(m.migrateState(null), null);
  assert.equal(m.migrateState([1]), null);
}

// ---- v2 round trip incl. per-extension age arrays
{
  const s = m.defaultState();
  s.root = "D:\\data";
  s.ageOn = true; s.ageField = "created"; s.agePreset = "custom"; s.ageCustomValue = "45"; s.ageCustomUnit = "weeks";
  s.ageNewerOn = true; s.ageNewerValue = "3"; s.ageNewerUnit = "years"; s.ageFrom = "2020-01-02"; s.ageTo = "2024-12-31";
  s.ageCreatedSupported = true;
  s.exts = [{ ext: ".pdf", count: 7, bytes: 1, selected: true, mod: [0, 1, 2, 3, 4, 5, 6], cre: [7, 6, 5, 4, 3, 2, 1] }];
  const st = fakeStorage();
  assert.equal(m.saveState(st, s), true);
  assert.deepEqual(m.loadState(st), s);
  assert.equal(JSON.parse(st.data.get(m.STATE_KEY)).v, 2);
}

// ---- garbage age fields are sanitized
{
  const g = m.loadState(fakeStorage({ [m.STATE_KEY]: JSON.stringify({
    v: 2, root: "x", ageOn: "yes", ageField: "accessed", agePreset: "5y", ageCustomValue: "1.5", ageCustomUnit: "fortnights",
    ageNewerOn: 1, ageNewerValue: "-3", ageNewerUnit: 7, ageFrom: "2025-2-3", ageTo: "<script>", ageCreatedSupported: "no",
    exts: [
      { ext: ".a", count: 1, bytes: 1, selected: true, mod: [1, 2, 3], cre: "x" },
      { ext: ".b", count: 1, bytes: 1, selected: false, mod: [0, 0, 0, 0, 0, 0, -1], cre: [0, 0, 0, 0, 0, 0, 1.5] },
      { ext: ".c", count: 1, bytes: 1, selected: false, mod: [0, 0, 0, 0, 0, 0, 2], cre: [1, 1, 1, 1, 1, 1, 1] },
    ] }) }));
  assert.equal(g.root, "x");
  assert.equal(g.ageOn, false);
  assert.equal(g.ageField, "modified");
  assert.equal(g.agePreset, "");
  assert.equal(g.ageCustomValue, "");
  assert.equal(g.ageCustomUnit, "days");
  assert.equal(g.ageNewerOn, false);
  assert.equal(g.ageNewerValue, "");
  assert.equal(g.ageNewerUnit, "days");
  assert.equal(g.ageFrom, "");
  assert.equal(g.ageTo, "");
  assert.equal(g.ageCreatedSupported, null);
  assert.deepEqual(g.exts[0], { ext: ".a", count: 1, bytes: 1, selected: true });
  assert.deepEqual(g.exts[1], { ext: ".b", count: 1, bytes: 1, selected: false });
  assert.deepEqual(g.exts[2].mod, [0, 0, 0, 0, 0, 0, 2]);
  // oversized / corrupt state is still ignored; histogram arrays are dropped before the state is
  const def = m.defaultState();
  assert.deepEqual(m.loadState(fakeStorage({ [m.STATE_KEY]: JSON.stringify({ v: 2, pad: "x".repeat(500000) }) })), def);
  const big = m.defaultState();
  big.root = "r";
  big.exts = Array.from({ length: 3000 }, (_, i) => ({ ext: "." + i, count: 123456789, bytes: 123456789012, selected: true,
    mod: [100000, 100000, 100000, 100000, 100000, 100000, 100000], cre: [100000, 100000, 100000, 100000, 100000, 100000, 100000] }));
  const st = fakeStorage();
  assert.equal(m.saveState(st, big), true);
  assert.ok(st.data.get(m.STATE_KEY).length <= 400000);
  assert.equal(m.loadState(st).exts.length, 3000);
}

// ---- buildAgeFilter
{
  assert.deepEqual(m.buildAgeFilter(ageState({})), OFF);
  assert.deepEqual(m.buildAgeFilter(ageState({ ageOn: false, agePreset: "30d" })), OFF);   // off wins
  assert.deepEqual(m.buildAgeFilter(null), OFF);
  const on = (over) => m.buildAgeFilter(withAge(over), -120);
  assert.deepEqual(on({ agePreset: "30d" }), { mode: "on", time_field: "modified", older_than: { value: 30, unit: "days" },
    newer_than: null, date_from: null, date_to: null, client_utc_offset_min: -120 });
  assert.deepEqual(on({ agePreset: "6m" }).older_than, { value: 6, unit: "months" });
  assert.deepEqual(on({ agePreset: "2y" }).older_than, { value: 2, unit: "years" });
  assert.deepEqual(on({ agePreset: "custom", ageCustomValue: "12", ageCustomUnit: "weeks" }).older_than, { value: 12, unit: "weeks" });
  assert.deepEqual(on({ ageNewerOn: true, ageNewerValue: "10", ageNewerUnit: "days" }).newer_than, { value: 10, unit: "days" });
  assert.equal(on({ ageNewerOn: false, ageNewerValue: "10" }).newer_than, null);
  const range = on({ ageFrom: "2024-01-01", ageTo: "2024-06-30" });
  assert.equal(range.date_from, "2024-01-01");
  assert.equal(range.date_to, "2024-06-30");
  assert.equal(range.older_than, null);
  assert.equal(on({ agePreset: "90d", ageField: "created" }).time_field, "created");
  assert.equal(on({ agePreset: "90d", ageField: "bogus" }).time_field, "modified");
  // default offset is the browser's
  assert.equal(m.buildAgeFilter(withAge({ agePreset: "30d" })).client_utc_offset_min, -new Date().getTimezoneOffset() || 0);
  // an unparseable amount is never dropped: it goes out as null so the server answers 422
  assert.equal(on({ agePreset: "custom", ageCustomValue: "" }).older_than.value, null);
}

// ---- ageSpecErrors
{
  const errs = (over, now) => m.ageSpecErrors(withAge(over), now === undefined ? NOW : now);
  assert.deepEqual(m.ageSpecErrors(ageState({}), NOW), []);                      // off: never an error
  assert.deepEqual(m.ageSpecErrors(ageState({ ageOn: false, ageFrom: "garbage" }), NOW), []);
  assert.deepEqual(m.ageSpecErrors(null), []);
  assert.deepEqual(errs({ agePreset: "30d" }), []);
  assert.deepEqual(errs({ agePreset: "custom", ageCustomValue: "5", ageCustomUnit: "years" }), []);
  assert.equal(errs({}).length, 1);                                               // on without any condition
  assert.match(errs({})[0], /at least one condition/);
  assert.ok(errs({ agePreset: "custom", ageCustomValue: "0" }).length >= 1);
  assert.ok(errs({ agePreset: "custom", ageCustomValue: "-3" }).length >= 1);
  assert.ok(errs({ agePreset: "custom", ageCustomValue: "1.5" }).length >= 1);
  assert.ok(errs({ agePreset: "custom", ageCustomValue: "abc" }).length >= 1);
  assert.ok(errs({ agePreset: "custom", ageCustomValue: "" }).length >= 1);
  assert.deepEqual(errs({ agePreset: "custom", ageCustomValue: "18250", ageCustomUnit: "days" }), []);
  assert.match(errs({ agePreset: "custom", ageCustomValue: "18251", ageCustomUnit: "days" })[0], /at most 18250/);
  assert.match(errs({ agePreset: "custom", ageCustomValue: "2601", ageCustomUnit: "weeks" })[0], /at most 2600/);
  assert.match(errs({ agePreset: "custom", ageCustomValue: "601", ageCustomUnit: "months" })[0], /at most 600/);
  assert.match(errs({ agePreset: "custom", ageCustomValue: "51", ageCustomUnit: "years" })[0], /at most 50/);
  assert.ok(errs({ agePreset: "custom", ageCustomValue: "5", ageCustomUnit: "hours" }).length >= 1);
  assert.ok(errs({ ageNewerOn: true, ageNewerValue: "0" }).length >= 1);
  // dates
  assert.deepEqual(errs({ ageFrom: "2024-01-01", ageTo: "2024-01-01" }), []);
  assert.match(errs({ ageFrom: "2024-02-01", ageTo: "2024-01-01" })[0], /From date must not be after/);
  assert.ok(errs({ ageFrom: "2025-02-30" }).length >= 1);
  assert.ok(errs({ ageFrom: "2025-1-1" }).length >= 1);
  assert.ok(errs({ ageFrom: "1979-12-31" }).length >= 1);
  assert.ok(errs({ ageTo: "2100-01-01" }).length >= 1);
  assert.deepEqual(errs({ ageFrom: "1980-01-01", ageTo: "2099-12-31" }), []);
  assert.match(errs({ ageFrom: "2027-01-01" })[0], /future/);                    // from-date after "now"
  // contradictions
  assert.match(errs({ agePreset: "30d", ageNewerOn: true, ageNewerValue: "30", ageNewerUnit: "days" })[0], /contradict/);
  assert.match(errs({ agePreset: "2y", ageNewerOn: true, ageNewerValue: "1", ageNewerUnit: "years" })[0], /contradict/);
  assert.match(errs({ agePreset: "90d", ageNewerOn: true, ageNewerValue: "30", ageNewerUnit: "days" })[0], /contradict/);
  assert.match(errs({ agePreset: "1y", ageNewerOn: true, ageNewerValue: "30", ageNewerUnit: "days" })[0], /contradict/);
  // a real band: older than 1 year but newer than 2 years / older than 30 days but newer than 1 year
  assert.deepEqual(errs({ agePreset: "1y", ageNewerOn: true, ageNewerValue: "2", ageNewerUnit: "years" }), []);
  assert.deepEqual(errs({ agePreset: "30d", ageNewerOn: true, ageNewerValue: "1", ageNewerUnit: "years" }), []);
  // older than 1 year but From date inside the last year: empty band
  assert.match(errs({ agePreset: "1y", ageFrom: "2026-06-01" })[0], /cannot match any file/);
  // created option while the server says it is not available
  assert.ok(errs({ agePreset: "30d", ageField: "created", ageCreatedSupported: false }).length === 1);
  assert.deepEqual(errs({ agePreset: "30d", ageField: "created", ageCreatedSupported: true }), []);
  // startEnabled also needs a valid age spec
  const base = { root: "x", allConfirmed: true, exts: new Map() };
  assert.equal(m.startEnabled(Object.assign({}, withAge({ agePreset: "30d" }), base)), true);
  assert.equal(m.startEnabled(Object.assign({}, withAge({ agePreset: "custom", ageCustomValue: "0" }), base)), false);
  assert.equal(m.startEnabled(Object.assign({}, withAge({}), base)), false);
  assert.equal(m.startEnabled(Object.assign({}, ageState({ ageOn: false, ageFrom: "bad" }), base)), true);
}

// ---- cut-offs (calendar clamping) and summaries
{
  const at = (y, mo, d) => new Date(y, mo - 1, d, 12, 0, 0).getTime();
  const day = (ms) => { const d = new Date(ms); return [d.getFullYear(), d.getMonth() + 1, d.getDate()]; };
  assert.deepEqual(day(m.ageCutoffMs(at(2026, 3, 31), { value: 1, unit: "months" })), [2026, 2, 28]);
  assert.deepEqual(day(m.ageCutoffMs(at(2024, 3, 31), { value: 1, unit: "months" })), [2024, 2, 29]);
  assert.deepEqual(day(m.ageCutoffMs(at(2024, 2, 29), { value: 1, unit: "years" })), [2023, 2, 28]);
  assert.deepEqual(day(m.ageCutoffMs(at(2026, 1, 15), { value: 2, unit: "months" })), [2025, 11, 15]);
  assert.equal(m.ageCutoffMs(NOW, { value: 2, unit: "weeks" }), NOW - 14 * 86400000);

  assert.equal(m.describeAgeLocal(ageState({}), NOW), "No age or date restriction.");
  assert.equal(m.describeAgeLocal(OFF, NOW), "No age or date restriction.");
  assert.equal(m.describeAgeLocal(withAge({ agePreset: "1y" }), NOW),
    "Only files last modified before 28 Nov 2025 will be sorted or quarantined. " +
    "All other files are left untouched. (The exact cut-off is fixed when the scan starts.)");
  assert.match(m.describeAgeLocal(withAge({ agePreset: "6m", ageField: "created" }), NOW), /^Only files created before 28 May 2026 will be sorted/);
  assert.match(m.describeAgeLocal(withAge({ ageNewerOn: true, ageNewerValue: "1", ageNewerUnit: "years" }), NOW), /on or after 28 Nov 2025 will/);
  assert.match(m.describeAgeLocal(withAge({ ageFrom: "2024-01-05", ageTo: "2024-06-30" }), NOW),
    /last modified on or after 5 Jan 2024 and on or before 30 Jun 2024 will be sorted/);
  assert.match(m.describeAgeLocal(withAge({ agePreset: "30d", ageNewerOn: true, ageNewerValue: "1", ageNewerUnit: "years" }), NOW),
    /before 29 Oct 2026 and on or after 28 Nov 2025/);
  assert.equal(m.describeAgeLocal(withAge({}), NOW), "");                         // nothing valid to describe
  assert.equal(m.summarizeAgeSpec, m.describeAgeLocal);
  // a built request object is accepted too
  assert.match(m.describeAgeLocal(m.buildAgeFilter(withAge({ agePreset: "90d" })), NOW), /before 30 Aug 2026/);
}

// ---- histogram helpers
{
  const hist = { reference: "2026-11-28T12:00:00Z", buckets: ["unknown", "lt_30d", "d30_90d", "d90d_6m", "m6_1y", "y1_2y", "gt_2y"], created_supported: true,
    by_ext: [
      { ext: ".pdf", modified: [1, 2, 3, 4, 5, 6, 7], created: [0, 0, 0, 0, 0, 0, 9] },
      { ext: ".jpg", modified: [0, 10, 20, 30, 40, 50, 60], created: [10, 10, 10, 10, 10, 10, 10] },
      { ext: "", modified: [0, 0, 0, 0, 0, 0, 1], created: [0, 0, 0, 0, 0, 0, 1] },
      { ext: ".bad", modified: [1, 2], created: null },
    ] };
  assert.deepEqual(m.bucketRow(hist, "modified", null), [1, 12, 23, 34, 45, 56, 68]);
  assert.deepEqual(m.bucketRow(hist, "modified", new Set([".pdf"])), [1, 2, 3, 4, 5, 6, 7]);
  assert.deepEqual(m.bucketRow(hist, "modified", [".pdf", ""]), [1, 2, 3, 4, 5, 6, 8]);
  assert.deepEqual(m.bucketRow(hist, "created", new Set([".pdf"])), [0, 0, 0, 0, 0, 0, 9]);
  assert.deepEqual(m.bucketRow(hist, "modified", new Set()), [0, 0, 0, 0, 0, 0, 0]);
  assert.deepEqual(m.bucketRow(null, "modified", null), [0, 0, 0, 0, 0, 0, 0]);
  // unknown dates are never counted as "older"
  assert.equal(m.presetCount(hist, "modified", "30d", null), 23 + 34 + 45 + 56 + 68);
  assert.equal(m.presetCount(hist, "modified", "90d", null), 34 + 45 + 56 + 68);
  assert.equal(m.presetCount(hist, "modified", "6m", null), 45 + 56 + 68);
  assert.equal(m.presetCount(hist, "modified", "1y", null), 56 + 68);
  assert.equal(m.presetCount(hist, "modified", "2y", null), 68);
  assert.equal(m.presetCount(hist, "modified", "2y", new Set([".pdf"])), 7);
  assert.equal(m.presetCount(hist, "modified", "30d", new Set([".pdf"])), 3 + 4 + 5 + 6 + 7);
  assert.equal(m.presetCount(hist, "created", "1y", new Set([".pdf"])), 9);
  assert.equal(m.presetCount(hist, "modified", "30d", new Set([".nope"])), 0);
  assert.equal(m.presetCount(hist, "modified", "5y", null), null);

  // which buckets the filter captures (only when computable from preset edges)
  assert.deepEqual(m.histogramCaptured(withAge({ agePreset: "30d" })), [false, false, true, true, true, true, true]);
  assert.deepEqual(m.histogramCaptured(withAge({ agePreset: "2y" })), [false, false, false, false, false, false, true]);
  assert.deepEqual(m.histogramCaptured(withAge({ ageNewerOn: true, ageNewerValue: "90", ageNewerUnit: "days" })),
    [false, true, true, false, false, false, false]);
  assert.deepEqual(m.histogramCaptured(withAge({ agePreset: "1y", ageNewerOn: true, ageNewerValue: "2", ageNewerUnit: "years" })),
    [false, false, false, false, false, true, false]);
  assert.equal(m.histogramCaptured(withAge({ agePreset: "custom", ageCustomValue: "45", ageCustomUnit: "days" })), null);
  assert.deepEqual(m.histogramCaptured(withAge({ agePreset: "custom", ageCustomValue: "90", ageCustomUnit: "days" })),
    [false, false, false, true, true, true, true]);                                  // custom amount equal to a preset
  assert.equal(m.histogramCaptured(withAge({ agePreset: "30d", ageFrom: "2020-01-01" })), null);
  assert.equal(m.histogramCaptured(withAge({ ageFrom: "2020-01-01" })), null);
  assert.equal(m.histogramCaptured(ageState({ agePreset: "30d" })), null);           // off
  assert.equal(m.capturedCount([1, 2, 3, 4, 5, 6, 7], m.histogramCaptured(withAge({ agePreset: "1y" }))), 13);
  assert.equal(m.capturedCount([1, 2, 3, 4, 5, 6, 7], null), null);

  const fromExts = m.histogramFromExts([{ ext: ".a", mod: [1, 1, 1, 1, 1, 1, 1] }, { ext: ".b" }, { ext: ".c", cre: [0, 0, 0, 0, 0, 0, 3] }]);
  assert.deepEqual(fromExts.by_ext.map((r) => r.ext), [".a", ".c"]);
  assert.deepEqual(m.bucketRow(fromExts, "created", null), [0, 0, 0, 0, 0, 0, 3]);
}

// ---- tzMismatch
{
  const iso = (d) => d.toISOString();
  const from = new Date(2025, 0, 5), toNext = new Date(2025, 5, 1);
  const good = { mode: "on", lo: iso(from), hi: iso(toNext), spec: { date_from: "2025-01-05", date_to: "2025-05-31" } };
  assert.equal(m.tzMismatch(good), false);
  assert.equal(m.tzMismatch(good, { date_from: "2025-01-05", date_to: "2025-05-31" }), false);
  const shifted = Object.assign({}, good, { lo: iso(new Date(from.getTime() + 5 * 3600000)) });
  assert.equal(m.tzMismatch(shifted), true);
  assert.equal(m.tzMismatch(Object.assign({}, good, { hi: iso(new Date(toNext.getTime() - 3600000)) })), true);
  // a competing relative rule makes the bound not comparable
  assert.equal(m.tzMismatch(shifted, { date_from: "2025-01-05", newer_than: { value: 1, unit: "days" } }), false);
  assert.equal(m.tzMismatch({ mode: "off" }), false);
  assert.equal(m.tzMismatch(null), false);
  assert.equal(m.tzMismatch({ mode: "on", lo: null, hi: null, spec: {} }), false);
  assert.equal(m.tzMismatch({ mode: "on", lo: "not a date", hi: null, spec: { date_from: "2025-01-05" } }), false);
}

// ---- UI decisions and request bodies
{
  const c0 = m.ageControlState(ageState({}));
  assert.deepEqual(c0, { bodyVisible: false, createdDisabled: false, customVisible: false, newerEnabled: false });
  const c1 = m.ageControlState(withAge({ agePreset: "custom", ageNewerOn: true, ageCreatedSupported: false }));
  assert.deepEqual(c1, { bodyVisible: true, createdDisabled: true, customVisible: true, newerEnabled: true });
  assert.equal(m.ageControlState(ageState({ ageCreatedSupported: true })).createdDisabled, false);
  assert.equal(m.ageControlState(ageState({ ageNewerOn: true })).newerEnabled, false);   // panel off

  const base = { root: " C:\\data ", allConfirmed: false, exts: new Map([[".pdf", { ext: ".pdf", selected: true }]]) };
  const opts = { include_hidden: true };
  // age off: the body STILL carries age_filter (never absent)
  const r0 = m.buildScanRequest(Object.assign(ageState({}), base), opts);
  assert.deepEqual(Object.keys(r0).sort(), ["age_filter", "ext_filter", "options", "root"]);
  assert.deepEqual(r0.age_filter, OFF);
  assert.equal(r0.root, "C:\\data");
  assert.deepEqual(r0.ext_filter, { mode: "allow", extensions: [".pdf"] });
  const r1 = m.buildScanRequest(Object.assign(withAge({ agePreset: "90d" }), base), opts);
  assert.equal(r1.age_filter.mode, "on");
  assert.deepEqual(r1.age_filter.older_than, { value: 90, unit: "days" });
  assert.equal(typeof r1.age_filter.client_utc_offset_min, "number");
  // pre-scan carries it as well; an invalid spec is replaced by off so the census still works
  const p0 = m.buildPrescanRequest(Object.assign(ageState({}), base), opts, NOW);
  assert.deepEqual(p0, { root: "C:\\data", options: opts, age_filter: OFF });
  const p1 = m.buildPrescanRequest(Object.assign(withAge({ agePreset: "1y" }), base), opts, NOW);
  assert.equal(p1.age_filter.mode, "on");
  assert.deepEqual(p1.age_filter.older_than, { value: 1, unit: "years" });
  const p2 = m.buildPrescanRequest(Object.assign(withAge({ agePreset: "custom", ageCustomValue: "0" }), base), opts, NOW);
  assert.deepEqual(p2.age_filter, OFF);
}

// ---- view-scan.js keeps its import contract and the strict-CSP rules
{
  const text = fs.readFileSync(path.join(jsDir, "view-scan.js"), "utf8");
  const imports = [...text.matchAll(/^import \{([^}]*)\} from "([^"]+)";/gm)];
  const names = (mod) => imports.filter((x) => x[2] === mod).flatMap((x) => x[1].split(",").map((s) => s.trim()).filter(Boolean));
  assert.deepEqual(names("/js/ui.js"), ["emptyState", "skeletonRows", "setBusy as uiSetBusy", "confirmDialog"]);
  assert.deepEqual(names("/js/api.js"), ["get", "post", "pollJob", "jobFailed", "formatDetail", "toast"]);
  assert.equal(imports.length, 2);
  const code = text.replace(/^\s*\/\/.*$/gm, "");
  assert.ok(!/innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|\.style\./.test(code), "no forbidden sinks");
  assert.ok(!/https?:\/\//.test(text.replace(/\/\/ .*$/gm, "")), "no external URLs");
}

// ---- skipped-as-protected helpers ----
{
  const APP = "application folder (contains .exe and .dll; unins000.exe uninstaller)";
  assert.match(m.rootProtectedMessage(APP), /^This whole folder was skipped because it looks like an installed application folder \(contains \.exe and \.dll; unins000\.exe uninstaller\)\. Nothing in it can be sorted\./);
  assert.match(m.rootProtectedMessage(APP), /run Discover again\.$/);
  assert.match(m.rootProtectedMessage("project root (contains package.json)"), /^This whole folder was skipped because it looks like a software project \(contains package\.json\)\./);
  assert.match(m.rootProtectedMessage("virtualenv (pyvenv.cfg)"), /Python virtual environment/);
  assert.match(m.rootProtectedMessage("protected folder name: Windows"), /protected folder name \(Windows\)/);
  assert.match(m.rootProtectedMessage(""), /because it is protected\. Nothing in it/);
  assert.match(m.rootProtectedMessage(null), /because it is protected\./);
  assert.match(m.rootProtectedMessage(42), /because it is protected\./);
  assert.match(m.rootProtectedMessage("weird thing"), /is protected \(weird thing\)/);

  // root-protected prescan result
  const rootRes = { total_files: 0, protected_skipped: 1, extensions: [], protected_total: 1,
    protected_items: [{ rel_path: ".", reason: APP }], root_protected: { reason: APP } };
  const rs = m.protectedSummary(rootRes);
  assert.equal(rs.root, APP);
  assert.equal(rs.total, 1);
  assert.equal(rs.more, 0);
  assert.deepEqual(rs.items, [{ path: ".", reason: APP }]);
  assert.equal(m.protectedItemText(rs.items[0]), "(this folder) - " + APP);

  // 120 total, 50 listed -> "and 70 more"
  const items = Array.from({ length: 50 }, (_, i) => ({ rel_path: "d" + i, reason: "protected folder name: d" }));
  const big = m.protectedSummary({ protected_total: 120, protected_items: items, root_protected: null });
  assert.equal(big.total, 120);
  assert.equal(big.items.length, 50);
  assert.equal(big.more, 70);
  assert.equal(big.root, null);
  assert.equal(m.protectedMoreText(big.more), "and 70 more");
  assert.equal(m.protectedMoreText(0), "");
  assert.equal(m.protectedListTitle(120), "Skipped as protected (120)");
  assert.equal(m.protectedItemText({ path: "a/b", reason: "r" }), "a/b - r");
  assert.equal(m.protectedItemText({ path: "a/b", reason: "" }), "a/b");

  // old server: only protected_skipped
  const old = m.protectedSummary({ total_files: 5, protected_skipped: 3, extensions: [] });
  assert.deepEqual(old, { total: 3, items: [], more: 3, root: null });
  assert.equal(m.protectedNote(old.total), "3 items skipped as protected");
  assert.equal(m.protectedNote(1), "1 item skipped as protected");
  assert.equal(m.protectedNote(0), "");
  assert.equal(m.itemsCount(1), "1 item");
  assert.equal(m.itemsCount(2), "2 items");

  // defensive parsing
  const empty = { total: 0, items: [], more: 0, root: null };
  for (const bad of [undefined, null, 0, "x", [], {}, { protected_items: "nope", protected_total: "abc" },
    { protected_items: [null, 1, "s", {}, { rel_path: 5 }, { rel_path: "" }], protected_total: -4, protected_skipped: 1.5 },
    { root_protected: "yes", root_protected_reason: 7 }]) {
    assert.deepEqual(m.protectedSummary(bad), empty, JSON.stringify(bad));
  }
  const mixed = m.protectedSummary({ protected_items: [{ rel_path: "ok", reason: 9 }, { rel_path: "ok2" }], protected_total: 1 });
  assert.equal(mixed.total, 2);                         // never fewer than the listed items
  assert.deepEqual(mixed.items, [{ path: "ok", reason: "" }, { path: "ok2", reason: "" }]);
  assert.equal(m.protectedSummary({ root_protected: {} }).root, "");   // root flagged, no reason
  assert.equal(m.protectedSummary({ root_protected: {} }).total, 1);
  const flood = m.protectedSummary({ protected_total: 99999, protected_items: Array.from({ length: 5000 }, (_, i) => ({ rel_path: "p" + i })) });
  assert.equal(flood.items.length, m.PROTECTED_SHOW_MAX);
  assert.equal(flood.more, 99999 - m.PROTECTED_SHOW_MAX);

  // scan detail shape
  const det = m.protectedSummary({ protected_total: 2, protected_items: [{ rel_path: "x", reason: "r" }], root_protected_reason: APP });
  assert.equal(det.root, APP);
  assert.equal(det.total, 2);
  assert.equal(det.more, 1);
  assert.equal(m.protectedSummary({ root_protected_reason: null }).root, null);

  // source guards: server strings only via textContent; nothing new in storage
  const code = src.replace(/\/\/ .*$/gm, "");
  assert.ok(!/innerHTML|insertAdjacentHTML|outerHTML/.test(code), "no HTML injection in view-scan.js");
  assert.ok(!/lastProtected\s*=\s*[^;]*(sessionStorage|localStorage)/.test(code));
  // the persisted store never carries the protected list
  assert.ok(!("protectedSum" in m.defaultState()) && !("protected" in m.defaultState()));
}

fs.rmSync(tmp, { recursive: true, force: true });
console.log("view-scan state tests passed");
