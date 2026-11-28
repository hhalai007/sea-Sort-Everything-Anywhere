// Fetch wrapper: CSRF token, 401 handling, job polling. No external resources.
let csrfToken = null;

const TOAST_KINDS = ["ok", "warn", "err", "info"];
const TOAST_MAX = 4;

// kind: "ok" | "warn" | "err" | "info" (anything else is treated as info).
export function toast(message, kind) {
  const box = document.getElementById("toasts");
  if (!box) return;
  const k = TOAST_KINDS.includes(kind) ? kind : "info";
  const t = document.createElement("div");
  t.className = "toast toast-" + k;
  t.setAttribute("role", k === "err" ? "alert" : "status");
  const msg = document.createElement("span");
  msg.className = "toast-msg";
  msg.textContent = String(message);
  const close = document.createElement("button");
  close.type = "button";
  close.className = "toast-close";
  close.setAttribute("aria-label", "Dismiss notification");
  close.textContent = "×";
  t.append(msg, close);
  box.appendChild(t);
  while (box.children.length > TOAST_MAX) box.firstElementChild.remove();

  const duration = k === "err" ? 10000 : 6000;
  let timer = null;
  const start = () => { clearTimeout(timer); timer = setTimeout(() => t.remove(), duration); };
  const stop = () => { clearTimeout(timer); timer = null; };
  close.addEventListener("click", () => { stop(); t.remove(); });
  t.addEventListener("mouseenter", stop);
  t.addEventListener("mouseleave", start);
  t.addEventListener("focusin", stop);
  t.addEventListener("focusout", start);
  start();
}

// The alert glyph comes from the .banner stylesheet rule.
function showAuthBanner() {
  const b = document.getElementById("banner");
  if (!b) return;
  b.textContent = "Session missing or expired: open the link printed in the terminal.";
  b.classList.remove("hidden");
}

export function formatDetail(d) {
  if (d == null) return "";
  if (typeof d === "string") return d;
  if (Array.isArray(d)) {
    return d.map((x) => {
      if (x && typeof x === "object") {
        const loc = Array.isArray(x.loc) ? x.loc.filter((p) => p !== "body").join(".") : "";
        return (loc ? loc + ": " : "") + (x.msg || JSON.stringify(x));
      }
      return String(x);
    }).join("; ");
  }
  if (typeof d === "object") return d.message || d.code || JSON.stringify(d);
  return String(d);
}

export class ApiError extends Error {
  constructor(status, detail, body) {
    super(formatDetail(detail) || ("HTTP " + status));
    this.status = status;
    this.detail = detail;
    this.body = body;
  }
}

async function ensureCsrf(force) {
  if (csrfToken && !force) return csrfToken;
  const r = await fetch("/api/csrf", { credentials: "same-origin" });
  if (r.status === 401) { showAuthBanner(); throw new ApiError(401, "Not authorised"); }
  if (!r.ok) throw new ApiError(r.status, "Could not obtain CSRF token");
  const data = await r.json();
  csrfToken = data.token || data.csrf_token || data.csrf;
  return csrfToken;
}

export async function request(method, url, body, opts) {
  const quiet = opts && opts.quiet;
  const headers = { Accept: "application/json" };
  const init = { method, headers, credentials: "same-origin" };
  if (method !== "GET") {
    headers["X-CSRF-Token"] = await ensureCsrf(false);
  }
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  let r = await fetch(url, init);
  if (r.status === 403 && method !== "GET") {
    headers["X-CSRF-Token"] = await ensureCsrf(true);
    r = await fetch(url, init);
  }
  let data = null;
  const text = await r.text();
  if (text) {
    try { data = JSON.parse(text); } catch (e) { data = { detail: text }; }
  }
  if (r.status === 401) {
    showAuthBanner();
    throw new ApiError(401, "Not authorised: open the link printed in the terminal.", data);
  }
  if (!r.ok) {
    const err = new ApiError(r.status, data && data.detail !== undefined ? data.detail : data, data);
    if (!quiet) toast(err.message, "err");
    throw err;
  }
  return data;
}

export const get = (url, o) => request("GET", url, undefined, o);
export const post = (url, body, o) => request("POST", url, body === undefined ? {} : body, o);
export const put = (url, body, o) => request("PUT", url, body, o);
export const patch = (url, body, o) => request("PATCH", url, body, o);

const TERMINAL = new Set(["completed", "done", "succeeded", "failed", "error", "cancelled", "canceled"]);

// Polls GET /api/jobs/{id} until terminal. onProgress(job) runs on every poll.
export async function pollJob(jobId, onProgress, intervalMs) {
  const wait = intervalMs || 600;
  for (;;) {
    const job = await get("/api/jobs/" + encodeURIComponent(jobId), { quiet: true });
    if (onProgress) onProgress(job);
    if (TERMINAL.has(String(job.status).toLowerCase())) return job;
    await new Promise((res) => setTimeout(res, wait));
  }
}

export function jobFailed(job) {
  return ["failed", "error"].includes(String(job.status).toLowerCase());
}
