"""T6 (plan 06): end-to-end behaviour on a Downloads-like folder over the real HTTP API.

A big mixed folder with installers and ONE stray DLL must not be treated as an application
folder, while a real application subfolder and a nested git repository stay protected,
listed with reasons, and byte-identical after execute and undo. Tmp trees only.
"""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.helpers.tree import build_tree

from filesorter import config
from filesorter.api.app import create_app
from filesorter.db import repo
from filesorter.db.connection import connect

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "t6-downloads-token"
OLD = 1_600_000_000  # not "recently modified"

APP_DIR = "AcmeApp"
APP_FILES = {
    f"{APP_DIR}/AcmeApp.exe": "exe-bytes",
    f"{APP_DIR}/AcmeApp.exe.config": "<configuration/>",
    f"{APP_DIR}/core.dll": "dll-core",
    f"{APP_DIR}/db.dll": "dll-db",
    f"{APP_DIR}/settings.dat": "dat-bytes",
    f"{APP_DIR}/readme.pdf": "app-manual-pdf",  # a pdf INSIDE the app must never move
}
REPO_FILES = {
    "repo/.git/config": "[core]\n",
    "repo/.git/HEAD": "ref: refs/heads/main\n",
    "repo/notes.txt": "repo notes",
}


def downloads_spec() -> dict:
    spec: dict = {}
    for i in range(120):
        spec[f"report_{i:03d}.pdf"] = f"pdf-content-{i}"
    for i in range(60):
        spec[f"sheet_{i:03d}.xlsx"] = f"xlsx-content-{i}"
    for i in range(60):
        spec[f"photo_{i:03d}.jpg"] = f"jpg-content-{i}"
    for i in range(30):
        spec[f"image_{i:03d}.png"] = f"png-content-{i}"
    for i in range(30):
        spec[f"bundle_{i:03d}.zip"] = f"zip-content-{i}"
    for i in range(30):
        spec[f"letter_{i:03d}.docx"] = f"docx-content-{i}"
    for i in range(40):
        spec[f"tool{i:02d}_setup.exe"] = f"installer-{i}"
    spec["gcapi.dll"] = "stray-dll"
    spec["desktop.ini"] = "[.ShellClassInfo]"
    for d in ("Invoices", "Holiday", "Misc"):
        spec[f"{d}/note_{d}.pdf"] = f"pdf-in-{d}"
        spec[f"{d}/pic_{d}.jpg"] = f"jpg-in-{d}"
    spec.update(APP_FILES)
    spec.update(REPO_FILES)
    return {k: {"content": v, "mtime": OLD} for k, v in spec.items()}


