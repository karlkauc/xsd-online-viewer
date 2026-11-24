"""FastAPI application entrypoint."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from app import __version__
from app.api.content import router as content_router
from app.api.export import router as export_router
from app.api.feedback import router as feedback_router
from app.api.go import router as go_router
from app.api.iso20022 import router as iso20022_router
from app.api.releases import router as releases_router
from app.api.schema import router as schema_router
from app.api.usage import router as usage_router
from app.client_gone import SCOPE_KEY as CLIENT_GONE_KEY
from app.config import settings
from app.logging_setup import configure_logging, new_request_id, request_id_var
from app.rate_limit import client_ip, limiter
from app.spa import SITE_ORIGIN, mount_spa
from app.usage.context import RequestUsage, UsageTracker, bind, unbind
from app.usage.feedback import FeedbackStore
from app.usage.geoip import GeoIp
from app.usage.recorder import UsageRecorder
from app.usage.sample_issue import INSERT_SQL as SAMPLE_ISSUE_INSERT_SQL

configure_logging(settings.log_level)
logger = logging.getLogger("app")


class BufferRequestBodyMiddleware:
    """Drain the entire request body before the app can respond.

    Why: when the app returns an error mid-upload (e.g. multipart parsing
    error or a ValueError from the XSD parser after reading the form),
    uvicorn closes the upstream TCP connection without consuming the rest
    of the body. A reverse proxy (Apache mod_proxy_http) that is still
    streaming the body upstream then logs AH01097 ("pass request body
    failed") and delivers 502 to the browser instead of the real 4xx.
    Buffering the body in the ASGI layer makes the body always fully
    received before any handler runs, so the proxy completes the transfer.
    """

    def __init__(self, app, buffered_methods: tuple[str, ...] = ("POST", "PUT", "PATCH")) -> None:
        self.app = app
        self.buffered_methods = buffered_methods

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("method") not in self.buffered_methods:
            await self.app(scope, receive, send)
            return

        # The handlers check the upload size only after this buffer is complete;
        # stop keeping chunks past the limit so a huge body cannot fill memory.
        # The rest is still drained (see above) and then answered with 413.
        limit = settings.max_upload_bytes * 3 // 2 + 1024 * 1024  # JSON escaping, multipart framing
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] == "http.request":
                body = message.get("body")
                if body:
                    size += len(body)
                    if size <= limit:
                        chunks.append(body)
                    else:
                        chunks.clear()
                if not message.get("more_body", False):
                    break
        if size > limit:
            response = JSONResponse(
                {"detail": f"request exceeds the {settings.max_upload_mb} MB upload limit"}, status_code=413
            )
            await response(scope, receive, send)
            return

        buffered = b"".join(chunks)
        sent = False
        # Watch the server's channel for the client leaving; schema loads skip the
        # parse for a visitor who is gone (``client_gone``, ``ingest_request``).
        gone = asyncio.Event()
        scope[CLIENT_GONE_KEY] = gone

        async def watch() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass
            gone.set()

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": buffered, "more_body": False}
            await gone.wait()
            return {"type": "http.disconnect"}

        watcher = asyncio.create_task(watch())
        try:
            await self.app(scope, replay, send)
        finally:
            watcher.cancel()


class HeadAsGetMiddleware:
    """Answer HEAD on pages and static files like GET, without the body.

    Why: the routes are declared with ``@app.get`` only, so link checkers,
    crawlers and uptime monitors that probe with HEAD got 405 for every page,
    ``/sitemap.xml``, ``/robots.txt`` and ``/badge.svg``. ``/api/`` is left
    out: some GET endpoints there do real work (fetching an ISO 20022 message
    from GitHub). Registered first, so the outer middlewares still see HEAD
    (``request_logging`` records no page view for it).
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("method") != "HEAD" or scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return

        async def send_headers_only(message) -> None:
            if message["type"] == "http.response.body":
                if message.get("more_body", False):
                    return
                message = {"type": "http.response.body", "body": b"", "more_body": False}
            await send(message)

        await self.app({**scope, "method": "GET"}, receive, send_headers_only)


def build_usage_tracker() -> UsageTracker:
    """Usage statistics — inert unless USAGE_DB_URL is set (docs/USAGE_STATS.md)."""
    recorder = UsageRecorder(settings.usage_db_url, settings.usage_db_password)
    # Sample diagnostics: rare, but each row carries a whole generated document,
    # so it gets a short queue of its own and is written one row at a time.
    issues = UsageRecorder(
        settings.usage_db_url,
        settings.usage_db_password,
        insert_sql=SAMPLE_ISSUE_INSERT_SQL,
        queue_size=20,
        batch_size=1,
    )
    geoip = GeoIp(settings.geoip_db_path, settings.maxmind_license_key) if recorder.enabled else None
    if recorder.enabled and not settings.usage_hash_secret:
        logger.warning("USAGE_HASH_SECRET is empty; visitor hashes are only date-salted")
    return UsageTracker(recorder, geoip, settings.usage_hash_secret, issues=issues)


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    tracker = build_usage_tracker()
    application.state.usage = tracker
    application.state.feedback = FeedbackStore(settings.usage_db_url, settings.usage_db_password)
    await tracker.start()
    try:
        yield
    finally:
        await tracker.stop()


app = FastAPI(
    title="Online XSD/XML Viewer",
    version=__version__,
    docs_url="/api/docs",
    redoc_url=None,
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)

app.state.limiter = limiter


@app.exception_handler(RateLimitExceeded)
async def _rate_limit_exceeded(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"error": "rate_limit_exceeded", "detail": f"limit: {exc.detail}"},
        headers={"Retry-After": "60"},
    )


