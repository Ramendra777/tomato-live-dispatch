from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import engine, get_db
from app.core.redis import get_redis

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await get_redis().aclose()
    await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    @app.get("/health", tags=["system"])
    async def health(db: AsyncSession = Depends(get_db)) -> JSONResponse:
        status: dict[str, Any] = {"status": "ok", "db": "ok", "redis": "ok"}
        healthy = True

        try:
            await db.execute(text("SELECT 1"))
        except Exception:
            status["db"] = "error"
            healthy = False

        try:
            await get_redis().ping()
        except Exception:
            status["redis"] = "error"
            healthy = False

        if not healthy:
            status["status"] = "degraded"
            return JSONResponse(status_code=503, content=status)
        return JSONResponse(status_code=200, content=status)

    return app


app = create_app()
