from __future__ import annotations

import os
from pathlib import Path

import pytest
from tests.helpers.tree import build_tree
from tests.helpers.winfs import (
    FILE_ATTRIBUTE_HIDDEN,
    FILE_ATTRIBUTE_READONLY,
    FILE_ATTRIBUTE_SYSTEM,
    hold_exclusive_lock,
    make_junction,
    set_attributes,
)

from filesorter.fsutil import winpaths as wp
from filesorter.fsutil.probe import FsProbe, RealFsProbe

pytestmark = pytest.mark.windows


def test_to_long_prefix(tmp_path: Path) -> None:
    assert wp.to_long(tmp_path).startswith("\\\\?\\")
    assert wp.to_long("\\\\?\\C:\\x") == "\\\\?\\C:\\x"
    assert wp.to_long("\\\\srv\\share\\a") == "\\\\?\\UNC\\srv\\share\\a"


def test_is_within_basic_and_case(tmp_path: Path) -> None:
    root = tmp_path / "Root"
    (root / "sub").mkdir(parents=True)
    f = root / "sub" / "a.txt"
    f.write_text("x")
    assert wp.is_within(f, root)
    assert wp.is_within(root, root)
    assert wp.is_within(str(f).upper(), str(root).lower())
    assert not wp.is_within(tmp_path, root)
    # sibling with common string prefix
    (tmp_path / "Root2").mkdir()
    assert not wp.is_within(tmp_path / "Root2" / "a", root)


def test_is_within_dotdot_tricks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "other").mkdir()
    assert not wp.is_within(str(root) + "\\..\\other", root)
    assert not wp.is_within(str(root) + "\\sub\\..\\..\\other", root)
    assert not wp.is_within(root / ".." / "root" / "x", root)


