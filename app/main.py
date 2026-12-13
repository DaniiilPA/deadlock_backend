from contextlib import asynccontextmanager
import logging
import os
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.api.router import api_router
from app.core.config import settings
from app.core.security import AppException
from app.db.session import engine
from app.tasks.scheduler import start_scheduler, stop_scheduler

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("app")

CORS_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:5173",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5173",
]


def create_app(
    *,
    enable_scheduler: bool = True,
    check_db_on_startup: bool = True,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        os.makedirs(settings.STORAGE_DIR, exist_ok=True)
        if check_db_on_startup:
            logger.info("Проверка подключения к БД...")
            try:
                async with engine.begin() as conn:
                    await conn.execute(text("SELECT 1"))
                logger.info("Успешное подключение к БД")
            except Exception as e:
                logger.critical("Не удалось подключиться к БД: %s", e)
                raise e

        if enable_scheduler:
            start_scheduler()

        yield

        if enable_scheduler:
            stop_scheduler()
        if check_db_on_startup:
            logger.info("Закрытие пула соединений с БД...")
            await engine.dispose()
            logger.info("Пул закрыт")

    application = FastAPI(
        title=settings.APP_NAME,
        debug=settings.DEBUG,
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    os.makedirs(settings.STORAGE_DIR, exist_ok=True)
    application.mount("/static", StaticFiles(directory=settings.STORAGE_DIR), name="static")

    @application.exception_handler(AppException)
    async def app_exception_handler(request: Request, exc: AppException):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    @application.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": f"HTTP_{exc.status_code}",
                    "message": str(exc.detail),
                    "details": None,
                }
            },
        )

    @application.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        details = []
        for err in exc.errors():
            field_loc = [str(loc) for loc in err["loc"] if loc not in ("body", "query", "path")]
            field_name = ".".join(field_loc) if field_loc else "body"
            details.append(
                {
                    "field": field_name,
                    "message": err["msg"],
                }
            )

        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "error": {
                    "code": "BAD_REQUEST",
                    "message": "Ошибка валидации переданных данных",
                    "details": details,
                }
            },
        )

    application.include_router(api_router)
    return application


app = create_app()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
