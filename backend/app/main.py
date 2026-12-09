"""FastAPI app. Run from backend/:

    uvicorn app.main:app --host 127.0.0.1 --port 8000

`app` is built when first asked for, which uvicorn does before it starts serving.
That runs the startup checks; importing this module for create_app does not.
"""

import logging
import sys
import traceback
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import preflight
from app.config import ConfigError, Settings
from app.db import DATA_DIR, utc_now
from app.errors import UnhandledErrorMiddleware, register_error_handlers
from app.routers import health
from app.security import ALLOWED_ORIGIN, LocalOnlyMiddleware

# Local only. Never 0.0.0.0: the app has no login.
HOST = "127.0.0.1"
PORT = 8000

logger = logging.getLogger("app")


def configure_logging(app_name: str) -> None:
    handler = logging.StreamHandler()
    prefix = app_name.replace("%", "%%")
    handler.setFormatter(logging.Formatter(f"{prefix} %(levelname)s %(name)s: %(message)s"))
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False


def create_app(
    settings: Settings | None = None,
    data_dir: Path = DATA_DIR,
    checked: preflight.Preflight | None = None,
) -> FastAPI:
    """Build the app. Without `checked`, the startup checks run when the app starts."""
    settings = checked.settings if checked else settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        result = checked or preflight.run_preflight(settings, data_dir)
        configure_logging(settings.app_name)
        app.state.regions = result.regions
        app.state.free_email_domains = result.free_email_domains
        app.state.db_path = result.db_path
        logger.info("Started; database schema version %s", result.schema_version)
        yield

    # FastAPI wants a title now; the startup check, which runs later, insists on a real name.
    app = FastAPI(title=settings.app_name.strip() or "API", lifespan=lifespan)
    app.state.settings = settings
    # The last middleware added runs first: LocalOnly, then CORS, then this one.
    app.add_middleware(UnhandledErrorMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[ALLOWED_ORIGIN],
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Content-Type"],
        allow_credentials=False,
    )
    app.add_middleware(LocalOnlyMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    return app


def _one_line(text: object) -> str:
    return " ".join(str(text).split())


def _log_unexpected_error(error: Exception) -> str:
    """Save the traceback to data/logs/startup.log. Returns the line to print."""
    shown_path = "backend/data/logs/startup.log"
    try:
        log_path = DATA_DIR / "logs" / "startup.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", errors="backslashreplace") as log:
            log.write(f"--- {utc_now()}\n")
            traceback.print_exception(error, file=log)
        details = f"Full details in {shown_path}"
    except OSError as exc:
        details = f"Could not write {shown_path}: {exc.strerror}"
    summary = f"{type(error).__name__}: {_one_line(error)}".rstrip(" .:")
    return f"Unexpected startup error: {summary}. {details}"


def build_app() -> FastAPI:
    """Run the startup checks, then build the app. Exits with one line if they fail."""
    try:
        return create_app(checked=preflight.run_preflight())
    except ConfigError as exc:
        print(f"Startup failed: {_one_line(exc)}", file=sys.stderr)
    except Exception as exc:
        print(_log_unexpected_error(exc), file=sys.stderr)
    raise SystemExit(1)


def __getattr__(name: str) -> FastAPI:
    if name != "app":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()["app"] = build_app()
    return globals()["app"]


if __name__ == "__main__":
    uvicorn.run(build_app(), host=HOST, port=PORT)
