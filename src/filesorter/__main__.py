"""``python -m filesorter serve|recover``. The server binds to 127.0.0.1 only."""

from __future__ import annotations

import argparse
import socket
import sys
import threading
import time
import webbrowser

LOOPBACK = "127.0.0.1"
LOCKED_EXIT = 3
PORT_BUSY_EXIT = 4
PREFERRED_PORT = 8766
READY_TIMEOUT = 15.0
POLL_INTERVAL = 0.1


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="filesorter")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="start the local dashboard")
    s.add_argument("--host", default=LOOPBACK, help="must be 127.0.0.1 (loopback only)")
    s.add_argument("--port", type=int, default=None,
                   help="default: 8766 if free, otherwise an automatic free port; 0 = automatic")
    s.add_argument("--no-browser", action="store_true")
    sub.add_parser("recover", help="repair incomplete journal entries and exit")
    return p


def _free_port() -> int:
    with socket.socket() as s:
        s.bind((LOOPBACK, 0))
        return int(s.getsockname()[1])


def _can_bind(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind((LOOPBACK, port))
        except OSError:
            return False
    return True


def _wait_ready(port: int, timeout: float | None = None) -> bool:
    """Poll a TCP connect until the server accepts connections or the timeout passes."""
    deadline = time.monotonic() + (READY_TIMEOUT if timeout is None else timeout)
    while True:
        try:
            with socket.create_connection((LOOPBACK, port), timeout=0.5):
                return True
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_INTERVAL)


def _open_when_ready(url: str, port: int) -> None:
    if _wait_ready(port):
        webbrowser.open(url)


def _lock(home) -> bool:
    """Take the app-wide instance lock before any DB access or recovery."""
    from filesorter.ops import instance_lock

    try:
        instance_lock.acquire(home)
    except instance_lock.InstanceLocked:
        print(f"{instance_lock.MESSAGE} (lock: {home / instance_lock.LOCK_NAME}); "
              "exiting without changes.", file=sys.stderr, flush=True)
        return False
    return True


def _serve(args: argparse.Namespace) -> int:
    import secrets

    import uvicorn

    from filesorter import config
    from filesorter.api.app import create_app

    settings = config.load()
    home = config.app_home()
    home.mkdir(parents=True, exist_ok=True)
    if not _lock(home):
        return LOCKED_EXIT
    if args.port is None:
        if _can_bind(PREFERRED_PORT):
            port = PREFERRED_PORT
        else:
            port = _free_port()
            print(f"Port {PREFERRED_PORT} is in use by another program; "
                  f"using port {port} instead.", flush=True)
    elif args.port == 0:
        port = _free_port()
    elif _can_bind(args.port):
        port = args.port
    else:
        from filesorter.ops import instance_lock

        instance_lock.release(home)
        print(f"filesorter: port {args.port} is already in use; pick another with --port, "
              "or omit --port to choose automatically", file=sys.stderr, flush=True)
        return PORT_BUSY_EXIT
    token = secrets.token_urlsafe(32)
    app = create_app(settings, home / "filesorter.db", port=port, launch_token=token)
    url = f"http://{LOOPBACK}:{port}/?t={token}"
    print(f"AI File Sorter dashboard: {url}", flush=True)
    if not args.no_browser:
        threading.Thread(target=_open_when_ready, args=(url, port), daemon=True).start()
    try:
        uvicorn.run(app, host=LOOPBACK, port=port, log_level="info")
    except SystemExit as e:  # uvicorn exits via sys.exit(1) when it cannot bind/start
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if code != 0:
            print(f"filesorter: the server could not start on port {port} "
                  "(is it in use?); try again or pass a different --port",
                  file=sys.stderr, flush=True)
            return code
    except OSError as e:
        print(f"filesorter: the server could not start on port {port}: {e}",
              file=sys.stderr, flush=True)
        return PORT_BUSY_EXIT
    return 0


def _recover() -> int:
    from filesorter import config
    from filesorter.db.connection import connect
    from filesorter.ops.recovery import recover

    home = config.app_home()
    home.mkdir(parents=True, exist_ok=True)
    if not _lock(home):
        return LOCKED_EXIT
    conn = connect(home / "filesorter.db")
    try:
        print(recover(conn, config.load()))
    finally:
        conn.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)  # exits non-zero (2) on bad usage
    if args.cmd == "serve":
        if args.host != LOOPBACK:
            parser.error(f"refusing --host {args.host!r}: only {LOOPBACK} is allowed")
        if args.port is not None and not 0 <= args.port <= 65535:
            parser.error("--port must be 0..65535")
        return _serve(args)
    return _recover()


if __name__ == "__main__":
    sys.exit(main())
