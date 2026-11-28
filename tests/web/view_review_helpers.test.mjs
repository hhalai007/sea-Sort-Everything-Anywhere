// Node test for the pure helpers of js/view-review.js (T21).
// Run: node tests/web/view_review_helpers.test.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL, fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const jsDir = path.resolve(here, "../../src/filesorter/web/static/js");
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "rvtest-"));
fs.copyFileSync(path.join(jsDir, "api.js"), path.join(tmp, "api.mjs"));
const src = fs.readFileSync(path.join(jsDir, "view-review.js"), "utf8").replace('"./api.js"', '"./api.mjs"');
fs.writeFileSync(path.join(tmp, "view-review.mjs"), src);
const m = await import(pathToFileURL(path.join(tmp, "view-review.mjs")).href);

// tooltips: required v2 codes are human readable
for (const code of ["BUNDLE_PARTIAL_SELECTION", "EXTENSION_CHANGED", "EXTENSION_NOT_SELECTED"]) {
  const t = m.guardTooltip({ code, message: "" });
  assert.ok(t.length > 30 && t !== code, code);
}
assert.equal(m.guardTooltip({ code: "NOPE", message: "m" }), "m");
assert.match(m.guardTooltip({ code: "DEST_EXISTS", message: "x exists" }), /overwritten.*x exists/);
assert.equal(m.findingClass({ severity: "block" }), "block");
assert.equal(m.findingClass({ severity: "warn" }), "warn");

// fallback
assert.ok(m.isFallback({ source: "classifier:rules(fallback:claude_cli:timeout)" }));
assert.equal(m.fallbackReason({ source: "classifier:rules(fallback:claude_cli:timeout)" }), "claude_cli:timeout");
assert.ok(!m.isFallback({ source: "classifier:rules" }));
assert.ok(!m.isFallback({ source: "duplicate" }));

// blocked cannot be approved
assert.equal(m.canApprove({ guard_status: "blocked", user_status: "pending" }), false);
assert.equal(m.canApprove({ guard_status: "ok", user_status: "pending" }), true);
assert.equal(m.canApprove({ guard_status: "warn", user_status: "rejected" }), true);
assert.equal(m.canApprove({ guard_status: "ok", user_status: "approved" }), false);
assert.equal(m.canApprove({ guard_status: "ok", user_status: "executed" }), false);
assert.equal(m.canApprove({ guard_status: "ok", user_status: "stale" }), false);
assert.equal(m.canReject({ user_status: "executed" }), false);

// query building
const q = m.buildQuery(3, { user_status: "pending", guard_status: "", q: " a&b ", action: null }, 2, 25);
const sp = new URLSearchParams(q);
assert.equal(sp.get("scan_id"), "3");
assert.equal(sp.get("user_status"), "pending");
assert.equal(sp.get("q"), "a&b");
assert.equal(sp.has("guard_status"), false);
assert.equal(sp.has("action"), false);
assert.equal(sp.get("page"), "2");
assert.equal(sp.get("page_size"), "25");
assert.deepEqual(m.buildBulkFilter("4", { user_status: "pending", category: "", q: "x" }), { scan_id: 4, user_status: "pending", q: "x" });

// grouping
const g = m.groupItems([
  { id: 1, group_key: "b1" }, { id: 2, group_key: 9 }, { id: 3, group_key: "b1" }, { id: 4, group_key: "b1" },
]);
assert.equal(g.length, 2);
assert.deepEqual(g[0].items.map((p) => p.id), [1, 3, 4]);
assert.equal(g[0].bundle, true);
assert.equal(g[1].bundle, false);
assert.equal(m.groupCanApprove([{ guard_status: "ok", user_status: "pending" }, { guard_status: "blocked", user_status: "pending" }]), false);
assert.equal(m.groupCanApprove([{ guard_status: "ok", user_status: "pending" }, { guard_status: "warn", user_status: "pending" }]), true);

// misc
assert.equal(m.formatConfidence(0.876), "88%");
assert.equal(m.formatConfidence(5), "100%");
assert.equal(m.formatConfidence("x"), "");
assert.equal(m.totalPages(0, 50), 1);
assert.equal(m.totalPages(101, 50), 3);
assert.deepEqual(m.summarizeCounts({ move: 2, quarantine: 1 }), { move: 2, quarantine: 1, keep: 0, total: 3 });
assert.equal(m.pickDefaultScan([{ id: 1, status: "completed" }, { id: 2, status: "running" }, { id: 3, status: "completed" }], null).id, 3);
assert.equal(m.pickDefaultScan([{ id: 1, status: "completed" }, { id: 2 }], 2).id, 2);
assert.equal(m.pickDefaultScan([], null), null);
assert.deepEqual(m.scanListFrom({ items: [1] }), [1]);
assert.deepEqual(m.scanListFrom([2]), [2]);
assert.deepEqual(m.scanListFrom(null), []);

