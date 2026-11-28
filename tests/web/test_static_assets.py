"""U1: static dashboard assets are served with the strict CSP and obey the frontend lint rules."""
from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from filesorter import config
from filesorter.api.app import STATIC_DIR, create_app
from filesorter.api.security import SECURITY_HEADERS

PORT = 8766
BASE = f"http://127.0.0.1:{PORT}"

STATIC_FILES = sorted(p for p in STATIC_DIR.rglob("*") if p.is_file())
TEXT_FILES = [p for p in STATIC_FILES if p.suffix in {".html", ".css", ".js", ".mjs"}]
JS_FILES = [p for p in STATIC_FILES if p.suffix in {".js", ".mjs"}]
CSS_FILES = [p for p in STATIC_FILES if p.suffix == ".css"]
HTML_FILES = [p for p in STATIC_FILES if p.suffix == ".html"]

CONTENT_TYPES = {".html": "text/html", ".css": "text/css", ".js": ("javascript",)}


def _rel(p: Path) -> str:
    return p.relative_to(STATIC_DIR).as_posix()


def _text(p: Path) -> str:
    return p.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("static_assets")
    app = create_app(config.Settings(), tmp / "db" / "t.db", port=PORT, launch_token="tok")
    with TestClient(app, base_url=BASE) as c:
        yield c


def test_static_dir_has_expected_files():
    rels = {_rel(p) for p in STATIC_FILES}
    for need in ("index.html", "styles.css", "js/app.js", "js/api.js", "js/ui.js",
                 "js/theme-init.js", "css/review.css", "css/scan.css", "css/history.css",
                 "css/settings.css"):
        assert need in rels


@pytest.mark.parametrize("path", STATIC_FILES, ids=_rel)
def test_every_file_is_served_with_csp(client, path):
    r = client.get("/" + _rel(path))
    assert r.status_code == 200, r.text[:200]
    for k, v in SECURITY_HEADERS.items():
        assert r.headers.get(k) == v
    ctype = r.headers.get("content-type", "")
    want = CONTENT_TYPES.get(path.suffix)
    if isinstance(want, str):
        assert want in ctype
    elif want:
        assert any(w in ctype for w in want)
    assert r.content == path.read_bytes()


def test_root_serves_index(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.content == (STATIC_DIR / "index.html").read_bytes()
    assert r.headers["content-security-policy"] == SECURITY_HEADERS["Content-Security-Policy"]


class _Refs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[tuple[str, str]] = []
        self.scripts: list[dict[str, str | None]] = []
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        d = dict(attrs)
        for k, v in attrs:
            self.attrs.append((k.lower(), v or ""))
            if k in ("href", "src") and v is not None:
                self.refs.append((k, v))
        if tag == "script":
            self.scripts.append(d)


def test_index_references_are_same_origin_and_exist():
    p = _Refs()
    p.feed(_text(STATIC_DIR / "index.html"))
    assert p.refs
    for _, ref in p.refs:
        if ref.startswith("#"):
            continue  # in-page / hash-router links
        parts = urlsplit(ref)
        assert not parts.scheme and not parts.netloc, ref
        assert not ref.startswith("//"), ref
        assert ref.startswith("/"), ref
        assert (STATIC_DIR / parts.path.lstrip("/")).is_file(), ref


def test_index_theme_init_precedes_stylesheet():
    html = _text(STATIC_DIR / "index.html")
    assert html.index("/js/theme-init.js") < html.index('href="/styles.css"')
    p = _Refs()
    p.feed(html)
    theme = [s for s in p.scripts if s.get("src") == "/js/theme-init.js"]
    assert theme and theme[0].get("type") in (None, "", "text/javascript")  # classic, not a module
    assert 'id="review-css"' in html


@pytest.mark.parametrize("path", HTML_FILES, ids=_rel)
def test_html_has_no_inline_code_or_styles(path):
    p = _Refs()
    p.feed(_text(path))
    for s in p.scripts:
        assert s.get("src"), "inline <script> is forbidden"
    assert "style" not in p.tags, "<style> blocks are forbidden"
    for name, value in p.attrs:
        assert name != "style", "style attributes are forbidden"
        assert not re.fullmatch(r"on[a-z]+", name), f"inline handler {name}"
        assert not value.strip().lower().startswith("javascript:")


FORBIDDEN_JS = [
    (r"\binnerHTML\b", "innerHTML"),
    (r"\bouterHTML\b", "outerHTML"),
    (r"\binsertAdjacentHTML\b", "insertAdjacentHTML"),
    (r"\bdocument\.write\b", "document.write"),
    (r"\beval\s*\(", "eval("),
    (r"\bnew\s+Function\b", "new Function"),
    (r"\.style\.", ".style."),
    (r"setAttribute\(\s*[\"']style[\"']", 'setAttribute("style"'),
    (r"\bDOMParser\b", "DOMParser"),
]


def _strip_js_comments(src: str) -> str:
    """Drop block comments and full-line // comments (views mention banned APIs in prose)."""
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.DOTALL)
    return re.sub(r"(?m)^\s*//.*$", "", src)


@pytest.mark.parametrize("path", JS_FILES, ids=_rel)
def test_js_forbidden_constructs(path):
    src = _strip_js_comments(_text(path))
    for pattern, label in FORBIDDEN_JS:
        assert not re.search(pattern, src), f"{_rel(path)} uses {label}"


@pytest.mark.parametrize("path", TEXT_FILES, ids=_rel)
def test_no_external_urls(path):
    src = _text(path)
    # Strict on purpose: comments included, allowlist is empty.
    assert not re.search(r"https?://", src, re.IGNORECASE), f"{_rel(path)} contains an http(s) URL"
    assert "//cdn" not in src.lower()


@pytest.mark.parametrize("path", CSS_FILES, ids=_rel)
def test_css_lint(path):
    src = _text(path)
    assert "@import" not in src.lower(), "@import is forbidden"
    assert "@font-face" not in src.lower(), "web fonts are forbidden"
    for m in re.finditer(r"url\(\s*([^)]*)\)", src, re.IGNORECASE):
        arg = m.group(1).strip().strip("'\"").strip()
        # Allowed: data: URIs and plain relative URLs. Any other scheme (and protocol-relative
        # or absolute-path-with-host forms) is rejected.
        if arg.lower().startswith("data:"):
            continue
        assert not re.match(r"^[a-z][a-z0-9+.-]*:", arg, re.IGNORECASE), f"scheme in url({arg})"
        assert not arg.startswith("//"), f"protocol-relative url({arg})"


def test_review_view_has_single_api_import():
    src = _text(STATIC_DIR / "js" / "view-review.js")
    imports = re.findall(r"^\s*import\b[^;]*;?", src, re.MULTILINE)
    dynamic = re.findall(r"\bimport\s*\(", src)
    assert not dynamic
    assert len(imports) == 1, imports
    assert re.search(r"""from\s+["']\./api\.js["']""", imports[0]), imports[0]