def snapshot(root: Path) -> dict[str, tuple[str, int]]:
    """rel path -> (sha256 or '<dir>', mtime_ns) for files; directories as '<dir>'."""
    out: dict[str, tuple[str, int]] = {}
    for dp, dns, fns in os.walk(root):
        for d in dns:
            out[os.path.relpath(Path(dp) / d, root) + os.sep] = ("<dir>", 0)
        for f in fns:
            p = Path(dp) / f
            out[os.path.relpath(p, root)] = (
                hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
    return out


class Api:
    def __init__(self, c: TestClient) -> None:
        self.c = c
        self._h: dict[str, str] | None = None

    def hdr(self) -> dict[str, str]:
        if self._h is None:
            tok = self.c.get("/api/csrf").json()["token"]
            self._h = {"X-CSRF-Token": tok, "Origin": BASE}
        return self._h

    def get(self, url, **kw):
        return self.c.get(url, **kw)

    def post(self, url, json=None):
        return self.c.post(url, json=json, headers=self.hdr())

    def wait(self, job_id: str, timeout: float = 60.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            j = self.get(f"/api/jobs/{job_id}").json()
            if j["status"] in ("completed", "failed", "cancelled"):
                return j
            time.sleep(0.02)
        raise AssertionError("job timeout")

    def prescan(self, root: Path) -> dict:
        r = self.post("/api/scans/prescan", {"root": str(root)})
        assert r.status_code == 200, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return j["result"]

    def scan(self, root: Path, ext_filter: dict) -> int:
        r = self.post("/api/scans", {"root": str(root), "ext_filter": ext_filter})
        assert r.status_code == 200, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return r.json()["scan_id"]

    def plan(self, sid: int) -> dict:
        r = self.post(f"/api/scans/{sid}/plan", {"provider": "rules"})
        assert r.status_code == 200, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return j["result"]

    def proposals(self, sid: int) -> list[dict]:
        r = self.get(f"/api/proposals?scan_id={sid}&page_size=500")
        assert r.status_code == 200, r.text
        out = r.json()["items"]
        total = r.json().get("total", len(out))
        page = 2
        while len(out) < total:
            more = self.get(f"/api/proposals?scan_id={sid}&page_size=500&page={page}").json()
            if not more["items"]:
                break
            out += more["items"]
            page += 1
        return out

    def execute(self, sid: int) -> dict:
        r = self.post("/api/batches", {"scan_id": sid})
        assert r.status_code == 202, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return j["result"]

    def undo(self, batch_id: int) -> dict:
        r = self.post(f"/api/batches/{batch_id}/undo")
        assert r.status_code == 202, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return j["result"]


@pytest.fixture
def world(tmp_path):
    db = tmp_path / "db" / "t.db"
    app = create_app(config.Settings(), db, port=PORT, launch_token=TOKEN,
                     static_dir=tmp_path / "nostatic")
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code in (303, 404)
        yield Api(c), tmp_path, db


@pytest.fixture
def downloads(world):
    api, tmp, db = world
    root = tmp / "Downloads"
    root.mkdir()
    build_tree(root, downloads_spec())
    return api, root, db


def _protected_rel_paths(res: dict) -> dict[str, str]:
    return {i["rel_path"]: i["reason"] for i in res["protected_items"]}


# --------------------------------------------------------------------------- Downloads-like


def test_prescan_populates_extensions_and_lists_protected_folders(downloads):
    api, root, _ = downloads
    before = snapshot(root)
    res = api.prescan(root)
    assert res["root_protected"] is None
    by = {e["ext"]: e["count"] for e in res["extensions"]}
    assert by[".pdf"] == 120 + 3 and by[".exe"] == 40 and by[".dll"] == 1
    assert by[".xlsx"] == 60 and by[".jpg"] == 60 + 3
    assert res["total_files"] > 0

    prot = _protected_rel_paths(res)
    assert set(prot) == {APP_DIR, "repo"}  # the repo folder itself (it has a .git marker)
    assert res["protected_total"] == 2 == res["protected_skipped"]
    assert prot[APP_DIR].startswith("application folder (contains .exe and .dll;")
    assert ".git" in prot["repo"]
    for rel in prot:  # relative paths only, never outside the root
        assert not os.path.isabs(rel) and ".." not in Path(rel).parts
    assert str(root) not in repr(res["protected_items"])
    # protected content is not counted as sortable files
    assert APP_DIR not in repr(res["extensions"])
    assert snapshot(root) == before


def test_full_flow_allow_list_pdf_exe_then_undo_exact_snapshot(downloads):
    api, root, db = downloads
    initial = snapshot(root)
    protected_before = {k: v for k, v in initial.items()
                        if k.split(os.sep)[0] in (APP_DIR, "repo", "gcapi.dll", "desktop.ini")}
    assert any(k.startswith(APP_DIR) for k in protected_before)

    sid = api.scan(root, {"mode": "allow", "extensions": [".pdf", ".exe"]})
    detail = api.get(f"/api/scans/{sid}").json()
    assert detail["root_protected_reason"] is None
    assert detail["protected_total"] == 2
    assert {i["rel_path"] for i in detail["protected_items"]} == {APP_DIR, "repo"}
    assert snapshot(root) == initial

    api.plan(sid)
    props = api.proposals(sid)
    exts = {os.path.splitext(p["file_name"])[1].lower() for p in props}
    assert exts <= {".pdf", ".exe"}
    names = {p["file_name"] for p in props}
    assert "gcapi.dll" not in names and "desktop.ini" not in names
    assert "readme.pdf" not in names and "AcmeApp.exe" not in names
    assert "config" not in names and "HEAD" not in names
    assert sum(n.endswith("_setup.exe") for n in names) == 40
    assert sum(n.startswith("report_") for n in names) == 120
    for p in props:  # no proposal touches protected content
        src = str(p.get("rel_path") or p.get("src_rel_path") or "")
        assert not src.startswith(APP_DIR) and not src.startswith("repo")

    r = api.post("/api/proposals/bulk", {"filter": {"scan_id": sid}, "user_status": "approved"})
    assert r.status_code == 200, r.text
    assert r.json()["updated"] > 0
    res = api.execute(sid)
    assert res["failed"] == 0 and res["stale"] == 0
    assert res["executed"] == r.json()["updated"] >= 160

    after = snapshot(root)
    # pdfs and installers moved into _Sorted
    assert not (root / "report_000.pdf").exists()
    assert not (root / "tool00_setup.exe").exists()
    moved = {k for k in after if k not in initial and not k.endswith(os.sep)}
    assert all(k.startswith("_Sorted" + os.sep) for k in moved)
    assert {os.path.splitext(k)[1] for k in moved} == {".pdf", ".exe"}
    # subfolder pdfs are plain files and move too; app/repo/dll/ini/other types do not
    for k, v in protected_before.items():
        assert after[k] == v, f"{k} was touched"
    for rel in initial:
        if rel.endswith(os.sep) or os.path.splitext(rel)[1].lower() in (".pdf", ".exe"):
            continue
        assert after[rel] == initial[rel], f"{rel} changed"
    assert after[os.path.join(APP_DIR, "readme.pdf")] == initial[
        os.path.join(APP_DIR, "readme.pdf")]
    assert after["gcapi.dll"] == initial["gcapi.dll"]

    u = api.undo(res["batch_id"])
    assert u["errors"] == {} and u["undone"] == res["executed"]
    restored = snapshot(root)
    assert {k: v for k, v in restored.items() if not k.startswith("_Sorted")} == initial
    # nothing but (possibly empty) sorter folders left over
    leftovers = [k for k in restored if k not in initial and not k.endswith(os.sep)]
    assert leftovers == []


def test_dll_never_touched_when_not_selected_and_selectable_when_selected(downloads):
    api, root, _ = downloads
    initial = snapshot(root)
    sid = api.scan(root, {"mode": "allow", "extensions": [".dll"]})
    api.plan(sid)
    names = {p["file_name"] for p in api.proposals(sid)}
    assert "core.dll" not in names and "db.dll" not in names  # inside the app folder
    assert names <= {"gcapi.dll"}
    assert snapshot(root) == initial


def test_forged_approved_proposal_inside_app_folder_is_refused(downloads):
    api, root, db = downloads
    initial = snapshot(root)
    sid = api.scan(root, {"mode": "allow", "extensions": [".pdf", ".exe"]})
    api.plan(sid)
    target = root / APP_DIR / "readme.pdf"
    conn = connect(db)
    assert conn.execute("SELECT 1 FROM files WHERE scan_id=? AND name='readme.pdf'",
                        (sid,)).fetchone() is None  # never recorded
    st = target.stat()
    repo.insert_files(conn, sid, [repo.NewFile(
        rel_path=f"{APP_DIR}/readme.pdf", abs_path=str(target), name="readme.pdf", ext=".pdf",
        size=st.st_size, mtime_ns=st.st_mtime_ns, selected=True)])
    fid = conn.execute("SELECT MAX(id) m FROM files WHERE scan_id=?", (sid,)).fetchone()["m"]
    forged = repo.insert_proposal(conn, sid, fid, f"file:{fid}", "move", "Documents",
                                  "Documents/readme.pdf", 0.99, "forged", guard_status="ok")
    # only the forged proposal is approved
    conn.execute("UPDATE proposals SET user_status='pending' WHERE scan_id=? AND id<>?",
                 (sid, forged))
    conn.commit()
    repo.update_proposal(conn, forged, user_status="approved")

    res = api.execute(sid)
    assert res["executed"] == 0 and res["failed"] + res["stale"] == 1
    assert "PROTECTED_LOCATION" in " ".join(res["errors"].values())
    assert repo.get_proposal(conn, forged)["user_status"] in ("failed", "stale")
    conn.close()
    assert snapshot(root) == initial
    assert target.read_bytes() == b"app-manual-pdf"


# --------------------------------------------------------------------------- root cases


def _app_root(tmp: Path) -> Path:
    root = tmp / "ProgramRoot"
    root.mkdir()
    spec = {
        "Tool.exe": "exe", "Tool.dll": "dll", "Tool.exe.config": "cfg",
        "manual.pdf": "pdf", "license.txt": "lic", "data/readme.pdf": "inner",
    }
    build_tree(root, {k: {"content": v, "mtime": OLD} for k, v in spec.items()})
    return root


def test_app_root_prescan_reports_reason_and_nothing_moves(world):
    api, tmp, _ = world
    root = _app_root(tmp)
    initial = snapshot(root)
    res = api.prescan(root)
    assert res["root_protected"] and res["root_protected"]["reason"].startswith(
        "application folder (contains .exe and .dll;")
    assert res["total_files"] == 0 and res["extensions"] == []
    assert res["protected_total"] >= 1

    sid = api.scan(root, {"mode": "all"})
    d = api.get(f"/api/scans/{sid}").json()
    assert d["root_protected_reason"].startswith("application folder")
    api.plan(sid)
    assert api.proposals(sid) == []
    assert api.post("/api/batches", {"scan_id": sid}).status_code in (400, 409, 422)
    assert snapshot(root) == initial


def test_loose_uninstaller_in_downloads_protects_root_with_reason(world):
    api, tmp, _ = world
    root = tmp / "Downloads"
    root.mkdir()
    spec = {f"tool{i:02d}_setup.exe": f"i{i}" for i in range(40)}
    spec.update({f"doc_{i}.pdf": f"p{i}" for i in range(100)})
    spec.update({"gcapi.dll": "d", "unins000.exe": "u", "unins000.dat": "ud"})
    build_tree(root, {k: {"content": v, "mtime": OLD} for k, v in spec.items()})
    initial = snapshot(root)
    res = api.prescan(root)
    # safe direction: a stray Inno uninstaller is strong app evidence for the whole folder
    assert res["root_protected"] is not None
    assert "unins000.exe" in res["root_protected"]["reason"]
    assert res["total_files"] == 0
    sid = api.scan(root, {"mode": "all"})
    api.plan(sid)
    assert api.proposals(sid) == []
    assert snapshot(root) == initial
