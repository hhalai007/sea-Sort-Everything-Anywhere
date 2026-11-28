"""Single-worker background job runner with progress and cancellation.

All jobs (pre-scan, scan, plan, execute, undo, ...) share ONE worker thread, so two mutating jobs
can never run concurrently. ``submit`` returns immediately; clients poll ``get``.
"""

from __future__ import annotations

import queue
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

QUEUED, RUNNING, COMPLETED, FAILED, CANCELLED = (
    "queued", "running", "completed", "failed", "cancelled",
)
_MAX_KEPT = 200


class Job:
    def __init__(self, kind: str, fn: Callable[[Job], Any]) -> None:
        self.id = uuid.uuid4().hex
        self.kind = kind
        self.fn = fn
        self.status = QUEUED
        self.done = 0
        self.total = 0
        self.result: Any = None
        self.error: str | None = None
        self.cancel_event = threading.Event()
        self.created = time.time()
        self._lock = threading.Lock()

    def progress(self, done: int, total: int = 0) -> None:
        with self._lock:
            self.done = done
            if total:
                self.total = total

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "job_id": self.id,
                "kind": self.kind,
                "status": self.status,
                "progress": {"done": self.done, "total": self.total},
                "result": self.result,
                "error": self.error,
            }


class JobRunner:
    def __init__(self) -> None:
        self._q: queue.Queue[Job | None] = queue.Queue()
        self._jobs: OrderedDict[str, Job] = OrderedDict()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._loop, name="filesorter-jobs", daemon=True)
        self._started = False

    def start(self) -> None:
        if not self._started:
            self._started = True
            self._thread.start()

    def submit(self, kind: str, fn: Callable[[Job], Any]) -> Job:
        self.start()
        job = Job(kind, fn)
        with self._lock:
            self._jobs[job.id] = job
            self._trim()
        self._q.put(job)
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None:
            return False
        job.cancel_event.set()
        return True

    def busy(self, kind: str | None = None) -> bool:
        """True if a job (optionally of ``kind``) is queued or running."""
        with self._lock:
            return any(
                j.status in (QUEUED, RUNNING) and (kind is None or j.kind == kind)
                for j in self._jobs.values()
            )

    def shutdown(self, timeout: float = 5.0) -> None:
        with self._lock:
            for j in self._jobs.values():
                j.cancel_event.set()
        if self._started:
            self._q.put(None)
            self._thread.join(timeout)

    def _trim(self) -> None:
        while len(self._jobs) > _MAX_KEPT:
            for jid, j in self._jobs.items():
                if j.status not in (QUEUED, RUNNING):
                    del self._jobs[jid]
                    break
            else:
                return

    def _loop(self) -> None:
        while True:
            job = self._q.get()
            if job is None:
                return
            if job.cancel_event.is_set():
                with job._lock:
                    job.status = CANCELLED
                continue
            with job._lock:
                job.status = RUNNING
            try:
                result = job.fn(job)
            except BaseException as e:  # noqa: BLE001 - a job must never kill the worker
                with job._lock:
                    job.status = FAILED
                    job.error = f"{type(e).__name__}: {e}"
                traceback.print_exc()
            else:
                with job._lock:
                    job.result = result
                    job.status = CANCELLED if job.cancel_event.is_set() else COMPLETED