// regression: null/undefined/false children must render nothing (no literal "null" text node).
// Minimal fake DOM whose replaceChildren/appendChild stringify non-nodes like the real one.
{
  class FakeNode {
    constructor(tag) { this.tag = tag; this.childNodes = []; this.isText = false; this.text = ""; }
    appendChild(k) { this.childNodes.push(k); return k; }
    replaceChildren(...kids) {
      this.childNodes = kids.map((k) => (k instanceof FakeNode ? k : fakeText(String(k))));
    }
    addEventListener() {}
    setAttribute() {}
  }
  const fakeText = (t) => { const n = new FakeNode("#text"); n.isText = true; n.text = t; return n; };
  globalThis.document = { createElement: (t) => new FakeNode(t), createTextNode: fakeText };
  const texts = (n) => n.childNodes.filter((c) => c.isText).map((c) => c.text);

  const a = m.h("div", null, null, undefined, false, m.h("span"), null);
  assert.equal(a.childNodes.length, 1);
  assert.equal(a.childNodes[0].tag, "span");
  const b = m.h("div", null, "x", 5, null);
  assert.deepEqual(texts(b), ["x", "5"]);

  const c = new FakeNode("div");
  m.setChildren(c, m.h("span"), null, undefined, false, m.h("b"));
  assert.deepEqual(c.childNodes.map((k) => k.tag), ["span", "b"]);
  assert.deepEqual(texts(c), []);
  // sanity: the native behaviour we guard against
  const d = new FakeNode("div");
  d.replaceChildren(null);
  assert.deepEqual(texts(d), ["null"]);
  delete globalThis.document;
}

