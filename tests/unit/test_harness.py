import os
import subprocess
import sys

import pytest
from tests.helpers import winfs
from tests.helpers.tree import build_tree

win_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


def test_home_isolated(tmp_path):
    assert os.environ["FILESORTER_HOME"].startswith(str(tmp_path))


def test_build_tree(tmp_path):
    out = build_tree(tmp_path, {
        "a.txt": "hi",
        "d/b.bin": {"content": b"xx", "mtime": 1_000_000_000},
        "empty": None,
    })
    assert (tmp_path / "a.txt").read_text() == "hi"
    assert int((tmp_path / "d" / "b.bin").stat().st_mtime) == 1_000_000_000
    assert (tmp_path / "empty").is_dir()
    assert set(out) == {"a.txt", "d/b.bin", "empty"}


def test_build_tree_refuses_escape(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    with pytest.raises(ValueError):
        build_tree(root, {"../evil.txt": "x"})


@pytest.mark.windows
@win_only
def test_junction_detected(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / "f.txt").write_text("x")
    link = tmp_path / "link"
    winfs.make_junction(link, target)
    assert winfs.get_attributes(link) & winfs.FILE_ATTRIBUTE_REPARSE_POINT
    assert (link / "f.txt").exists()


@pytest.mark.windows
@win_only
def test_exclusive_lock(tmp_path):
    f = tmp_path / "locked.txt"
    f.write_text("x")
    with winfs.hold_exclusive_lock(f):
        with pytest.raises(OSError):
            open(f, "rb").close()
    open(f, "rb").close()


@pytest.mark.windows
@win_only
def test_hidden_system_attributes(tmp_path):
    f = tmp_path / "h.txt"
    f.write_text("x")
    winfs.set_attributes(f, winfs.FILE_ATTRIBUTE_HIDDEN | winfs.FILE_ATTRIBUTE_SYSTEM)
    a = winfs.get_attributes(f)
    assert a & winfs.FILE_ATTRIBUTE_HIDDEN and a & winfs.FILE_ATTRIBUTE_SYSTEM
    assert os.stat(f).st_file_attributes & winfs.FILE_ATTRIBUTE_HIDDEN
    winfs.set_attributes(f, winfs.FILE_ATTRIBUTE_NORMAL)  # so tmp cleanup works


def test_symlink_helper_skips_or_works(tmp_path):
    t = tmp_path / "t.txt"
    t.write_text("x")
    link = tmp_path / "l.txt"
    winfs.make_symlink(link, t)
    assert link.is_symlink()


def test_real_claude_blocked_run():
    with pytest.raises(RuntimeError, match="blocked"):
        subprocess.run(["claude", "--help"])


def test_real_claude_blocked_popen_exe_path():
    with pytest.raises(RuntimeError, match="blocked"):
        subprocess.Popen([r"C:\x\bin\Claude.EXE", "-p"])


def test_other_subprocess_allowed():
    r = subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True, text=True)
    assert r.stdout.strip() == "1"
