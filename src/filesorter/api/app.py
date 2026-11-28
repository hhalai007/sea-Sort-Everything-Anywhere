"""Application factory: security middleware, routers, jobs, static dashboard, startup recovery."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles

from filesorter import __version__
from filesorter.api import (
    routes_batches,
    routes_dialogs,
    routes_proposals,
    routes_quarantine,
    routes_scans,
    routes_settings,
)
from filesorter.api.deps import get_jobs, get_security, get_settings
from filesorter.api.jobs import JobRunner
from filesorter.api.schemas import (
    CsrfOut,
    HealthOut,
    JobStatus,
    RootValidateRequest,
    RootValidateResponse,
)
from filesorter.api.security import CSRF_COOKIE, SESSION_COOKIE, SecurityMiddleware, SecurityState
from filesorter.config import Settings, app_home
from filesorter.db.connection import connect
from filesorter.guard.roots import check_scan_root
from filesorter.ops import instance_lock

log = logging.getLogger("filesorter.api")

DEFAULT_PORT = 8766
STATIC_DIR = Path(__file__).resolve().parent.parent / "web" / "static"

core = APIRouter()


@core.get("/api/health", response_model=HealthOut)
def health() -> HealthOut:
    return HealthOut(ok=True, version=__version__)


@core.get("/api/csrf", response_model=CsrfOut)
def csrf(
    request: Request, response: Response, sec: Annotated[SecurityState, Depends(get_security)]
):
    token = sec.csrf_for(request.cookies.get(SESSION_COOKIE, ""))
    response.set_cookie(CSRF_COOKIE, token, httponly=False, samesite="strict", path="/")
    return CsrfOut(token=token)


@core.post("/api/roots/validate", response_model=RootValidateResponse)
def validate_root(
    body: RootValidateRequest, settings: Annotated[Settings, Depends(get_settings)]
) -> RootValidateResponse:
    reasons = check_scan_root(body.path, app_home(), settings)
    if reasons:
        return RootValidateResponse(ok=False, normalized=None, reasons=reasons)
    return RootValidateResponse(
        ok=True, normalized=os.path.realpath(body.path.strip()), reasons=[]
    )


@core.get("/api/jobs/{job_id}", response_model=JobStatus)
def job_status(job_id: str, jobs: Annotated[JobRunner, Depends(get_jobs)]):
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="unknown job")
    return job.to_dict()


def _run_recovery(app: FastAPI) -> None:
    """Run crash recovery if the ops.recovery module is importable (guarded import)."""
    try:
        from filesorter.ops.recovery import recover
    except ImportError:
        log.info("ops.recovery not available; skipping startup recovery")
        return
    conn = connect(app.state.db_path)
    try:
        report = recover(conn, app.state.settings)
        app.state.recovery_report = report
        log.info("startup recovery: %s", report)
    except Exception:  # noqa: BLE001 - never block startup, History surfaces leftovers
        log.exception("startup recovery failed")
    finally:
        conn.close()


def create_app(
    settings: Settings,
    db_path: str | os.PathLike[str],
    *,
    port: int = DEFAULT_PORT,
    launch_token: str | None = None,
    static_dir: Path | None = None,
) -> FastAPI:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive per-process instance lock (re-entrant); raises InstanceLocked if another
    # process owns it, before any DB access or recovery.
    instance_lock.acquire(db_path.parent)
    connect(db_path).close()  # create + migrate eagerly

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        _run_recovery(app)
        try:
            yield
        finally:
            app.state.jobs.shutdown()

    # No interactive docs / OpenAPI: nothing but the dashboard API is exposed.
    app = FastAPI(
        title="AI File Sorter", version=__version__, lifespan=lifespan,
        docs_url=None, redoc_url=None, openapi_url=None,
    )
    app.state.settings = settings
    app.state.db_path = db_path
    app.state.jobs = JobRunner()
    app.state.security = SecurityState(port, launch_token)
    app.state.recovery_report = None

    app.add_middleware(SecurityMiddleware, state=app.state.security)

    app.include_router(core)
    for mod in (routes_scans, routes_proposals, routes_batches, routes_quarantine,
                routes_settings, routes_dialogs):
        app.include_router(mod.router)

    sdir = static_dir if static_dir is not None else STATIC_DIR
    if sdir.is_dir():
        # Mounted last so it never shadows /api routes.
        app.mount("/", StaticFiles(directory=sdir, html=True), name="static")
    return app
