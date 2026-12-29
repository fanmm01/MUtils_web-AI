"""FastAPI application factory.

``create_app`` registers routes, middleware and error handlers only. It does not
open a database, start a worker, probe a model runtime or download anything.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from qa_contracts.errors import STATUS_BY_CODE, APIErrorResponse, FeatureNotImplemented

from . import __version__
from .container import build_container, close_container_async
from .http_errors import REQUEST_ID_HEADER, install_handlers
from .routes import (
    answers,
    content,
    feedback,
    imports,
    knowledge,
    models,
    openai_compat,
    operations,
    selection,
    sources,
    system,
)
from .settings import Settings, load_settings

ROUTE_MODULES = (
    system,
    knowledge,
    content,
    imports,
    sources,
    answers,
    selection,
    feedback,
    models,
    openai_compat,
    operations,
)


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved = settings or load_settings()
    container = build_container(resolved)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # No discovery, no migrations, no downloads: those are explicit actions.
        yield
        container = app.state.container
        # Background answers write persisted events; let them stop before the
        # shared SQLite connection closes, or a late write crashes the process.
        tasks = list(getattr(container, "answer_tasks", {}).values())
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        close_runtime = getattr(container.model_runtime, "close", None)
        if close_runtime is not None:
            await close_runtime()
        await close_container_async(container)

    app = FastAPI(
        title="Q&A Assistant API",
        version=__version__,
        description=(
            "P3 contract gate: P2 management routes work in operational mode; "
            "model, answer, conflict resolution and SSE business remain unimplemented."
        ),
        lifespan=lifespan,
    )
    app.state.container = container

    if resolved.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=resolved.allowed_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "Last-Event-ID"],
            # A cross-origin UI can only read an exposed header: without these a
            # browser client loses the request correlation id and the issues
            # pagination cursor the frozen body/header split relies on.
            expose_headers=[REQUEST_ID_HEADER, "X-Next-Cursor", "X-Issue-Stats"],
        )

    @app.middleware("http")
    async def _correlate(request: Request, call_next):  # type: ignore[no-untyped-def]
        request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = request_id
        return response

    install_handlers(app)
    for module in ROUTE_MODULES:
        app.include_router(module.router)

    # FastAPI's default 422 shape does not match the installed error handlers.
    # Publish the actual envelope consistently for every declared endpoint.
    error_responses = {
        str(status): {
            "description": "Error response",
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/APIErrorResponse"}
                }
            },
        }
        for status in sorted(set(STATUS_BY_CODE.values()) - {200})
    }
    generated_openapi = app.openapi

    def documented_openapi() -> dict[str, object]:
        if app.openapi_schema is not None:
            return app.openapi_schema  # type: ignore[no-any-return]
        schema = generated_openapi()
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        error_schema = APIErrorResponse.model_json_schema(
            ref_template="#/components/schemas/{model}"
        )
        components.update(error_schema.pop("$defs", {}))
        components["APIErrorResponse"] = error_schema
        for path, item in schema["paths"].items():
            for operation in item.values():
                if not isinstance(operation, dict) or "responses" not in operation:
                    continue
                responses = operation["responses"]
                for status, response in error_responses.items():
                    if path == "/readyz" and status == "503":
                        continue
                    responses[status] = response
        app.openapi_schema = schema
        return schema

    app.openapi = documented_openapi
    if resolved.serve_webui:
        dist = Path(__file__).resolve().parents[3] / "WebUI" / "dist"
        index = dist / "index.html"
        if index.is_file():
            if (dist / "assets").is_dir():
                app.mount("/assets", StaticFiles(directory=dist / "assets"), name="webui_assets")

            @app.get("/", include_in_schema=False)
            async def webui() -> FileResponse:
                return FileResponse(index, headers={"Cache-Control": "no-cache"})

    return app


def require_business_capability(feature: str) -> None:
    """Guard used by SSE and other non-JSON entry points before streaming."""
    raise FeatureNotImplemented(feature)
