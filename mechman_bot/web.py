"""FastAPI application for the production Mechman CRM and WABA webhook."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from .api import build_router
from .auth import hash_password
from .billing import BillingSyncScheduler
from .campaigns import CampaignScheduler
from .config import Settings
from .database import Database
from .dm_flow_engine import DMFlowEngine, DMFlowScheduler
from .logging_config import configure_logging
from .notifications import NotificationScheduler
from .repository import CRMRepository
from .send_pacing import SendPacing
from .waba import WABAClient
from .webhook import WebhookProcessor, build_webhook_router

LOGGER = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_environment()
    settings.validate_web()
    database = Database(settings)
    repository = CRMRepository(database)
    pacing = SendPacing(
        database, settings.meta_phone_number_id,
        campaign_recipient_limit=settings.campaign_rolling_recipient_limit,
    )
    waba = WABAClient(settings, pacing=pacing)
    waba.set_throttle_hooks(repository.trip_waba_throttle, repository.waba_throttled)
    waba.set_rate_limit_hooks(
        repository.get_rate_limit_settings,
        repository.record_detected_portfolio_tier,
    )
    waba.set_connection_provider(
        lambda: repository.get_active_waba_connection(
            include_decrypted_token=True,
            encryption_key=settings.effective_encryption_key,
        )
    )
    dm_flow_engine = DMFlowEngine(repository, waba)
    dm_flow_scheduler = DMFlowScheduler(repository, dm_flow_engine)
    processor = WebhookProcessor(settings, repository, waba, dm_flow_engine)
    scheduler = NotificationScheduler(repository, waba, settings.notification_poll_seconds)
    campaign_scheduler = CampaignScheduler(
        repository,
        waba,
        settings.media_root,
        settings.campaign_poll_seconds,
        dm_flow_engine=dm_flow_engine,
    )
    billing_scheduler = BillingSyncScheduler(
        repository, waba, settings, settings.billing_poll_seconds
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await database.create_schema()
        await repository.seed(settings.admin_username, hash_password(settings.admin_password))
        await repository.freeze_dynamic_recipient_lists()
        try:
            async with asyncio.timeout(5):
                await pacing.prune_expired_recipients()
        except Exception:
            LOGGER.exception("Could not prune expired WhatsApp pacing records")
        scheduler.start()
        dm_flow_scheduler.start()
        processor.start()
        campaign_scheduler.start()
        billing_scheduler.start()
        if not waba.configured:
            LOGGER.warning("WABA is not fully configured; outbound messaging is disabled")
        try:
            yield
        finally:
            await billing_scheduler.stop()
            await campaign_scheduler.stop()
            await processor.stop()
            await dm_flow_scheduler.stop()
            await scheduler.stop()
            await waba.aclose()
            await database.dispose()

    app = FastAPI(
        title="Mechman Sales Meeting CRM",
        version="3.0.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.enable_api_docs else None,
        redoc_url="/redoc" if settings.enable_api_docs else None,
        openapi_url="/openapi.json" if settings.enable_api_docs else None,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
    )

    @app.middleware("http")
    async def request_logging(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        started = time.perf_counter()
        event = {
            "event": "http_request",
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "client_ip": request.client.host if request.client else None,
        }
        try:
            response = await call_next(request)
        except Exception:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            LOGGER.exception(
                "request_failed", extra={**event, "duration_ms": duration_ms, "status": 500}
            )
            raise
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        level = logging.WARNING if duration_ms >= settings.slow_request_ms else logging.INFO
        logging.getLogger("mechman.access").log(
            level,
            "request_completed",
            extra={**event, "duration_ms": duration_ms, "status": response.status_code},
        )
        response.headers["X-Request-ID"] = request_id
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        if request.url.path.startswith(("/api/", "/webhook")):
            response.headers.setdefault(
                "Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'"
            )
        if request.url.path.startswith("/api/auth/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
        if request.url.scheme == "https":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    app.include_router(
        build_router(
            settings,
            repository,
            waba,
            billing_scheduler=billing_scheduler,
            pacing=pacing,
            dm_flow_engine=dm_flow_engine,
        )
    )
    app.include_router(build_webhook_router(settings, processor, waba))
    app.state.settings = settings
    app.state.database = database
    app.state.repository = repository
    app.state.waba = waba
    app.state.dm_flow_engine = dm_flow_engine
    app.state.billing_scheduler = billing_scheduler

    @app.get("/readyz", include_in_schema=False)
    async def readiness() -> JSONResponse:
        try:
            async with database.session_factory() as session:
                await session.execute(text("SELECT 1"))
            return JSONResponse({"status": "ready", "database": "ok"})
        except Exception:
            LOGGER.exception("readiness_check_failed", extra={"event": "readiness_check"})
            return JSONResponse({"status": "not_ready", "database": "unavailable"}, status_code=503)

    dist = (Path(__file__).resolve().parent.parent / "portal" / "dist").resolve()
    if dist.exists():
        assets = dist / "assets"
        if assets.exists():
            app.mount("/assets", StaticFiles(directory=assets), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        async def spa(path: str) -> FileResponse:
            relative = path.lstrip("/")
            if relative:
                candidate = (dist / relative).resolve()
                if candidate.is_relative_to(dist) and candidate.is_file():
                    return FileResponse(candidate)
            return FileResponse(dist / "index.html")

    return app


def run() -> None:
    settings = Settings.from_environment()
    configure_logging(settings.log_level, settings.log_format)
    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",
        port=8000,
        proxy_headers=True,
        forwarded_allow_ips=settings.trusted_proxy_ips,
        access_log=False,
        log_config=None,
    )


if __name__ == "__main__":
    run()