def test_junction_reparse_detection(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    build_tree(tmp_path, {"root/a.txt": "a", "outside/secret.txt": "s"})
    link = root / "link"
    make_junction(link, outside)
    assert wp.is_reparse(wp.attributes(link))
    assert not wp.is_reparse(wp.attributes(root / "a.txt"))
    assert wp.has_reparse_ancestor(link / "secret.txt", root)
    assert wp.has_reparse_ancestor(link, root)
    assert wp.has_reparse_ancestor(link / "new" / "dest.txt", root)  # non-existent tail
    assert not wp.has_reparse_ancestor(root / "a.txt", root)
    assert not wp.has_reparse_ancestor(root / "newdir" / "b.txt", root)
    # realpath resolves out of root
    assert not wp.is_within(link / "secret.txt", root)
    assert wp.has_reparse_ancestor(tmp_path / "elsewhere" / "x", root)  # not under root


def test_lock_detection(tmp_path: Path) -> None:
    f = tmp_path / "locked.bin"
    f.write_bytes(b"data")
    assert not wp.is_locked(f)
    with hold_exclusive_lock(f):
        assert wp.is_locked(f)
    assert not wp.is_locked(f)
    assert not wp.is_locked(tmp_path / "missing.bin")


def test_office_owner_file(tmp_path: Path) -> None:
    doc = tmp_path / "report.docx"
    doc.write_text("x")
    assert not wp.office_owner_file_exists(doc)
    (tmp_path / "~$report.docx").write_text("owner")
    assert wp.office_owner_file_exists(doc)
    longdoc = tmp_path / "quarterly-report.docx"
    longdoc.write_text("x")
    (tmp_path / "~$arterly-report.docx").write_text("owner")
    assert wp.office_owner_file_exists(longdoc)


def test_attribute_helpers(tmp_path: Path) -> None:
    f = tmp_path / "a.txt"
    f.write_text("x")
    a = wp.attributes(f)
    assert not wp.is_hidden(a) and not wp.is_system(a) and not wp.is_readonly(a)
    set_attributes(f, FILE_ATTRIBUTE_HIDDEN)
    assert wp.is_hidden(wp.attributes(f))
    set_attributes(f, FILE_ATTRIBUTE_SYSTEM | FILE_ATTRIBUTE_HIDDEN)
    a = wp.attributes(f)
    assert wp.is_system(a) and wp.is_hidden(a)
    set_attributes(f, FILE_ATTRIBUTE_READONLY)
    assert wp.is_readonly(wp.attributes(f))
    set_attributes(f, 0x80)  # normal, so tmp cleanup works
    assert wp.is_cloud_placeholder(0x1000)
    assert wp.is_cloud_placeholder(0x40000)
    assert wp.is_cloud_placeholder(0x400000)
    assert not wp.is_cloud_placeholder(0x20)


@pytest.mark.parametrize(
    "name",
    ["CON", "con", "NUL.txt", "com1.log", "LPT9", "a.", "a ", "a?b", "a<b", 'a"b', "a|b",
     "a*b", "a:b", "a\x01b", "", "AUX .txt"],
)
def test_illegal_names(name: str) -> None:
    assert wp.illegal_name_reason(name) is not None


@pytest.mark.parametrize(
    "name", ["a.txt", "console.txt", "COM10", "LPT0", "file (1).pdf", ".hidden"]
)
def test_legal_names(name: str) -> None:
    assert wp.illegal_name_reason(name) is None


def test_long_path_readable(tmp_path: Path) -> None:
    d = str(tmp_path)
    while len(d) < 300:
        d = os.path.join(d, "d" * 40)
    long_dir = wp.to_long(d)
    os.makedirs(long_dir)
    f = os.path.join(d, "file.txt")
    assert len(f) > 260
    with open(wp.to_long(f), "wb") as fh:
        fh.write(b"hello")
    probe = RealFsProbe()
    p = Path(f)
    assert probe.exists(p)
    assert probe.stat(p).st_size == 5
    assert probe.listdir(Path(d)) == ["file.txt"]
    with open(wp.to_long(f), "rb") as fh:
        assert fh.read() == b"hello"
    assert not wp.is_locked(f)
    assert not wp.is_reparse(wp.attributes(f))


def test_volume_and_free_space(tmp_path: Path) -> None:
    assert wp.free_bytes(tmp_path) > 0
    assert wp.free_bytes(tmp_path / "not" / "yet") > 0
    assert wp.volume_id(tmp_path / "not" / "yet") == wp.volume_id(tmp_path)
    assert wp.total_bytes(tmp_path) >= wp.free_bytes(tmp_path)


def test_long_paths_enabled_is_bool() -> None:
    assert isinstance(wp.long_paths_enabled(), bool)


def test_real_probe_satisfies_protocol(tmp_path: Path) -> None:
    probe = RealFsProbe()
    assert isinstance(probe, FsProbe)
    f = tmp_path / "x.txt"
    assert not probe.exists(f)
    f.write_text("abc")
    assert probe.exists(f)
    assert probe.stat(f).st_size == 3
    assert probe.is_within(f, tmp_path)
    assert not probe.is_locked(f)
    assert not probe.has_reparse_ancestor(f, tmp_path)
    assert probe.attributes(f) & 0x20
    assert probe.volume_id(f) == wp.volume_id(f)


def test_set_attributes_masks_and_normal(tmp_path: Path) -> None:
    f = tmp_path / "m.txt"
    f.write_text("x")
    try:
        wp.set_attributes(f, wp.FILE_ATTRIBUTE_HIDDEN | 0x10 | 0x400)
        assert wp.attributes(f) & ~wp.FILE_ATTRIBUTE_ARCHIVE == wp.FILE_ATTRIBUTE_HIDDEN
        assert not wp.attributes(f) & 0x10 and not wp.attributes(f) & 0x400
        wp.set_attributes(f, 0)
        assert not wp.attributes(f) & (
            wp.FILE_ATTRIBUTE_HIDDEN | wp.FILE_ATTRIBUTE_READONLY | wp.FILE_ATTRIBUTE_SYSTEM
        )
        wp.set_attributes(f, wp.FILE_ATTRIBUTE_READONLY | wp.FILE_ATTRIBUTE_NOT_CONTENT_INDEXED)
        assert wp.attributes(f) & wp.PRESERVED_ATTRIBUTES == (
            wp.FILE_ATTRIBUTE_READONLY | wp.FILE_ATTRIBUTE_NOT_CONTENT_INDEXED
        )
    finally:
        wp.clear_attributes(f)


def test_set_attributes_missing_raises_and_clear_does_not(tmp_path: Path) -> None:
    missing = tmp_path / "nope.txt"
    with pytest.raises(OSError):
        wp.set_attributes(missing, wp.FILE_ATTRIBUTE_HIDDEN)
    wp.clear_attributes(missing)
