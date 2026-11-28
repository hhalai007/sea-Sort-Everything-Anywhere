"""Verified copy to a temp name and no-overwrite rename. Never deletes a source."""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import sys
from pathlib import Path
from typing import BinaryIO

from filesorter.errors import DestinationExists, VerificationError
from filesorter.fsutil import winpaths
from filesorter.fsutil.hashing import CHUNK, long_path, sha256_file

_IS_WINDOWS = sys.platform == "win32"


def _write_chunk(f: BinaryIO, data: bytes) -> None:
    """Single write point (tests monkeypatch this to inject corruption)."""
    f.write(data)


def _remove_quiet(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def copy_to_temp_verified(
    src: str | os.PathLike[str],
    dst_dir: str | os.PathLike[str],
    temp_name: str,
    expected_hash: str,
    chunk: int = CHUNK,
) -> tuple[Path, int, str]:
    """Copy src to dst_dir/temp_name, fsync, copy metadata, re-hash and verify.

    The destination directory must already exist. The temp file must not exist.
    On any mismatch (source vs expected_hash, or temp vs source) the temp file is
    deleted and VerificationError is raised. The source is never modified.
    Returns (temp_path, size, sha256_hex).
    """
    if os.path.basename(temp_name) != temp_name or temp_name in ("", ".", ".."):
        raise ValueError("temp_name must be a bare file name")
    src_l = long_path(Path(src))
    temp_path = Path(dst_dir) / temp_name
    temp_l = long_path(temp_path)

    h = hashlib.sha256()
    size = 0
    created = False
    try:
        with open(src_l, "rb") as fin, open(temp_l, "xb") as fout:
            created = True
            while True:
                data = fin.read(chunk)
                if not data:
                    break
                h.update(data)
                size += len(data)
                _write_chunk(fout, data)
            fout.flush()
            os.fsync(fout.fileno())
        src_hash = h.hexdigest()
        if src_hash != expected_hash.lower():
            raise VerificationError(
                f"source hash {src_hash} differs from expected {expected_hash}"
            )
        # Verify first, while the temp file is still plain and writable.
        if os.path.getsize(temp_l) != size:
            raise VerificationError("temp file size mismatch after copy")
        temp_hash = sha256_file(temp_path, chunk=chunk)
        if temp_hash != src_hash:
            raise VerificationError("temp file hash mismatch after copy")
        # Metadata last: times, then attributes (may make the file read-only/hidden).
        src_attrs = winpaths.attributes(src_l) if _IS_WINDOWS else 0
        src_mtime_ns = os.stat(src_l).st_mtime_ns
        shutil.copystat(src_l, temp_l)
        if _IS_WINDOWS:
            winpaths.set_attributes(temp_l, src_attrs)
        if os.stat(temp_l).st_mtime_ns != src_mtime_ns:
            raise VerificationError("temp file mtime mismatch after copy")
    except BaseException:
        if created:
            if _IS_WINDOWS:
                winpaths.clear_attributes(temp_l)
            _remove_quiet(temp_l)
        raise
    return temp_path, size, src_hash


def rename_no_overwrite(
    temp: str | os.PathLike[str], final: str | os.PathLike[str]
) -> Path:
    """Rename temp to final. Raises DestinationExists if final exists; never replaces."""
    temp_l = long_path(Path(temp))
    final_l = long_path(Path(final))
    if os.path.lexists(final_l):
        raise DestinationExists(f"destination exists: {final}")
    try:
        # os.rename fails on Windows if the target exists; the lexists pre-check above
        # also keeps POSIX from replacing.
        os.rename(temp_l, final_l)
    except FileExistsError as exc:
        raise DestinationExists(f"destination exists: {final}") from exc
    return Path(final)
