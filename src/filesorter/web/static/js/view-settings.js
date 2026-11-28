// Settings view (T23). All server-provided text is inserted with textContent only.
// No innerHTML. api.js is imported lazily so the pure helpers below load under Node.

// ---------- pure helpers (exported for testing) ----------

export const EFFORTS = ["low", "medium", "high", "xhigh", "max"];
export const MODEL_PRESETS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"];
export const PROVIDERS = ["rules", "ollama", "claude_cli"];
const MODEL_RE = /^[A-Za-z0-9][A-Za-z0-9._:[\]/-]{0,99}$/;
const BAD_EXT = /[\s*?\\/\u0000-\u001f\u007f]/;

export const REMOTE_WARNING =
  "Claude CLI is a remote service. It uses your Claude login and quota. For each file it sends " +
  "the file name, extension, size bucket, MIME type and parent folder name. No file contents are " +
  "sent and full paths are never sent. Enable remote AI only if you accept this.";
export const REMOTE_EXCERPT_WARNING =
  "With this on, short text excerpts of text-like files (up to the excerpt size, control characters " +
  "removed) are also sent to the remote service. File contents can contain private information. " +
  "Excerpts are still only sent when excerpts are enabled above.";
export const EXCERPT_NOTE =
  "Privacy: when on, the local provider reads the first bytes of text-like files and includes them " +
  "in the classification request. Off by default. Remote providers never receive excerpts unless " +
  "\"Allow excerpts to remote AI\" is also on.";

export function isValidModel(m) { return MODEL_RE.test(String(m)); }

// Mirrors filesorter.extfilter.normalize_ext; the server stays authoritative.
export function normalizeExt(input) {
  let s = String(input).trim().normalize("NFC").toLowerCase();
  if (s === "" || s === "(none)" || s === "(no extension)") return "";
  if (!s.startsWith(".")) s = "." + s;
  if (s.length > 32) throw new Error("Extension is longer than 32 characters: " + s.slice(0, 12) + "...");
  if (BAD_EXT.test(s)) throw new Error("Extension contains characters that are not allowed: " + s);
  if (s === "." || s.includes("..") || s.slice(1).includes(".")) {
    throw new Error("Use a single extension such as .pdf (no inner dots): " + s);
  }
  return s;
}

// One entry per line (or separated by commas for extension lists).
export function parseLines(text) {
  return String(text).split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
}

export function parseExtList(text) {
  const out = new Set();
  for (const tok of String(text).split(/[\s,;]+/).filter(Boolean)) out.add(normalizeExt(tok));
  return [...out].sort();
}

function parseIntStrict(raw, label) {
  const s = String(raw).trim();
  if (!/^-?\d+$/.test(s)) throw new Error(label + " must be a whole number.");
  return Number(s);
}
function parseFloatStrict(raw, label) {
  const s = String(raw).trim();
  if (s === "" || !Number.isFinite(Number(s))) throw new Error(label + " must be a number.");
  return Number(s);
}

// Field specs, grouped by section. type: text | int | float | bool | lines | exts | optText | optFloat | select
export const SECTIONS = [
  { id: "folders", title: "Folders and destinations", fields: [
    { key: "taxonomy", label: "Categories (taxonomy, one per line; must include Other)", type: "lines" },
    { key: "dest_pattern", label: "Destination pattern", type: "text", help: "Must contain {category}; {ext} is optional. Use / as separator." },
    { key: "sorted_dir", label: "Sorted folder name", type: "text" },
    { key: "quarantine_dir", label: "Quarantine folder name", type: "text" },
  ] },
  { id: "extensions", title: "Extensions", fields: [
    { key: "default_include_extensions", label: "Default extensions to sort (preselected in Scan)", type: "exts", help: "Separate with spaces, commas or new lines, e.g. .pdf .docx" },
    { key: "prescan_max_files", label: "Extension discovery file cap", type: "int" },
  ] },
  { id: "classification", title: "Classification", fields: [
    { key: "provider", label: "Provider", type: "select", options: PROVIDERS },
    { key: "ollama_url", label: "Ollama URL (loopback only)", type: "text" },
    { key: "ollama_model", label: "Ollama model", type: "text" },
    { key: "send_excerpt", label: "Send text excerpts to the local provider", type: "bool", note: EXCERPT_NOTE },
    { key: "excerpt_bytes", label: "Excerpt size in bytes (0 to 4096)", type: "int" },
    { key: "quarantine_min_confidence", label: "Minimum confidence to suggest quarantine (0 to 1)", type: "float" },
  ] },
  { id: "guard", title: "Safety checks", fields: [
    { key: "recent_minutes", label: "Recently modified window (minutes)", type: "int" },
    { key: "block_recent", label: "Block recently modified files (otherwise warn)", type: "bool" },
    { key: "block_hidden", label: "Block hidden files (otherwise warn)", type: "bool" },
    { key: "max_path", label: "Maximum path length (100 to 32000)", type: "int" },
    { key: "allow_long_paths", label: "Allow long paths", type: "bool" },
    { key: "extra_protected_names", label: "Extra protected names (one per line)", type: "lines" },
  ] },
];

