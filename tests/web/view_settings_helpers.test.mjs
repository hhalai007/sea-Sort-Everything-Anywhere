// Node test for the pure helpers of js/view-settings.js (U5).
// Run: node tests/web/view_settings_helpers.test.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL, fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const jsDir = path.resolve(here, "../../src/filesorter/web/static/js");
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "sttest-"));
const src = fs.readFileSync(path.join(jsDir, "view-settings.js"), "utf8");
assert.ok(!/^\s*import\s/m.test(src), "no static imports (api.js/ui.js are lazy)");
fs.writeFileSync(path.join(tmp, "view-settings.mjs"), src);
const m = await import(pathToFileURL(path.join(tmp, "view-settings.mjs")).href);

assert.deepEqual(m.EFFORTS, ["low", "medium", "high", "xhigh", "max"]);
assert.ok(m.isValidModel("claude-sonnet-5-5"));
assert.ok(m.isValidModel("my.model:1/x"));
assert.ok(!m.isValidModel("-bad"));
assert.ok(!m.isValidModel("has space"));
assert.ok(!m.isValidModel(""));
assert.equal(m.normalizeExt("PDF"), ".pdf");
assert.equal(m.normalizeExt("(none)"), "");
assert.throws(() => m.normalizeExt("a.b"));
assert.deepEqual(m.parseExtList("pdf, .DOCX pdf"), [".docx", ".pdf"]);
assert.deepEqual(m.parseLines("a\r\n\n b \n"), ["a", "b"]);
assert.equal(m.fromDisplay("int", " 12 ", "N"), 12);
assert.throws(() => m.fromDisplay("int", "1.5", "N"), /whole number/);
assert.equal(m.fromDisplay("optFloat", "", "N"), null);
assert.equal(m.fromDisplay("optText", "  ", "N"), null);
assert.equal(m.toDisplay("lines", ["a", "b"]), "a\nb");
assert.equal(m.modelFromControls("__custom__", " x "), "x");
assert.equal(m.modelFromControls("claude-haiku-5-5", "x"), "claude-haiku-5-5");
const e = m.mapErrors("invalid settings: provider: bad; recent_minutes: low", m.allFields().map((f) => f.key));
assert.deepEqual(e.byField, { provider: ["bad"], recent_minutes: ["low"] });
assert.deepEqual(m.buildPayload({ a: 1, extension_map: {} }, { a: 2 }), { a: 2, extension_map: {} });
assert.ok(m.REMOTE_WARNING.includes("No file contents"));
assert.equal(typeof m.render, "function");
console.log("view_settings_helpers: OK");

// 409 conflict (folder rename refused) is surfaced as a plain message
const msg409 = "cannot change the sorted or quarantine folder name now: x. Restore quarantined files or undo the completed batches first.";
assert.equal(m.conflictMessage({ status: 409, detail: msg409 }), msg409);
assert.equal(m.conflictMessage({ status: 409, detail: [{ msg: "x" }] }), "");
assert.equal(m.conflictMessage({ status: 422, detail: "invalid settings: a: b" }), "");
assert.equal(m.conflictMessage(null), "");
assert.deepEqual(m.CONFLICT_FIELDS, ["sorted_dir", "quarantine_dir"]);
