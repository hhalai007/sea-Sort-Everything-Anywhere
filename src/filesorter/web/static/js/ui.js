// Small shared DOM helpers. No imports, no work at module top level.
// All text goes in via textContent; markup is never parsed from strings.

const BLOCKED_ATTRS = new Set(["style", "innerhtml", "outerhtml"]);
const EMPTY_ICONS = new Set(["folder", "inbox", "check", "clock", "shield"]);
const TONES = new Set(["default", "warn", "danger"]);
let dialogSeq = 0;

function appendKids(node, kids) {
  for (const k of kids) {
    if (k === null || k === undefined || k === false) continue;
    if (Array.isArray(k)) appendKids(node, k);
    else if (k instanceof Node) node.appendChild(k);
    else node.appendChild(document.createTextNode(String(k)));
  }
}

export function el(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (BLOCKED_ATTRS.has(k.toLowerCase())) continue;
      if (k === "text") node.textContent = String(v);
      else if (k === "class") node.className = String(v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : String(v));
    }
  }
  appendKids(node, kids);
  return node;
}

// actions: an optional array of elements (buttons or link-buttons) built by the caller.
export function emptyState({ icon, title, text, actions } = {}) {
  const box = el("div", { class: "empty-state" });
  if (icon && EMPTY_ICONS.has(icon)) {
    box.appendChild(el("div", { class: "empty-icon", "data-icon": icon, "aria-hidden": "true" }));
  }
  if (title) box.appendChild(el("div", { class: "empty-title", text: title }));
  if (text) box.appendChild(el("p", { class: "empty-text", text }));
  if (actions && actions.length) box.appendChild(el("div", { class: "empty-actions" }, actions));
  return box;
}

export function skeletonRows(cols, rows) {
  const body = el("tbody", { class: "skeleton-table", "aria-busy": "true" });
  const nc = Math.max(1, cols | 0);
  const nr = Math.max(1, rows | 0);
  for (let r = 0; r < nr; r++) {
    const tr = el("tr", { class: "skeleton-row" });
    for (let c = 0; c < nc; c++) {
      const td = el("td");
      if (r === 0 && c === 0) td.appendChild(el("span", { class: "visually-hidden", text: "Loading..." }));
      td.appendChild(el("span", { class: "skeleton skeleton-line" + (c % 3 === 2 ? " short" : "") }));
      tr.appendChild(td);
    }
    body.appendChild(tr);
  }
  return body;
}

export function skeletonBlock(lines) {
  const box = el("div", { class: "skeleton-block", "aria-busy": "true" });
  box.appendChild(el("span", { class: "visually-hidden", text: "Loading..." }));
  const n = Math.max(1, lines | 0);
  for (let i = 0; i < n; i++) {
    box.appendChild(el("span", { class: "skeleton skeleton-line" + (i === n - 1 && n > 1 ? " short" : "") }));
  }
  return box;
}

export function setBusy(button, busy, busyLabel) {
  if (!button) return;
  if (busy) {
    if (!button.classList.contains("is-busy")) button.dataset.idleLabel = button.textContent;
    if (busyLabel) button.textContent = busyLabel;
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    button.classList.add("is-busy");
  } else {
    if (button.classList.contains("is-busy") && button.dataset.idleLabel !== undefined) {
      button.textContent = button.dataset.idleLabel;
    }
    delete button.dataset.idleLabel;
    button.disabled = false;
    button.removeAttribute("aria-busy");
    button.classList.remove("is-busy");
  }
}

// Resolves true only when the user presses the confirm button. Escape, Cancel or any other
// way of closing resolves false. Focus returns to the element that opened the dialog.
export function confirmDialog({ title, body, okText, cancelText, tone } = {}) {
  const t = TONES.has(tone) ? tone : "default";
  const paragraphs = Array.isArray(body) ? body : (body === undefined || body === null ? [] : [body]);
  return new Promise((resolve) => {
    const opener = document.activeElement;
    const titleId = "dlg-title-" + (++dialogSeq);
    let result = false;
    const cancelBtn = el("button", { type: "button", class: "secondary", text: cancelText || "Cancel" });
    const okBtn = el("button", { type: "button", class: t === "danger" ? "danger" : "", text: okText || "OK" });
    const dlg = el("dialog", {
      class: t === "default" ? "" : "dialog-" + t,
      "aria-labelledby": titleId,
    },
    el("div", { class: "dialog-header" }, el("h2", { class: "dialog-title", id: titleId, text: title || "" })),
    el("div", { class: "dialog-body" }, paragraphs.map((p) => el("p", { text: String(p) }))),
    el("div", { class: "dialog-actions" }, cancelBtn, okBtn));
    cancelBtn.addEventListener("click", () => { result = false; dlg.close(); });
    okBtn.addEventListener("click", () => { result = true; dlg.close(); });
    dlg.addEventListener("close", () => {
      dlg.remove();
      if (opener && typeof opener.focus === "function" && opener.isConnected) opener.focus();
      resolve(result);
    });
    document.body.appendChild(dlg);
    dlg.showModal();
    (t === "default" ? okBtn : cancelBtn).focus();
  });
}
