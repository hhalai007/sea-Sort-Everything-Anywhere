// WCAG contrast check for the design tokens in styles.css (no dependencies).
// Run: node tests/web/contrast.test.mjs
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const css = fs.readFileSync(path.resolve(here, "../../src/filesorter/web/static/styles.css"), "utf8")
  .replace(/\/\*[\s\S]*?\*\//g, "");

function block(selectorRe) {
  const m = css.match(new RegExp(selectorRe + "\\s*\\{([^}]*)\\}", "m"));
  assert.ok(m, "missing block: " + selectorRe);
  return m[1];
}
function decls(body) {
  const out = {};
  for (const m of body.matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/g)) out[m[1]] = m[2].trim();
  return out;
}

const light = decls(block("^:root"));
const darkMedia = decls(block("@media \\(prefers-color-scheme: dark\\)\\s*\\{\\s*:root:not\\(\\[data-theme=\"light\"\\]\\)"));
const darkAttr = decls(block(":root\\[data-theme=\"dark\"\\]"));

// The two dark copies must be identical.
assert.deepEqual(darkMedia, darkAttr, "the two dark token blocks differ");

// Dark inherits everything it does not override (aliases, typography ...) from the light block.
const dark = { ...light, ...darkAttr };

function lum(hex) {
  const n = parseInt(hex.slice(1), 16);
  const ch = [(n >> 16) & 255, (n >> 8) & 255, n & 255].map((v) => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
}
function ratio(a, b) {
  const la = lum(a), lb = lum(b);
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
}

const pairs = []; // [label, fg token, bg token, min]
for (const fg of ["text", "text-muted"]) {
  for (const bg of ["bg", "surface", "surface-2"]) pairs.push([fg + " on " + bg, fg, bg, 4.5]);
}
pairs.push(["text on surface-3", "text", "surface-3", 4.5]);
pairs.push(["text-muted on surface-3", "text-muted", "surface-3", 4.5]);
pairs.push(["text on accent-soft", "text", "accent-soft", 4.5]);
pairs.push(["text-subtle on surface", "text-subtle", "surface", 4.5]);
pairs.push(["text on header-bg", "text", "header-bg", 4.5]);
pairs.push(["text-muted on header-bg", "text-muted", "header-bg", 4.5]);
pairs.push(["accent-fg on accent", "accent-fg", "accent", 4.5]);
pairs.push(["accent-fg on accent-hover", "accent-fg", "accent-hover", 4.5]);
for (const bg of ["surface", "bg", "accent-soft", "header-bg"]) pairs.push(["accent on " + bg, "accent", bg, 4.5]);
pairs.push(["accent-hover on surface", "accent-hover", "surface", 4.5]);
pairs.push(["danger-solid-fg on danger-solid", "danger-solid-fg", "danger-solid", 4.5]);
pairs.push(["danger-solid-fg on danger-solid-hover", "danger-solid-fg", "danger-solid-hover", 4.5]);
for (const set of ["ok", "warn", "danger", "info", "neutral"]) {
  pairs.push([set + "-fg on " + set + "-bg", set + "-fg", set + "-bg", 4.5]);
  pairs.push([set + "-fg on surface", set + "-fg", "surface", 4.5]);
}
pairs.push(["danger-fg on surface-3", "danger-fg", "surface-3", 4.5]);
pairs.push(["border-strong vs surface", "border-strong", "surface", 3]);
pairs.push(["border-strong vs bg", "border-strong", "bg", 3]);
pairs.push(["focus vs bg", "focus", "bg", 3]);
pairs.push(["focus vs surface", "focus", "surface", 3]);
pairs.push(["focus vs header-bg", "focus", "header-bg", 3]);

let failures = 0;
const rows = [];
for (const [label, fg, bg, min] of pairs) {
  const r = [];
  for (const [name, set] of [["light", light], ["dark", dark]]) {
    const a = set["--" + fg], b = set["--" + bg];
    assert.match(a || "", /^#[0-9a-f]{6}$/i, name + " --" + fg + " must be a plain hex colour");
    assert.match(b || "", /^#[0-9a-f]{6}$/i, name + " --" + bg + " must be a plain hex colour");
    const v = ratio(a, b);
    const ok = v >= min;
    if (!ok) failures++;
    r.push(v.toFixed(2) + (ok ? "" : " FAIL"));
  }
  rows.push([label.padEnd(36), String(min).padEnd(4), r[0].padEnd(10), r[1]]);
}
console.log("pair".padEnd(36), "min ", "light".padEnd(10), "dark");
for (const r of rows) console.log(r.join(" "));
assert.equal(failures, 0, failures + " contrast pair(s) below threshold");
console.log("contrast ok: " + rows.length + " pairs x 2 themes");
