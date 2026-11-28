import os
import threading

import pytest

from filesorter.errors import DestinationExists, VerificationError
from filesorter.fsutil import copying
from filesorter.fsutil.copying import copy_to_temp_verified, rename_no_overwrite
from filesorter.fsutil.hashing import Cancelled, sha256_file


def _mk(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data)
    return p


def _dst(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    return d


def test_identical_copy_preserves_mtime(tmp_path):
    src = _mk(tmp_path, "a.bin", b"hello world")
    os.utime(src, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    dst = _dst(tmp_path)
    h = sha256_file(src)
    temp, size, got = copy_to_temp_verified(src, dst, ".a.partial", h)
    assert temp.read_bytes() == b"hello world"
    assert size == 11 and got == h
    assert temp.stat().st_mtime_ns == src.stat().st_mtime_ns
    assert src.exists()


def test_zero_byte_file(tmp_path):
    src = _mk(tmp_path, "z", b"")
    dst = _dst(tmp_path)
    temp, size, _h = copy_to_temp_verified(src, dst, ".z.p", sha256_file(src))
    assert size == 0 and temp.read_bytes() == b""


def test_multi_chunk(tmp_path):
    data = os.urandom(3 * 1024 + 17)
    src = _mk(tmp_path, "big", data)
    dst = _dst(tmp_path)
    temp, size, _h = copy_to_temp_verified(src, dst, ".big.p", sha256_file(src), chunk=1024)
    assert temp.read_bytes() == data and size == len(data)


def test_corruption_removes_temp_and_raises(tmp_path, monkeypatch):
    src = _mk(tmp_path, "a", b"x" * 5000)
    dst = _dst(tmp_path)
    h = sha256_file(src)

    def bad_write(f, data):
        f.write(b"Y" + data[1:])

    monkeypatch.setattr(copying, "_write_chunk", bad_write)
    with pytest.raises(VerificationError):
        copy_to_temp_verified(src, dst, ".a.p", h)
    assert list(dst.iterdir()) == []
    assert src.read_bytes() == b"x" * 5000


def test_expected_hash_mismatch(tmp_path):
    src = _mk(tmp_path, "a", b"abc")
    dst = _dst(tmp_path)
    with pytest.raises(VerificationError):
        copy_to_temp_verified(src, dst, ".a.p", "0" * 64)
    assert list(dst.iterdir()) == []
    assert src.exists()


def test_existing_temp_not_clobbered(tmp_path):
    src = _mk(tmp_path, "a", b"abc")
    dst = _dst(tmp_path)
    (dst / ".a.p").write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        copy_to_temp_verified(src, dst, ".a.p", sha256_file(src))
    assert (dst / ".a.p").read_bytes() == b"keep"


def test_bad_temp_name(tmp_path):
    src = _mk(tmp_path, "a", b"abc")
    with pytest.raises(ValueError):
        copy_to_temp_verified(src, tmp_path, "sub/x", sha256_file(src))


def test_rename_ok(tmp_path):
    t = _mk(tmp_path, "t", b"1")
    f = tmp_path / "final"
    assert rename_no_overwrite(t, f) == f
    assert f.read_bytes() == b"1" and not t.exists()


def test_rename_onto_existing_raises_and_keeps_both(tmp_path):
    t = _mk(tmp_path, "t", b"new")
    f = _mk(tmp_path, "final", b"old")
    with pytest.raises(DestinationExists):
        rename_no_overwrite(t, f)
    assert t.read_bytes() == b"new" and f.read_bytes() == b"old"


def test_cancel(tmp_path):
    src = _mk(tmp_path, "a", b"abc")
    ev = threading.Event()
    ev.set()
    with pytest.raises(Cancelled):
        sha256_file(src, cancel=ev)


# ---- attribute preservation (Windows) ----------------------------------------

import sys  # noqa: E402

from filesorter.fsutil import winpaths as wp  # noqa: E402

_win = pytest.mark.skipif(sys.platform != "win32", reason="Windows attributes")
_H, _R, _A, _N = (
    wp.FILE_ATTRIBUTE_HIDDEN,
    wp.FILE_ATTRIBUTE_READONLY,
    wp.FILE_ATTRIBUTE_ARCHIVE,
    wp.FILE_ATTRIBUTE_NOT_CONTENT_INDEXED,
)


@pytest.fixture
def cleanup_attrs(tmp_path):
    yield
    for p in tmp_path.rglob("*"):
        wp.clear_attributes(p)


def _src_with(tmp_path, attrs):
    src = _mk(tmp_path, "s.bin", b"payload")
    os.utime(src, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))
    wp.set_attributes(src, attrs)
    # set_attributes(0) gives NORMAL; make an explicit ARCHIVE-cleared source
    return src


@_win
@pytest.mark.parametrize("attrs", [_H, _H | _A, _R, _H | _R, _N, 0], ids=str)
def test_attributes_preserved(tmp_path, cleanup_attrs, attrs):
    src = _src_with(tmp_path, attrs)
    src_attrs = wp.attributes(src)
    expected = src_attrs & wp.PRESERVED_ATTRIBUTES
    if attrs == 0:
        assert not expected & _A  # cleared archive bit case
    dst = _dst(tmp_path)
    temp, _size, _h = copy_to_temp_verified(src, dst, ".s.p", sha256_file(src))
    assert wp.attributes(temp) & wp.PRESERVED_ATTRIBUTES == expected
    final = rename_no_overwrite(temp, dst / "s.bin")
    # Windows itself sets ARCHIVE on a renamed file, so only that bit may differ.
    keep = wp.PRESERVED_ATTRIBUTES & ~_A
    assert wp.attributes(final) & keep == expected & keep
    assert wp.attributes(final) & _A or not expected & _A
    assert final.stat().st_mtime_ns == src.stat().st_mtime_ns
    assert wp.attributes(src) == src_attrs


@_win
def test_corruption_with_hidden_readonly_leaves_no_temp(tmp_path, monkeypatch, cleanup_attrs):
    src = _src_with(tmp_path, _H | _R)
    before = wp.attributes(src)
    dst = _dst(tmp_path)
    h = sha256_file(src)
    monkeypatch.setattr(copying, "_write_chunk", lambda f, d: f.write(b"Y" + d[1:]))
    with pytest.raises(VerificationError):
        copy_to_temp_verified(src, dst, ".s.p", h)
    assert list(dst.iterdir()) == []
    assert wp.attributes(src) == before


@_win
def test_set_attributes_failure_removes_temp(tmp_path, monkeypatch, cleanup_attrs):
    src = _src_with(tmp_path, _H | _R)
    before = wp.attributes(src)
    dst = _dst(tmp_path)

    def boom(path, attrs):
        if attrs & wp.PRESERVED_ATTRIBUTES:
            raise OSError("nope")
        # cleanup (attrs == 0) must still work so the temp can be removed
        real_set(path, attrs)

    real_set = wp.set_attributes

    monkeypatch.setattr(wp, "set_attributes", boom)
    with pytest.raises(OSError):
        copy_to_temp_verified(src, dst, ".s.p", sha256_file(src))
    assert list(dst.iterdir()) == []
    assert src.read_bytes() == b"payload"
    assert wp.attributes(src) == before


@_win
def test_attributes_applied_after_verification(tmp_path, monkeypatch, cleanup_attrs):
    """The temp file must still be writable/plain while it is hashed."""
    src = _src_with(tmp_path, _R | _H)
    dst = _dst(tmp_path)
    seen = []
    real = copying.sha256_file

    def spy(p, **kw):
        seen.append(wp.attributes(p) & _R)
        return real(p, **kw)

    monkeypatch.setattr(copying, "sha256_file", spy)
    copy_to_temp_verified(src, dst, ".s.p", real(src))
    assert seen == [0]


@_win
def test_round_trip_hidden(tmp_path, cleanup_attrs):
    src = _src_with(tmp_path, _H)
    dst = _dst(tmp_path)
    t1, _s, h = copy_to_temp_verified(src, dst, ".s.p", sha256_file(src))
    moved = rename_no_overwrite(t1, dst / "s.bin")
    t2, _s, _h = copy_to_temp_verified(moved, tmp_path, ".back.p", h)
    back = rename_no_overwrite(t2, tmp_path / "back.bin")
    assert wp.is_hidden(wp.attributes(back))
