"""Native folder picker for the Scan page.

The dashboard only listens on 127.0.0.1 and runs on the user's own computer, so the server can
open the operating system's folder window and hand the chosen path back to the page (a browser
cannot reveal absolute paths). The window runs in a separate Python process (tkinter), never in
a server thread: it can be killed on timeout and cannot block or crash the server.

The child's output is untrusted. The parent re-validates it (absolute, exists, is a folder) and
runs the same scan-root checks as ``/api/roots/validate``. Nothing is written to disk.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from filesorter.api.deps import get_settings
from filesorter.config import Settings, app_home
from filesorter.guard.roots import check_scan_root

log = logging.getLogger("filesorter.api.dialogs")

router = APIRouter()

PICKER_TIMEOUT_S = 600.0
MAX_PATH_CHARS = 4096
UNAVAILABLE_MSG = "The folder window is not available on this system. Type the folder path instead."
BUSY_MSG = "A folder window is already open. Finish or close it first."
TIMEOUT_MSG = "The folder window was open too long and was closed. Try again or type the path."

# The child receives the initial folder only through argv[1] (never inside this text).
_SCRIPT = r"""
import json, sys
import tkinter
from tkinter import filedialog
root = tkinter.Tk()
try:
    root.withdraw()
    try:
        root.attributes('-topmost', True)
    except Exception:
        pass
    kw = dict(mustexist=True, title='Choose the folder to sort')
    if len(sys.argv) > 1 and sys.argv[1]:
        kw['initialdir'] = sys.argv[1]
    chosen = filedialog.askdirectory(**kw)
finally:
    root.destroy()
sys.stdout.write(json.dumps({'path': chosen or ''}) + '\n')
"""


class PickerTimeout(Exception):
    """The child outlived the hard timeout and was killed."""


class PickerUnavailable(Exception):
    """tkinter is missing or the child failed."""


def run_picker_subprocess(initial: str | None, timeout: float = PICKER_TIMEOUT_S) -> str:
    """Run the folder window in a child process and return its raw stdout text.

    Module-level so tests can replace it (tests must never open a real window).
    """
    argv = [sys.executable, "-I", "-c", _SCRIPT, initial or ""]
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("FILESORTER_")}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv list, no shell
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, shell=False, creationflags=flags,
        )
    except OSError as exc:
        raise PickerUnavailable("could not start the helper process") from exc
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.communicate()
        raise PickerTimeout from exc
    if proc.returncode != 0:
        raise PickerUnavailable("helper process failed")
    return out.decode("utf-8", errors="replace")


# ----------------------------------------------------------------------------- helpers

_lock = threading.Lock()


def _has_control(s: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in s)


def _clean_initial(initial: str | None) -> str | None:
    """The starting folder is a convenience only: ignored unless it is an existing local folder."""
    if not isinstance(initial, str):
        return None
    raw = initial.strip()
    if not raw or len(raw) > MAX_PATH_CHARS or _has_control(raw):
        return None
    if raw.startswith("\\\\") or raw.startswith("//"):
        return None
    try:
        if not os.path.isabs(raw):
            return None
        norm = os.path.normpath(raw)
        return norm if os.path.isdir(norm) else None
    except (OSError, ValueError):
        return None


def _parse_child(out: str) -> str | None:
    """Return the chosen path, or None when cancelled. Raises PickerUnavailable on garbage."""
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if len(out) > 3 * MAX_PATH_CHARS or not lines:
        raise PickerUnavailable("no usable answer")
    try:
        data = json.loads(lines[-1])
    except ValueError as exc:
        raise PickerUnavailable("unreadable answer") from exc
    if not isinstance(data, dict) or "path" not in data:
        raise PickerUnavailable("unexpected answer")
    p = data["path"]
    if p is None or p == "":
        return None
    if not isinstance(p, str):
        raise PickerUnavailable("unexpected answer")
    return p


# ----------------------------------------------------------------------------- route


class PickFolderRequest(BaseModel):
    initial: str | None = None


class PickFolderResponse(BaseModel):
    path: str | None
    cancelled: bool
    ok: bool
    reasons: list[str]


def _bad(reason: str) -> PickFolderResponse:
    return PickFolderResponse(path=None, cancelled=False, ok=False, reasons=[reason])


@router.post("/api/dialogs/pick-folder", response_model=PickFolderResponse)
async def pick_folder(
    body: PickFolderRequest, settings: Annotated[Settings, Depends(get_settings)]
) -> PickFolderResponse:
    if not _lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail=BUSY_MSG)
    try:
        initial = _clean_initial(body.initial)
        try:
            out = await asyncio.to_thread(run_picker_subprocess, initial, PICKER_TIMEOUT_S)
            chosen = _parse_child(out)
        except PickerTimeout:
            raise HTTPException(status_code=504, detail=TIMEOUT_MSG) from None
        except PickerUnavailable:
            log.info("folder picker unavailable")
            raise HTTPException(status_code=503, detail=UNAVAILABLE_MSG) from None
    finally:
        _lock.release()

    if chosen is None:
        return PickFolderResponse(path=None, cancelled=True, ok=False, reasons=[])
    raw = chosen.strip()
    if not raw or len(raw) > MAX_PATH_CHARS or _has_control(raw):
        return _bad("The folder window returned an unusable path.")
    if not os.path.isabs(raw):
        return _bad("The folder window returned a path that is not absolute.")
    norm = os.path.normpath(raw)
    try:
        if not os.path.isdir(norm):
            return _bad("The chosen path is not an existing folder.")
    except (OSError, ValueError):
        return _bad("The chosen path is not an existing folder.")
    reasons = check_scan_root(norm, app_home(), settings)
    if reasons:
        return PickFolderResponse(path=None, cancelled=False, ok=False, reasons=list(reasons))
    return PickFolderResponse(path=norm, cancelled=False, ok=True, reasons=[])
