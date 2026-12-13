"""FastAPI application factory. Serves the API under ``/api`` and the built frontend at ``/``."""
from __future__ import annotations

import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import __version__, timing
from ..config import get_settings
from ..engine.models import DatasetError
from .routers import actions, data, entries, files, flows, help, mrp, pdp, performance, portal, reference, transports

#: API routes a supplier (transport contact) may call ; everything else answers 403 (``supplier_gate``)
SUPPLIER_PATHS = ("/api/config", "/api/health", "/api/portal", "/api/help", "/api/exports/table.xlsx")
#: routes answered even when the rights cannot be resolved (monitoring, the shell's first call)
OPEN_PATHS = ("/api/health",)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise the context (database tables, grants, reference bootstrap) as soon as the process
    starts – not at the first request – so that a synchronisation job launched right after a deployment
    finds the ``erp_*`` tables.  A failure is logged and retried at the first request (``/api/health``
    then names the cause instead of the application refusing to start)."""
    try:
        from ..data.store import purge_audit
        from ..services.context import get_context
        from ..services.mrp_service import purge_orphan_overrides
        ctx = get_context()
        with ctx.session() as session:
            n = purge_orphan_overrides(session)
            old = purge_audit(session, ctx.settings.audit_retention_days)
        if n:
            logging.getLogger("appro").info("Paramètres d'une version antérieure supprimés : %d", n)
        if old:
            logging.getLogger("appro").info("Journal d'audit : %d ligne(s) de plus de %d jours supprimée(s)", old, ctx.settings.audit_retention_days)
        if ctx.settings.prewarm:
            ctx.start_warmer()
    except Exception:  # pragma: no cover - needs a broken database
        logging.getLogger("appro").exception("Initialisation différée : la base n'est pas joignable au démarrage")
    yield


def create_app() -> FastAPI:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    app = FastAPI(title=settings.app_title, version=__version__, docs_url="/api/docs", openapi_url="/api/openapi.json",
                  lifespan=lifespan)

    @app.get("/api/health", tags=["health"])
    def health():
        """Always 200 : names what is configured and what is missing (never any value)."""
        from ..data.store import lakebase_env_status
        from ..services.context import get_context
        out = {"status": "ok", "version": __version__, "data_source": settings.data_source,
               "database": "lakebase" if settings.uses_lakebase else ("url" if settings.db_url else "sqlite"),
               "schema": settings.db_schema,
               "lakebase_env": lakebase_env_status(), "frontend_built": (Path(settings.static_dir) / "index.html").exists()}
        try:
            ctx = get_context()
            with ctx.session() as session:
                from sqlalchemy import text
                session.execute(text("SELECT 1"))
            out["database_status"] = "ok"
            out["source"] = ctx.source.describe()
            out["reference_rows"] = int(len(ctx.table("ref_articles")))
            out["cache"] = ctx.cache_stats()
            out["timings"] = timing.summary()
        except Exception as exc:  # the diagnostic must answer even when the database is down
            logging.getLogger("appro").warning("Santé dégradée : %s: %s", type(exc).__name__, exc)
            out["status"] = "degraded"
            out["database_status"] = type(exc).__name__       # the kind only : no connection string, no SQL
            return JSONResponse(status_code=503, content=out)   # a supervisor reading the HTTP code sees it
        return out

    for r in (reference.router, mrp.router, entries.router, pdp.router, files.router, flows.router, data.router,
              actions.router, help.router, transports.router, portal.router, performance.router):
        app.include_router(r)

    @app.middleware("http")
    async def supplier_gate(request: Request, call_next):
        """A supplier's transport contact only reaches the « espace fournisseur » : every other API route
        answers 403 (the data of the plant never leaves the portal)."""
        path = request.url.path
        if path.startswith("/api/") and not any(path.startswith(p) for p in SUPPLIER_PATHS):
            try:
                from ..services.context import get_context
                from .deps import current_user, user_access
                # in a worker thread : reading the rights may query the database, the event loop must stay free
                access = await run_in_threadpool(lambda: user_access(get_context(), current_user(request)))
                request.state.access = access      # the route takes it from here instead of resolving it again
            except Exception as exc:  # rights cannot be determined : refuse rather than let through
                logging.getLogger("appro").warning("Droits indéterminables sur %s : %s", path, type(exc).__name__)
                return JSONResponse(status_code=403, content={"detail": "Droits indéterminables pour le moment : réessayez dans un instant"})
            if access.is_supplier:
                return JSONResponse(status_code=403, content={"detail": "Espace fournisseur : cette page n'est pas accessible aux contacts transport des fournisseurs"})
        return await call_next(request)

    @app.middleware("http")
    async def no_store(request: Request, call_next):
        """API answers depend on the planner's latest writes: never cached by the browser or a proxy."""
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.middleware("http")
    async def timed(request: Request, call_next):
        """Duration and number of SQL statements of every API call : ``Server-Timing`` header, slow calls logged,
        percentiles per route in ``/api/health``."""
        if not request.url.path.startswith("/api/"):
            return await call_next(request)
        statements = timing.begin()
        t0 = time.perf_counter()
        response = await call_next(request)
        ms = 1000 * (time.perf_counter() - t0)
        route = getattr(request.scope.get("route"), "path", None) or request.url.path
        timing.record(f"{request.method} {route}", ms, statements[0], float(settings.slow_request_ms))
        response.headers["Server-Timing"] = f'app;dur={ms:.1f}, sql;desc="{statements[0]} req"'
        return response

    # large JSON answers (a page of the supply table weighs more than 1 MB) travel compressed
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)

    @app.exception_handler(DatasetError)
    async def dataset_error(request: Request, exc: DatasetError):
        """Data refused by the engine (several stock initialisation dates…): a 422 with the reason."""
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):  # pragma: no cover - defensive
        ref = uuid.uuid4().hex[:8]
        logging.getLogger("appro").exception("Erreur interne [%s] sur %s", ref, request.url.path)
        return JSONResponse(status_code=500, content={"detail": f"Erreur interne ({type(exc).__name__}, réf. {ref}) : voir le journal de l'application"})

    static = Path(settings.static_dir)
    if static.exists() and (static / "index.html").exists():
        app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

        root = static.resolve()

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa(full_path: str):
            """A built file of the frontend, else index.html (React routes) ; never a file outside the build."""
            candidate = (static / full_path).resolve()
            if full_path and candidate.is_relative_to(root) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(static / "index.html")
    else:
        @app.get("/", include_in_schema=False)
        def root():
            return {"message": "Ma Routine Appro – API : frontend non construit (npm run build dans client/)", "docs": "/api/docs"}
    return app


app = create_app()

if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("appro.api.main:app", host="0.0.0.0", port=int(os.environ.get("DATABRICKS_APP_PORT", 8000)))
