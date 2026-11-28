"""Dashboard security (plan section 3.8).

Layers, all enforced by one middleware:

1. Host header allowlist (``127.0.0.1:<port>``, ``localhost:<port>``) against DNS rebinding -> 400.
2. Launch token: ``GET /?t=<token>`` is exchanged for an HttpOnly, SameSite=Strict session cookie
   and redirected to ``/`` (the token never stays in the address bar).
3. Every ``/api/*`` call except ``/api/health`` needs a valid session cookie -> 401.
4. State-changing methods need an allowed ``Origin`` (or ``Referer``) -> 403, and a CSRF token
   (double submit: ``X-CSRF-Token`` header must equal the CSRF cookie and the HMAC of the session)
   -> 403.
5. Every response carries CSP, nosniff and no-referrer headers.

There is deliberately no CORS middleware.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

SESSION_COOKIE = "fs_session"
CSRF_COOKIE = "fs_csrf"
CSRF_HEADER = "X-CSRF-Token"
HEALTH_PATH = "/api/health"
MUTATING_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class SecurityState:
    """Per-launch secrets and the set of live sessions."""

    def __init__(self, port: int, launch_token: str | None = None) -> None:
        self.port = port
        self.launch_token = launch_token or secrets.token_urlsafe(32)
        self._csrf_key = secrets.token_bytes(32)
        self._sessions: set[str] = set()
        self._lock = threading.Lock()
        self.allowed_hosts = frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})
        self.allowed_origins = frozenset(
            {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
        )

    # ---- launch token / sessions ----

    def token_matches(self, candidate: str | None) -> bool:
        if not candidate:
            return False
        return hmac.compare_digest(candidate.encode(), self.launch_token.encode())

    def new_session(self) -> str:
        sid = secrets.token_urlsafe(32)
        with self._lock:
            self._sessions.add(sid)
        return sid

    def session_valid(self, sid: str | None) -> bool:
        if not sid:
            return False
        with self._lock:
            return sid in self._sessions

    # ---- CSRF ----

    def csrf_for(self, sid: str) -> str:
        return hmac.new(self._csrf_key, sid.encode(), hashlib.sha256).hexdigest()

    def csrf_valid(self, sid: str, header: str | None, cookie: str | None) -> bool:
        if not header or not cookie:
            return False
        expected = self.csrf_for(sid)
        return (
            hmac.compare_digest(header.encode(), cookie.encode())
            and hmac.compare_digest(header.encode(), expected.encode())
        )

    # ---- origin ----

    def origin_ok(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        if origin is not None:
            return origin in self.allowed_origins
        referer = request.headers.get("referer")
        if referer:
            parts = urlsplit(referer)
            return f"{parts.scheme}://{parts.netloc}" in self.allowed_origins
        return False  # a state-changing request with neither header is refused


def _is_api(path: str) -> bool:
    return path == "/api" or path.startswith("/api/")


def with_security_headers(response: Response) -> Response:
    for k, v in SECURITY_HEADERS.items():
        response.headers[k] = v
    return response


def _deny(status: int, code: str, message: str) -> Response:
    return with_security_headers(
        JSONResponse({"error": code, "detail": message}, status_code=status)
    )


class SecurityMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, state: SecurityState) -> None:  # noqa: ANN001
        super().__init__(app)
        self.state = state

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        st = self.state
        host = (request.headers.get("host") or "").lower()
        if host not in st.allowed_hosts:
            return _deny(400, "BAD_HOST", "host header not allowed")

        path = request.url.path

        # Launch-token exchange.
        if path == "/" and request.method in ("GET", "HEAD") and "t" in request.query_params:
            if st.token_matches(request.query_params.get("t")):
                resp = RedirectResponse("/", status_code=303)
                resp.set_cookie(
                    SESSION_COOKIE, st.new_session(), httponly=True, samesite="strict", path="/"
                )
                return with_security_headers(resp)
            return _deny(403, "BAD_TOKEN", "invalid launch token")

        if _is_api(path) and path != HEALTH_PATH:
            sid = request.cookies.get(SESSION_COOKIE)
            if not st.session_valid(sid):
                return _deny(401, "NO_SESSION", "open the link printed in the terminal")
            if request.method in MUTATING_METHODS:
                if not st.origin_ok(request):
                    return _deny(403, "BAD_ORIGIN", "origin not allowed")
                if not st.csrf_valid(
                    sid or "", request.headers.get(CSRF_HEADER), request.cookies.get(CSRF_COOKIE)
                ):
                    return _deny(403, "BAD_CSRF", "missing or invalid CSRF token")

        response = await call_next(request)
        return with_security_headers(response)