fs.rmSync(tmp, { recursive: true, force: true });
// ---- age / date filter (plan 05 D2)
for (const code of ["AGE_OUT_OF_RANGE", "BUNDLE_PARTIAL_AGE"]) {
  assert.ok(Object.prototype.hasOwnProperty.call(m.GUARD_TOOLTIPS, code), code);
  const t = m.guardTooltip({ code, message: "" });
  assert.ok(t.length > 40 && t !== code, code);
}
assert.match(m.GUARD_TOOLTIPS.AGE_OUT_OF_RANGE, /outside the scan's age\/date filter/);
assert.match(m.GUARD_TOOLTIPS.BUNDLE_PARTIAL_AGE, /kept together/);
assert.match(m.guardTooltip({ code: "AGE_OUT_OF_RANGE", message: "mtime 2020" }), /\(mtime 2020\)$/);

const onScan = { age_filter: { mode: "on", summary: "Only files last modified before 14 Nov 2025 will be sorted.", reference: "2026-11-28T10:00:00Z", time_field: "modified" },
  ext_filter: { mode: "allow", extensions: ["pdf", ".docx"] }, age_filtered_count: 3, finished_at: "2026-11-28T10:05:00Z" };
assert.equal(m.ageFilterLine(onScan), onScan.age_filter.summary);
assert.equal(m.ageFilterLine({ age_filter: { mode: "off", summary: "No age or date restriction." } }), "");
for (const bad of [undefined, null, 5, "x", {}, { age_filter: null }, { age_filter: "on" }, { age_filter: { mode: "on" } }, { age_filter: { mode: "on", summary: 7 } }]) {
  assert.equal(typeof m.ageFilterLine(bad), "string");
  assert.equal(m.ageFilterLine(bad), "");
}
assert.equal(m.extFilterLine(onScan), "Extensions: .pdf, .docx");
assert.equal(m.extFilterLine({ ext_filter: { mode: "all", extensions: [] } }), "Extensions: all");
assert.equal(m.extFilterLine(null), "");
assert.equal(m.extFilterLine({ ext_filter: { mode: "allow", extensions: "zzz" } }), "");
assert.equal(m.ageLeftOutLine(onScan), "3 files outside the age window were left untouched");
assert.equal(m.ageLeftOutLine({ age_filtered_count: 1 }), "1 file outside the age window was left untouched");
assert.equal(m.ageLeftOutLine({ age_filtered_count: 0 }), "");
assert.equal(m.ageLeftOutLine({ age_filtered_count: "x" }), "");
assert.equal(m.ageLeftOutLine(null), "");

assert.equal(m.formatFileDate(null), "");
assert.equal(m.formatFileDate(""), "");
assert.equal(m.formatFileDate("not a date"), "");
assert.equal(m.formatFileDate(12345), "");
assert.ok(m.formatFileDate("2025-11-14T12:00:00Z").length >= 6);
const dp = m.fileDateParts({ file_modified: "2025-11-14T12:00:00Z", file_created: "2024-01-02T12:00:00Z" }, "modified");
assert.equal(dp.length, 1);
assert.equal(dp[0].label, "Modified");
assert.equal(dp[0].title, "Modified: 2025-11-14T12:00:00Z");
assert.deepEqual(m.fileDateParts({ file_modified: "2025-11-14T12:00:00Z", file_created: "2024-01-02T12:00:00Z" }, "created").map((d) => d.label), ["Modified", "Created"]);
assert.deepEqual(m.fileDateParts({ file_modified: null, file_created: "bad" }, "created"), []);
assert.deepEqual(m.fileDateParts(null, "created"), []);

assert.match(m.scanDateLine(onScan), /^Scanned .+, age cut-off fixed at /);
assert.equal(m.scanDateLine(null), "");
assert.equal(m.scanDateLine({}), "");
assert.deepEqual(m.filterLineParts(onScan).map((x) => x.text), ["Extensions: .pdf, .docx", onScan.age_filter.summary]);
const offParts = m.filterLineParts({ ext_filter: { mode: "all" }, age_filter: { mode: "off" } });
assert.deepEqual(offParts, [{ text: "Extensions: all", muted: false }, { text: "No age restriction", muted: true }]);
assert.deepEqual(m.filterLineParts(null), []);

console.log("view-review helper tests passed");

// bundle members: action/category/destination edits are disabled (server answers 409)
assert.equal(m.canEditMember({ user_status: "pending", group_key: "bundle:7" }), false);
assert.equal(m.canEditMember({ user_status: "approved", group_key: "bundle:7" }), false);
assert.equal(m.canEditMember({ user_status: "pending", group_key: "dup:abc" }), true);
assert.equal(m.canEditMember({ user_status: "pending", group_key: null }), true);
assert.equal(m.canEditMember({ user_status: "pending" }), true);
assert.equal(m.canEditMember({ user_status: "executed", group_key: null }), false);
assert.equal(m.canEditMember(null), false);
assert.match(m.BUNDLE_EDIT_TIP, /approve or reject the whole bundle/);

// ---- Scan-page state awareness (sessionStorage key fs-scan-state-v1) ----
{
  const mk = (extra) => JSON.stringify(Object.assign({ v: 1, scanId: 4, planScanId: null, planJobId: null, planStatus: "idle" }, extra));
  const store = (text, opts = {}) => ({
    getItem() { if (opts.throwGet) throw new Error("denied"); return text; },
  });
  assert.equal(m.SCAN_STATE_KEY, "fs-scan-state-v1");
  assert.equal(m.readStoredScan(null), null);
  assert.equal(m.readStoredScan(store(null)), null);
  assert.equal(m.readStoredScan(store("{not json")), null);
  assert.equal(m.readStoredScan(store(JSON.stringify({ v: 2, scanId: 1 }))), null);
  assert.equal(m.readStoredScan(store(mk(), { throwGet: true })), null);
  assert.equal(m.readStoredScan(store("x".repeat(500000))), null);
  const running = m.readStoredScan(store(mk({ planScanId: 7, planJobId: "abc", planStatus: "running" })));
  assert.deepEqual(running, { scanId: 4, planScanId: 7, planJobId: "abc", planStatus: "running" });
  assert.deepEqual(m.planInProgress(running, 7), { running: true, jobId: "abc" });
  assert.deepEqual(m.planInProgress(running, "7"), { running: true, jobId: "abc" });
  assert.equal(m.planInProgress(running, 4).running, false);
  assert.equal(m.planInProgress(null, 7).running, false);
  assert.equal(m.planInProgress(running, null).running, false);
  const done = m.readStoredScan(store(mk({ planScanId: 7, planStatus: "completed" })));
  assert.equal(m.planInProgress(done, 7).running, false);
  // preferred scan: running/completed plan scan, else the stored scan id
  assert.equal(m.preferredScanId(running), 7);
  assert.equal(m.preferredScanId(done), 7);
  assert.equal(m.preferredScanId(m.readStoredScan(store(mk()))), 4);
  assert.equal(m.preferredScanId(null), null);
  const scans = [{ id: 3, status: "completed" }, { id: 7, status: "running" }, { id: 9, status: "completed" }];
  assert.equal(m.pickDefaultScan(scans, null, 7).id, 7);       // prefers the plan scan over highest completed
  assert.equal(m.pickDefaultScan(scans, null, 99).id, 9);      // unknown preferred id falls back
  assert.equal(m.pickDefaultScan(scans, null, null).id, 9);    // empty storage: behaves as before
  assert.equal(m.pickDefaultScan(scans, 3, 7).id, 3);          // URL wins
}

// protected part of the Review scan line
assert.equal(m.protectedPart({ skipped_count: 4 }), "4 skipped as protected");
assert.equal(m.protectedPart({ skipped_count: "12" }), "12 skipped as protected");
for (const bad of [null, undefined, {}, { skipped_count: 0 }, { skipped_count: -1 }, { skipped_count: "x" },
  { skipped_count: 1.5 }, { skipped_count: null }, { skipped_count: [] }]) {
  assert.equal(m.protectedPart(bad), "", JSON.stringify(bad));
}
console.log("view-review protected part tests passed");
