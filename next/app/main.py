"""OpenFirefly Next 应用入口。"""
from __future__ import annotations

import logging
import logging.handlers
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.api import agent, auth, chat, health, internal, sessions
from app.core.config import BASE_DIR, get_settings
from app.core.site_config import get_api_keys
from app.database.connection import init_db

settings = get_settings()
logger = logging.getLogger("openfirefly")


def _setup_logging() -> None:
    log_dir = BASE_DIR / "data" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.TimedRotatingFileHandler(
        log_dir / "app.log", when="midnight", backupCount=14, encoding="utf-8"
    )
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))
    if not any(isinstance(h, logging.handlers.TimedRotatingFileHandler) for h in root.handlers):
        root.addHandler(handler)
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    root.addHandler(stream)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _setup_logging()
    await init_db()
    logger.info(
        "started %s v%s provider=%s model=%s key_configured=%s",
        settings.app_name,
        settings.app_version,
        settings.model_provider,
        settings.deepseek_model,
        bool(get_api_keys().get("api_key_chat")),
    )
    yield
    logger.info("stopped")


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    lifespan=lifespan,
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
    redoc_url=None,
)


class OriginGuard(BaseHTTPMiddleware):
    """浏览器请求只允许来自主站域名（防止第三方站点直接调用）。"""

    async def dispatch(self, request: Request, call_next):
        origin = request.headers.get("origin")
        if origin and origin not in settings.origins:
            return JSONResponse(
                status_code=403,
                content={"error": {"code": "origin_forbidden", "message": "该来源不允许访问此接口"}},
            )
        return await call_next(request)


class SecurityHeaders(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response


app.add_middleware(OriginGuard)
app.add_middleware(SecurityHeaders)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Access-Token"],
    max_age=600,
)

app.include_router(health.router)
app.include_router(auth.router)
app.include_router(chat.router)
app.include_router(sessions.router)
app.include_router(agent.router)
app.include_router(internal.router)


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    detail = exc.detail
    if isinstance(detail, dict):
        payload = {"code": detail.get("code", "error"), "message": detail.get("message", "请求失败")}
    else:
        payload = {"code": "error", "message": str(detail)}
    headers = getattr(exc, "headers", None) or {}
    return JSONResponse(status_code=exc.status_code, content={"error": payload}, headers=headers)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "invalid_request",
                "message": "请求参数不合法",
                "fields": [
                    {"loc": list(e.get("loc", [])), "msg": e.get("msg", "")} for e in exc.errors()[:5]
                ],
            }
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("unhandled error on %s %s: %s", request.method, request.url.path, type(exc).__name__)
    return JSONResponse(
        status_code=500, content={"error": {"code": "internal_error", "message": "服务内部错误"}}
    )


@app.get("/")
async def root() -> Dict[str, Any]:
    return {
        "service": settings.app_name,
        "version": settings.app_version,
        "status": "running",
        "api_base": "/api",
        "documentation": "/api/docs",
    }
