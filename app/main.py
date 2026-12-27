from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.eval_router import router as eval_router
from app.auth.router import router as auth_router
from app.core.config import get_settings
from app.core.database import engine, get_db
from app.core.errors import register_exception_handlers
from app.core.rate_limit import register_rate_limiter
from app.core.redis import get_redis
from app.dispatch.router import router as dispatch_router
from app.orders.router import router as orders_router
from app.payments.router import router as payments_router
from app.riders.router import router as riders_router
from app.support.router import router as support_router
from app.tracking.router import router as tracking_router


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await get_redis().aclose()
    await engine.dispose()


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    register_exception_handlers(app)
    register_rate_limiter(app)
    app.include_router(auth_router)
    app.include_router(orders_router)
    app.include_router(payments_router)
    app.include_router(riders_router)
    app.include_router(dispatch_router)
    app.include_router(tracking_router)
    app.include_router(support_router)
    if settings.enable_eval_endpoints:
        app.include_router(eval_router)

    @app.get("/health", tags=["system"])
    async def health(check_db: bool = False) -> JSONResponse:
        status: dict[str, Any] = {"status": "ok", "redis": "ok", "db": "skipped"}
        healthy = True

        redis_provider = app.dependency_overrides.get(get_redis, get_redis)
        try:
            await redis_provider().ping()
        except Exception:
            status["redis"] = "error"
            healthy = False

        # Avoid waking scale-to-zero Postgres (e.g. Neon free tier) on routine pings.
        if check_db or settings.health_check_db:
            db_provider = app.dependency_overrides.get(get_db, get_db)
            try:
                async for db in db_provider():
                    await db.execute(text("SELECT 1"))
                    break
                status["db"] = "ok"
            except Exception:
                status["db"] = "error"
                healthy = False

        if not healthy:
            status["status"] = "degraded"
            return JSONResponse(status_code=503, content=status)
        return JSONResponse(status_code=200, content=status)

    return app


app = create_app()