export const CLAUDE_FIELDS = [
  { key: "claude_effort", label: "Effort", type: "select", options: EFFORTS },
  { key: "claude_timeout_s", label: "Timeout per call (seconds, 10 to 600)", type: "int" },
  { key: "claude_batch_size", label: "Batch size (1 to 100)", type: "int" },
  { key: "claude_max_consecutive_failures", label: "Stop using Claude after this many failed batches", type: "int" },
  { key: "claude_max_turns", label: "Max turns (1 to 10)", type: "int" },
  { key: "claude_max_budget_usd", label: "Max budget per call in USD (empty = none)", type: "optFloat" },
  { key: "claude_cli_path", label: "Path to claude.exe (empty = auto-detect)", type: "optText" },
];

// Value from the server -> text/boolean shown in the control.
export function toDisplay(type, v) {
  if (type === "bool") return !!v;
  if (v == null) return "";
  if (type === "lines") return (Array.isArray(v) ? v : []).join("\n");
  if (type === "exts") return (Array.isArray(v) ? v : []).join(" ");
  return String(v);
}

// Raw control value -> value for the PUT body. Throws Error with a readable message.
export function fromDisplay(type, raw, label) {
  switch (type) {
    case "bool": return !!raw;
    case "lines": return parseLines(raw);
    case "exts": return parseExtList(raw);
    case "int": return parseIntStrict(raw, label || "Value");
    case "float": return parseFloatStrict(raw, label || "Value");
    case "optFloat": return String(raw).trim() === "" ? null : parseFloatStrict(raw, label || "Value");
    case "optText": return String(raw).trim() === "" ? null : String(raw).trim();
    default: return String(raw);
  }
}

export function allFields() {
  const out = [];
  for (const s of SECTIONS) out.push(...s.fields);
  out.push(...CLAUDE_FIELDS);
  return out;
}

// Splits the model control into the stored model id.
export function modelFromControls(selectValue, customText) {
  return selectValue === "__custom__" ? String(customText).trim() : selectValue;
}

// Maps an API error detail to {byField, general}. Accepts FastAPI 422 arrays
// ([{loc:[..., field], msg}]), strings like "invalid settings: field: msg; field2: msg",
// and objects with message/code.
export function mapErrors(detail, knownKeys) {
  const known = new Set(knownKeys);
  const byField = {};
  const general = [];
  const add = (field, msg) => {
    if (field && known.has(field)) (byField[field] = byField[field] || []).push(msg);
    else general.push(field && !known.has(field) ? field + ": " + msg : msg);
  };
  const fromString = (s) => {
    const body = String(s).replace(/^invalid settings:\s*/i, "");
    for (const part of body.split(/;\s+/)) {
      const m = /^([A-Za-z_][\w.]*):\s*(.*)$/.exec(part);
      if (m) add(m[1].split(".")[0], m[2]);
      else if (part.trim()) general.push(part.trim());
    }
  };
  if (Array.isArray(detail)) {
    for (const x of detail) {
      if (x && typeof x === "object") {
        const loc = Array.isArray(x.loc) ? x.loc.filter((p) => p !== "body" && typeof p === "string") : [];
        const msg = String(x.msg || JSON.stringify(x)).replace(/^Value error,\s*/, "");
        if (loc.length) add(loc[0], msg); else fromString(msg);
      } else general.push(String(x));
    }
  } else if (typeof detail === "string") {
    fromString(detail);
  } else if (detail && typeof detail === "object") {
    const msg = detail.message || detail.code;
    if (msg) fromString(msg); else general.push(JSON.stringify(detail));
  }
  return { byField, general };
}