# A large schema's model is tens of MB of JSON (NeTEx v2.0: 27.6 MB, 1.5 MB
# gzipped). Cloud Run refuses responses over 32 MiB, so such a load failed
# with 500 after the work was done, and the visitor's retry parsed it again
# alongside: the out-of-memory kills of 23./27./29.10. Images, archives and
# Range responses are left as they are.
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
app.add_middleware(HeadAsGetMiddleware)
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(BufferRequestBodyMiddleware)

# Same-origin deployment: the SPA is served from the same host as the API,
# so no CORS is needed by default. Set CORS_ALLOW_ORIGINS (comma-separated)
# only if a foreign frontend should call the API.
if settings.cors_allow_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_allow_origins),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )



# Security headers on every response (Cloud Run has no proxy that adds them).
# The SPA shell sets its own CSP (see app.spa); setdefault keeps that. API
# routes echo documents built from uploaded schemas (/sample, /formatted), so
# they get a sandboxing CSP and nosniff.
@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    # The /embed shell allows framing through its own CSP; DENY would override it.
    if "frame-ancestors *" not in response.headers.get("Content-Security-Policy", ""):
        response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy", "default-src 'none'; form-action 'none'; frame-ancestors 'none'; sandbox"
    )
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response

@app.middleware("http")
async def request_logging(request: Request, call_next):
    rid = new_request_id()
    token = request_id_var.set(rid)
    tracker: UsageTracker | None = getattr(request.app.state, "usage", None)
    usage: RequestUsage | None = (
        RequestUsage(
            tracker=tracker,
            ip=client_ip(request),
            user_agent=request.headers.get("user-agent"),
            referrer=request.headers.get("referer"),
            reload=request.headers.get("x-schema-reload") == "1",
        )
        # A HEAD probe is not a visit (HeadAsGetMiddleware runs the GET handler).
        if tracker is not None and request.method != "HEAD"
        else None
    )
    usage_token = bind(usage)
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        logger.exception(
            "request failed",
            extra={"ctx_method": request.method, "ctx_path": request.url.path},
        )
        return JSONResponse(
            status_code=500,
            content={"error": "internal_error", "request_id": rid},
        )
    finally:
        request_id_var.reset(token)
        unbind(usage_token)
    if usage is not None and usage.emitted:
        # Cloud Run throttles CPU after the response; give the writer a bounded
        # chance to finish while we still have it (see docs/USAGE_STATS.md).
        await usage.tracker.drain(timeout=settings.usage_drain_seconds)
    duration_ms = round((time.perf_counter() - start) * 1000, 2)
    logger.info(
        "request completed",
        extra={
            "ctx_method": request.method,
            "ctx_path": request.url.path,
            "ctx_status": response.status_code,
            "ctx_duration_ms": duration_ms,
        },
    )
    response.headers["X-Request-ID"] = rid
    return response


# The bare domain is mapped to the same Cloud Run service; send it to the
# canonical www origin so visitors, links and the usage stats see one host.
# Registered last, so it runs before body buffering and usage tracking.
_site = urlsplit(SITE_ORIGIN)
_apex_host = _site.hostname[4:] if _site.hostname and _site.hostname.startswith("www.") else None


@app.middleware("http")
async def redirect_apex_to_www(request: Request, call_next):
    if _apex_host and request.headers.get("host", "").lower() == _apex_host:
        target = SITE_ORIGIN + request.url.path
        if request.url.query:
            target += "?" + request.url.query
        # 308 keeps method and body for API calls; plain page loads get the classic 301.
        status = 301 if request.method in ("GET", "HEAD") else 308
        return RedirectResponse(target, status_code=status)
    return await call_next(request)


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


app.include_router(schema_router, prefix="/api")
app.include_router(export_router, prefix="/api")
app.include_router(releases_router, prefix="/api")
app.include_router(iso20022_router, prefix="/api")
app.include_router(feedback_router, prefix="/api")
app.include_router(usage_router, prefix="/api")
app.include_router(content_router, prefix="/api")
app.include_router(go_router)  # /go/… redirects, registered before the SPA catch-all

# --- Static frontend ------------------------------------------------------
# Serves the built React SPA. In dev, the Vite dev-server runs separately and
# proxies /api; in production the Docker image copies the built assets to
# settings.static_dir and FastAPI serves them here.
_static_path = Path(settings.static_dir)
if _static_path.is_dir() and (_static_path / "index.html").is_file():
    mount_spa(app, _static_path)
else:
    logger.info(
        "static assets not found; API-only mode",
        extra={"ctx_static_dir": str(_static_path)},
    )
