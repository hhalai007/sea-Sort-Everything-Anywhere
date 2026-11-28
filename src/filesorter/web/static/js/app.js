// Hash router for the five views.
import { skeletonBlock } from "/js/ui.js";

const VIEWS = {
  scan: () => import("/js/view-scan.js"),
  review: () => import("/js/view-review.js"),
  quarantine: () => import("/js/view-quarantine.js"),
  history: () => import("/js/view-history.js"),
  settings: () => import("/js/view-settings.js"),
};

const TITLES = {
  scan: "Scan",
  review: "Review",
  quarantine: "Quarantine",
  history: "History",
  settings: "Settings",
};

let firstRoute = true;

function scrollActiveNavIntoView() {
  const nav = document.querySelector("header nav");
  const a = nav && nav.querySelector("a.active");
  if (!nav || !a) return;
  nav.scrollLeft = Math.max(0, a.offsetLeft - (nav.clientWidth - a.offsetWidth) / 2);
}

async function route() {
  const name = location.hash.replace(/^#\/?/, "").split(/[/?]/)[0] || "scan";
  const key = Object.prototype.hasOwnProperty.call(VIEWS, name) ? name : "scan";
  const initial = firstRoute;
  firstRoute = false;
  document.querySelectorAll("nav a").forEach((a) => {
    const on = a.dataset.view === key;
    a.classList.toggle("active", on);
    if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  document.body.dataset.view = key;
  document.title = TITLES[key] + " - AI File Sorter";
  scrollActiveNavIntoView();
  const main = document.getElementById("main");
  main.replaceChildren(skeletonBlock(5));
  try {
    const mod = await VIEWS[key]();
    main.replaceChildren();
    await mod.render(main);
  } catch (e) {
    main.replaceChildren();
    const p = document.createElement("p");
    p.className = "msg err";
    p.textContent = "Could not load view: " + (e && e.message ? e.message : e);
    main.appendChild(p);
  }
  if (!initial) {
    window.scrollTo(0, 0);
    main.focus({ preventScroll: true });
  }
}

window.addEventListener("hashchange", route);

// The skip link must not touch the hash router: focus the main region instead.
const skip = document.querySelector("a.skip");
if (skip) {
  skip.addEventListener("click", (ev) => {
    ev.preventDefault();
    const main = document.getElementById("main");
    if (main) main.focus();
  });
}

// Theme: system (no attribute, no stored value) -> light -> dark -> system.
// Every storage access is guarded: when storage is unavailable the choice lasts for the session.
const THEME_KEY = "fs-theme";
const THEME_NEXT = { system: "light", light: "dark", dark: "system" };
const THEME_NAMES = { system: "System", light: "Light", dark: "Dark" };

function currentTheme() {
  const v = document.documentElement.dataset.theme;
  return v === "light" || v === "dark" ? v : "system";
}

function syncThemeButton() {
  const btn = document.getElementById("theme-toggle");
  if (!btn) return;
  const mode = currentTheme();
  const next = THEME_NEXT[mode];
  btn.dataset.mode = mode;
  const label = document.getElementById("theme-label");
  if (label) label.textContent = "Theme: " + THEME_NAMES[mode];
  btn.setAttribute("aria-label",
    "Theme: " + mode + ". Switch to " + next);
  btn.title = "Switch to " + next + " theme";
}

function setTheme(mode) {
  if (mode === "light" || mode === "dark") document.documentElement.dataset.theme = mode;
  else delete document.documentElement.dataset.theme;
  try {
    if (mode === "light" || mode === "dark") window.localStorage.setItem(THEME_KEY, mode);
    else window.localStorage.removeItem(THEME_KEY);
  } catch (e) {
    /* storage unavailable: keep the session-only choice */
  }
  syncThemeButton();
}

const themeBtn = document.getElementById("theme-toggle");
if (themeBtn) themeBtn.addEventListener("click", () => setTheme(THEME_NEXT[currentTheme()]));
syncThemeButton();

// The launch token (?t=...) is exchanged for a cookie by the server on first load;
// drop it from the address bar afterwards.
if (location.search) history.replaceState(null, "", location.pathname + location.hash);
route();