// A 409 with a string detail means a conflict with live data (folder rename refused).
// Returns the message, or "" when the error is not such a conflict.
export function conflictMessage(err) {
  if (!err || err.status !== 409) return "";
  const d = err.detail !== undefined ? err.detail : err.message;
  return typeof d === "string" ? d.trim() : "";
}

export const CONFLICT_FIELDS = ["sorted_dir", "quarantine_dir"];

// Builds the PUT body from the loaded settings plus the edited values.
// Unknown/unedited keys (e.g. extension_map) are passed through unchanged.
export function buildPayload(base, values) {
  return { ...base, ...values };
}

// ---------- DOM ----------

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

// Facts shown in the remote-AI modal and in the Claude CLI banner (same facts as REMOTE_WARNING).
const SENT_FACTS = "Sent for each file: the file name, extension, size bucket, MIME type and parent folder name.";
const NOT_SENT_FACTS = "Never sent: file contents and full paths. It uses your Claude login and quota.";

let uid = 0;

export async function render(el) {
  const api = await import("/js/api.js");
  const ui = await import("/js/ui.js");
  const controls = {};   // key -> {spec, input, err}
  let base = {};
  let providers = [];
  let savedSnap = "";
  let loaded = false;

  const pageHeader = h("div", { class: "page-header" },
    h("div", null,
      h("h1", { class: "page-title", text: "Settings" }),
      h("p", { class: "page-subtitle", text: "Changes apply to new scans and plans." })));
  const conflictBanner = h("div", { class: "msg err hidden", role: "alert", id: "set-conflict" });
  function setConflict(text) {
    conflictBanner.textContent = text || "";
    conflictBanner.className = "msg err" + (text ? "" : " hidden");
  }

  // --- sticky save bar ---
  const statusText = h("span", { class: "st-status-text", role: "status" });
  const statusBox = h("div", { class: "st-status", "data-kind": "saved" },
    h("span", { class: "st-dot", "aria-hidden": "true" }), statusText);
  const btnSave = h("button", { type: "button", text: "Save settings", disabled: true });
  const btnDiscard = h("button", { type: "button", class: "secondary", text: "Discard changes", disabled: true });
  const saveBar = h("div", { class: "sticky-bottom st-savebar" }, statusBox, h("div", { class: "spacer" }), btnDiscard, btnSave);

  let message = null;   // {text, kind} overrides the dirty/saved text until the next edit
  function renderStatus() {
    let kind;
    let text;
    if (message) { kind = message.kind; text = message.text; }
    else if (isDirty()) { kind = "dirty"; text = "Unsaved changes"; }
    else { kind = "saved"; text = "All changes saved"; }
    statusBox.dataset.kind = kind;
    statusText.textContent = text;
  }
  function setMessage(text, kind) {
    message = text ? { text, kind: kind || "info" } : null;
    renderStatus();
  }

  function setNodeMsg(box, text, kind) {
    box.textContent = text || "";
    box.className = "msg" + (kind ? " " + kind : "") + (text ? "" : " hidden");
  }

  function errBox(id) { return h("div", { class: "field-error hidden", role: "alert", id }); }

  function makeField(spec) {
    const id = "set-" + (++uid);
    let input;
    if (spec.type === "bool") {
      input = h("input", { type: "checkbox", id, class: "switch" });
    } else if (spec.type === "lines") {
      input = h("textarea", { id, rows: "5", class: "wide st-mono", spellcheck: "false" });
    } else if (spec.type === "exts") {
      input = h("textarea", { id, rows: "3", class: "wide st-mono", spellcheck: "false" });
    } else if (spec.type === "select") {
      input = h("select", { id }, ...spec.options.map((o) => h("option", { value: o, text: o })));
    } else {
      input = h("input", { type: "text", id, class: "wide", autocomplete: "off", spellcheck: "false" });
    }
    const err = errBox(id + "-err");
    input.setAttribute("aria-describedby", id + "-err");
    controls[spec.key] = { spec, input, err };
    const kids = [];
    if (spec.type === "bool") {
      kids.push(h("div", { class: "field-control" },
        h("div", { class: "checkbox-row" }, input, h("label", { for: id, text: spec.label }))));
    } else {
      kids.push(h("label", { class: "field-label", for: id, text: spec.label }));
      kids.push(h("div", { class: "field-control" }, input));
    }
    if (spec.help) kids.push(h("div", { class: "field-help", text: spec.help }));
    if (spec.note) kids.push(h("div", { class: "msg warn st-note", text: spec.note }));
    kids.push(err);
    return h("div", { class: "field" + (spec.type === "bool" ? " st-bool" : "") }, ...kids);
  }

  // --- model control (preset or custom) ---
  const modelSel = h("select", { id: "set-model" });
  const modelCustom = h("input", { type: "text", id: "set-model-custom", class: "hidden", "aria-label": "Custom model id", autocomplete: "off", spellcheck: "false" });
  const modelErr = errBox("set-model-err");
  modelSel.setAttribute("aria-describedby", "set-model-err");
  controls.claude_model = { spec: { key: "claude_model", label: "Model" }, input: modelSel, err: modelErr };
  function fillModel(current) {
    const cli = providers.find((p) => p.name === "claude_cli") || {};
    const presets = (cli.models_presets && cli.models_presets.length) ? cli.models_presets.map(String) : MODEL_PRESETS;
    modelSel.replaceChildren(...presets.map((m) => h("option", { value: m, text: m })),
      h("option", { value: "__custom__", text: "Custom..." }));
    if (presets.includes(current)) { modelSel.value = current; modelCustom.value = ""; }
    else { modelSel.value = "__custom__"; modelCustom.value = current || ""; }
    modelCustom.classList.toggle("hidden", modelSel.value !== "__custom__");
  }
  modelSel.addEventListener("change", () => {
    modelCustom.classList.toggle("hidden", modelSel.value !== "__custom__");
    if (modelSel.value === "__custom__") modelCustom.focus();
  });

  // --- remote AI opt-in with warning modal ---
  const remoteBox = h("input", { type: "checkbox", id: "set-remote", class: "switch" });
  const remoteErr = errBox("set-remote-err");
  remoteBox.setAttribute("aria-describedby", "set-remote-err");
  controls.allow_remote_ai = { spec: { key: "allow_remote_ai", type: "bool", label: "Enable remote AI" }, input: remoteBox, err: remoteErr };
  remoteBox.addEventListener("change", async () => {
    if (remoteBox.checked) {
      remoteBox.checked = false;
      const ok = await ui.confirmDialog({
        title: "Enable remote AI?",
        body: [REMOTE_WARNING, SENT_FACTS, NOT_SENT_FACTS],
        okText: "I understand, enable",
        cancelText: "Cancel",
        tone: "warn",
      });
      remoteBox.checked = ok;
    } else {
      // Turning remote AI off while claude_cli is selected: fall back to rules so the PUT is valid.
      const prov = controls.provider;
      if (prov && prov.input.value === "claude_cli") {
        prov.input.value = "rules";
        setMessage("Remote AI is off, so the provider was switched to rules. Save to apply.", "info");
      }
    }
    syncRemoteUi();
    validateField("provider");
    updateDirty(false);
  });

  const excerptRemoteBox = h("input", { type: "checkbox", id: "set-remote-excerpt", class: "switch switch-warn" });
  const excerptRemoteErr = errBox("set-remote-excerpt-err");
  excerptRemoteBox.setAttribute("aria-describedby", "set-remote-excerpt-err");
  controls.allow_remote_excerpt = { spec: { key: "allow_remote_excerpt", type: "bool", label: "Allow excerpts to remote AI" }, input: excerptRemoteBox, err: excerptRemoteErr };
  excerptRemoteBox.addEventListener("change", async () => {
    if (excerptRemoteBox.checked) {
      excerptRemoteBox.checked = false;
      excerptRemoteBox.checked = await ui.confirmDialog({
        title: "Send excerpts to a remote service?",
        body: [REMOTE_EXCERPT_WARNING],
        okText: "I understand, allow",
        cancelText: "Cancel",
        tone: "warn",
      });
    }
    updateDirty(false);
  });

  const claudeBody = h("div", { class: "stack-lg st-claude-body" });
  const claudeOff = h("p", { class: "muted st-claude-off", text: "The Claude CLI settings appear after you enable remote AI." });
  function syncRemoteUi() {
    claudeBody.classList.toggle("hidden", !remoteBox.checked);
    claudeOff.classList.toggle("hidden", remoteBox.checked);
  }

  const cliStatus = h("div", { class: "msg hidden", role: "status" });
  const btnCheck = h("button", { type: "button", class: "secondary", text: "Check CLI" });
  btnCheck.addEventListener("click", async () => {
    ui.setBusy(btnCheck, true, "Checking...");
    setNodeMsg(cliStatus, "Checking...", "info");
    try {
      const list = await api.get("/api/providers", { quiet: true });
      providers = Array.isArray(list) ? list : (list.items || []);
      const p = providers.find((x) => x.name === "claude_cli");
      if (!p) { setNodeMsg(cliStatus, "The server did not report a claude_cli provider.", "warn"); return; }
      const missing = Array.isArray(p.flags_missing) && p.flags_missing.length
        ? " Missing flags: " + p.flags_missing.join(", ") + "." : "";
      if (p.available) setNodeMsg(cliStatus, "Claude CLI is available." + missing, missing ? "warn" : "ok");
      else setNodeMsg(cliStatus, "Claude CLI is unavailable" + (p.reason ? ": " + p.reason : ".") + missing, "err");
    } catch (e) {
      setNodeMsg(cliStatus, e.message, "err");
    } finally { ui.setBusy(btnCheck, false); }
  });

  // --- assemble ---
  const sectionEls = SECTIONS.map((s) =>
    h("section", { class: "card st-section", id: "set-sec-" + s.id, "aria-labelledby": "h-set-" + s.id },
      h("h2", { id: "h-set-" + s.id, tabindex: "-1", text: s.title }),
      h("div", { class: "form-grid" }, ...s.fields.map(makeField))));

  const claudeFieldEls = {};
  for (const spec of CLAUDE_FIELDS) claudeFieldEls[spec.key] = makeField(spec);
  const restClaude = CLAUDE_FIELDS.filter((f) => f.key !== "claude_effort").map((f) => claudeFieldEls[f.key]);

  const modelField = h("div", { class: "field" },
    h("label", { class: "field-label", for: "set-model", text: "Model" }),
    h("div", { class: "field-control st-model" }, modelSel, modelCustom),
    modelErr);

  const excerptRemoteField = h("div", { class: "field st-bool st-warn-field" },
    h("div", { class: "field-control" },
      h("div", { class: "checkbox-row" }, excerptRemoteBox,
        h("label", { for: "set-remote-excerpt", text: "Allow excerpts to remote AI (separate from the setting above; off by default)" }))),
    excerptRemoteErr);

  claudeBody.append(
    h("div", { class: "grid-2" }, modelField, claudeFieldEls.claude_effort),
    h("div", { class: "form-grid" }, ...restClaude),
    excerptRemoteField,
    h("div", { class: "cluster" }, btnCheck),
    cliStatus);

  const claudePanel = h("section", { class: "card st-section", id: "set-sec-claude", "aria-labelledby": "h-set-claude" },
    h("h2", { id: "h-set-claude", tabindex: "-1", text: "Claude CLI (remote AI)" }),
    h("div", { class: "remote-warning" },
      h("strong", { class: "remote-title", text: "Remote service: Claude CLI" }),
      h("div", { text: REMOTE_WARNING })),
    h("div", { class: "field st-bool" },
      h("div", { class: "field-control" },
        h("div", { class: "checkbox-row" }, remoteBox,
          h("label", { for: "set-remote", text: "Enable remote AI (asks for confirmation)" }))),
      remoteErr),
    claudeOff,
    claudeBody);

  const orderedSections = [...sectionEls.slice(0, 3), claudePanel, ...sectionEls.slice(3)];

  // section index (buttons, not hash anchors)
  const indexBtns = orderedSections.map((sec) => {
    const heading = sec.querySelector("h2");
    const b = h("button", { type: "button", class: "st-index-btn", text: heading.textContent });
    b.addEventListener("click", () => {
      let smooth = false;
      try { smooth = !(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); } catch (e) { smooth = false; }
      sec.scrollIntoView({ behavior: smooth ? "smooth" : "auto", block: "start" });
      heading.focus({ preventScroll: true });
    });
    return { b, sec };
  });
  const indexNav = h("nav", { class: "st-index", "aria-label": "Settings sections" },
    h("div", { class: "st-index-title", text: "Sections" }),
    ...indexBtns.map((x) => x.b));

  const skeleton = h("div", { class: "stack-lg st-skeleton" },
    ...orderedSections.map(() => h("div", { class: "card" }, ui.skeletonBlock(4))));
  const content = h("div", { class: "hidden" }, ...orderedSections);
  const main = h("div", { class: "st-main" }, skeleton, content, saveBar);
  el.replaceChildren(pageHeader, conflictBanner, h("div", { class: "st-layout" }, indexNav, main));

  // highlight the section in view (purely visual)
  if (typeof IntersectionObserver === "function") {
    const visible = new Set();
    const io = new IntersectionObserver((entries) => {
      if (!el.isConnected) { io.disconnect(); return; }
      for (const en of entries) { if (en.isIntersecting) visible.add(en.target); else visible.delete(en.target); }
      const first = indexBtns.find((x) => visible.has(x.sec));
      for (const x of indexBtns) {
        if (first && x === first) x.b.setAttribute("aria-current", "location");
        else x.b.removeAttribute("aria-current");
      }
    }, { rootMargin: "-10% 0px -60% 0px" });
    for (const x of indexBtns) io.observe(x.sec);
  }

  // --- validation, dirty state ---
  function clearField(key) {
    const c = controls[key];
    if (!c) return;
    c.err.textContent = "";
    c.err.classList.add("hidden");
    c.input.removeAttribute("aria-invalid");
  }
  function clearErrors() { for (const k of Object.keys(controls)) clearField(k); }
  function showFieldError(key, msg) {
    const c = controls[key];
    if (!c) return false;
    c.err.textContent = (c.err.textContent ? c.err.textContent + " " : "") + msg;
    c.err.classList.remove("hidden");
    c.input.setAttribute("aria-invalid", "true");
    return true;
  }

  const PROVIDER_REMOTE_MSG = "Provider claude_cli needs remote AI to be enabled in the Claude CLI section.";
  const MODEL_MSG = "Model id is not valid (letters, digits and . _ : [ ] / - only; cannot start with -).";

  // Advisory only: the same parsing as save; the save path still runs collect() and the server decides.
  function validateField(key) {
    const c = controls[key];
    if (!c || !loaded) return;
    clearField(key);
    if (key === "claude_model") {
      if (!isValidModel(modelFromControls(modelSel.value, modelCustom.value))) showFieldError(key, MODEL_MSG);
      return;
    }
    try { fromDisplay(c.spec.type, c.spec.type === "bool" ? c.input.checked : c.input.value, c.spec.label); }
    catch (e) { showFieldError(key, e.message); return; }
    if (key === "provider" && c.input.value === "claude_cli" && !remoteBox.checked) showFieldError(key, PROVIDER_REMOTE_MSG);
  }

  function snapshot() {
    const o = {};
    for (const [k, c] of Object.entries(controls)) o[k] = c.spec.type === "bool" ? c.input.checked : c.input.value;
    o.__custom = modelCustom.value;
    return JSON.stringify(o);
  }
  function isDirty() { return loaded && snapshot() !== savedSnap; }
  function updateDirty(fromUserEdit) {
    if (fromUserEdit && message && message.kind === "ok") message = null;
    const dirty = isDirty();
    btnDiscard.disabled = !dirty;
    renderStatus();
  }

  for (const [key, c] of Object.entries(controls)) {
    c.input.addEventListener("blur", () => validateField(key));
    c.input.addEventListener("change", () => validateField(key));
  }
  modelCustom.addEventListener("blur", () => validateField("claude_model"));
  modelCustom.addEventListener("change", () => validateField("claude_model"));
  controls.provider.input.addEventListener("change", () => validateField("provider"));
  content.addEventListener("input", () => updateDirty(true));
  content.addEventListener("change", () => updateDirty(true));

  // --- load / save ---
  function populate(s) {
    base = s || {};
    for (const c of Object.values(controls)) {
      const k = c.spec.key;
      if (k === "claude_model") continue;
      const v = toDisplay(c.spec.type, base[k]);
      if (c.spec.type === "bool") c.input.checked = v;
      else c.input.value = v;
    }
    fillModel(base.claude_model);
    syncRemoteUi();
    savedSnap = snapshot();
  }

  function collect() {
    const values = {};
    let bad = false;
    for (const c of Object.values(controls)) {
      const k = c.spec.key;
      if (k === "claude_model") continue;
      const raw = c.spec.type === "bool" ? c.input.checked : c.input.value;
      try { values[k] = fromDisplay(c.spec.type, raw, c.spec.label); }
      catch (e) { showFieldError(k, e.message); bad = true; }
    }
    const model = modelFromControls(modelSel.value, modelCustom.value);
    if (!isValidModel(model)) { showFieldError("claude_model", MODEL_MSG); bad = true; }
    else values.claude_model = model;
    if (values.provider === "claude_cli" && !values.allow_remote_ai) {
      showFieldError("provider", PROVIDER_REMOTE_MSG);
      bad = true;
    }
    return bad ? null : values;
  }

  function focusFirstInvalid() {
    const bad = [...content.querySelectorAll('[aria-invalid="true"]')].find((n) => n.getClientRects().length > 0);
    if (!bad) return;
    bad.scrollIntoView({ block: "center" });
    bad.focus({ preventScroll: true });
  }

  btnDiscard.addEventListener("click", () => {
    if (!loaded) return;
    clearErrors();
    setConflict("");
    populate(base);
    setMessage("Changes discarded.", "info");
    updateDirty(false);
  });

  btnSave.addEventListener("click", async () => {
    clearErrors();
    setConflict("");
    setMessage("");
    const values = collect();
    if (!values) {
      setMessage("Fix the highlighted fields and save again.", "err");
      focusFirstInvalid();
      return;
    }
    ui.setBusy(btnSave, true, "Saving...");
    try {
      const res = await api.put("/api/settings", buildPayload(base, values), { quiet: true });
      populate(res && typeof res === "object" && !Array.isArray(res) && res.provider ? res : buildPayload(base, values));
      setMessage("Settings saved.", "ok");
      btnDiscard.disabled = true;
      api.toast("Settings saved.", "ok");
    } catch (e) {
      if (e.status === 401) { setMessage(e.message, "err"); return; }
      const conflict = conflictMessage(e);
      if (conflict) {
        // Nothing was saved: the form stays dirty so the user can fix or discard it.
        setConflict(conflict);
        for (const k of CONFLICT_FIELDS) showFieldError(k, conflict);
        setMessage("Settings were not saved. Fix the folder names or discard your changes.", "err");
        focusFirstInvalid();
        return;
      }
      const { byField, general } = mapErrors(e.detail !== undefined ? e.detail : e.message, Object.keys(controls));
      const leftovers = [...general];
      for (const [k, msgs] of Object.entries(byField)) {
        for (const m of msgs) if (!showFieldError(k, m)) leftovers.push(k + ": " + m);
      }
      setMessage("Settings were not saved." + (leftovers.length ? " " + leftovers.join(" ") : " See the highlighted fields."), "err");
      focusFirstInvalid();
    } finally { ui.setBusy(btnSave, false); }
  });

  setMessage("Loading...", "info");
  try {
    const [settings, provs] = await Promise.all([
      api.get("/api/settings", { quiet: true }),
      api.get("/api/providers", { quiet: true }).catch(() => []),
    ]);
    providers = Array.isArray(provs) ? provs : (provs.items || []);
    populate(settings);
    loaded = true;
    btnSave.disabled = false;
    skeleton.remove();
    content.classList.remove("hidden");
    message = null;
    updateDirty(false);
  } catch (e) {
    skeleton.remove();
    content.classList.remove("hidden");
    setMessage("Could not load settings: " + e.message, "err");
    btnSave.disabled = true;
  }
}
