"""ARS NET Smart Billing - FastAPI application entry point.

Run:  uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.config import get_settings
from app.dependencies import NotAuthenticated, PermissionDenied
from app.migrations import init_db
from app.routers import (
    ai_telegram,
    auth,
    bindings,
    customers,
    dashboard,
    design_studio,
    invoices,
    notifications,
    packages,
    printing,
    routers_mikrotik,
    system_admin,
    topology,
    vouchers,
)
from app.integrations.telegram.bot import start_telegram_polling, stop_telegram_polling
from app.tasks.scheduler import start_scheduler, stop_scheduler
from app.templating import is_htmx, render
from app.utils.htmx import toast_response
from app.utils.logging_setup import setup_logging

log = logging.getLogger("arsnet")
STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    settings.validate()
    settings.ensure_dirs()
    setup_logging()
    init_db()
    start_scheduler()
    start_telegram_polling()
    log.info("%s started (env=%s)", settings.app_name, settings.app_env)
    yield
    stop_telegram_polling()
    stop_scheduler()
    log.info("%s stopped", settings.app_name)


def create_app() -> FastAPI:
    settings = get_settings()
    settings.validate()

    app = FastAPI(
        title=settings.app_name,
        lifespan=lifespan,
        docs_url="/api/docs" if settings.debug else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if settings.debug else None,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if request.url.path.startswith(
            ("/customers", "/packages", "/routers", "/topology", "/vouchers", "/bindings", "/invoices", "/notifications", "/design-studio", "/ai-telegram", "/settings", "/backups", "/audit", "/profile", "/search", "/dashboard")
        ) or request.url.path == "/":
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie=settings.session_cookie_name,
        max_age=max(settings.session_max_age, 30 * 86400),
        same_site="lax",
        https_only=settings.session_https_only,
    )

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    for r in (
        auth.router,
        dashboard.router,
        customers.router,
        packages.router,
        routers_mikrotik.router,
        topology.router,
        vouchers.router,
        bindings.router,
        invoices.router,
        invoices.webhook_router,
        notifications.router,
        design_studio.router,
        ai_telegram.router,
        ai_telegram.tg_webhook_router,
        printing.router,
        system_admin.router,
    ):
        app.include_router(r)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok"}

    @app.exception_handler(NotAuthenticated)
    async def _not_auth(request: Request, exc: NotAuthenticated):
        if is_htmx(request):
            resp = JSONResponse({"detail": "Sesi berakhir"}, status_code=401)
            resp.headers["HX-Redirect"] = "/login"
            return resp
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(PermissionDenied)
    async def _forbidden(request: Request, exc: PermissionDenied):
        msg = "Anda tidak memiliki akses untuk tindakan ini."
        if is_htmx(request):
            return toast_response(msg, "error", close_modal=False, status_code=403)
        return render(request, "errors/error.html", {"code": 403, "message": msg}, status_code=403)

    @app.exception_handler(HTTPException)
    async def _http_exc(request: Request, exc: HTTPException):
        msg = str(exc.detail) if exc.detail else "Terjadi kesalahan"
        if is_htmx(request):
            return toast_response(msg, "error", close_modal=False, status_code=exc.status_code)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": msg}, status_code=exc.status_code)
        return render(request, "errors/error.html", {"code": exc.status_code, "message": msg}, status_code=exc.status_code)

    @app.exception_handler(404)
    async def _not_found(request: Request, exc):
        if is_htmx(request):
            return toast_response("Data tidak ditemukan", "error", close_modal=False, status_code=404)
        return render(request, "errors/error.html", {"code": 404, "message": "Halaman tidak ditemukan"}, status_code=404)

    return app


app = create_app()
