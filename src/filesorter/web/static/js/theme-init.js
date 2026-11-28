// Classic (non-module) script, loaded synchronously in <head> before the stylesheet so the
// stored theme is applied before first paint. It does nothing else.
(function () {
  try {
    var v = window.localStorage.getItem("fs-theme");
    if (v === "light" || v === "dark") document.documentElement.dataset.theme = v;
  } catch (e) {
    /* storage unavailable: stay on the system theme */
  }
})();
