"""Every non-2xx response is {"error": {"code": ..., "message": ..., ...}} (spec Section 9).

Routes raise HTTPException(status, detail={"code": ..., "message": ..., <extra fields>}).
"""

from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def error_response(
    status: int, code: str, message: str, headers: dict | None = None, **extra
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, **extra}},
        status_code=status,
        headers=headers,
    )


async def _http_error(request: Request, exc: HTTPException) -> JSONResponse:
    if isinstance(exc.detail, dict):
        return error_response(exc.status_code, headers=exc.headers, **exc.detail)
    code = HTTPStatus(exc.status_code).phrase.lower().replace(" ", "_")
    return error_response(exc.status_code, code, str(exc.detail), headers=exc.headers)


async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Only where and why: the submitted values are not echoed back.
    details = [
        {"field": ".".join(str(part) for part in error["loc"]), "message": error["msg"]}
        for error in exc.errors()
    ]
    return error_response(422, "validation_error", "Request validation failed", details=details)


def _internal_error() -> JSONResponse:
    return error_response(500, "internal_error", "Something went wrong. See the server log.")


async def _unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    return _internal_error()


class UnhandledErrorMiddleware:
    """Answers a crash from inside CORSMiddleware, so the 500 carries CORS headers.

    Starlette runs its own Exception handler outside every middleware, where the
    browser would hide the response from the frontend. Add this before CORSMiddleware.
    The exception is re-raised so the server still logs the traceback.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def track(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, track)
        except Exception:
            if not started:
                await _internal_error()(scope, receive, send)
            raise


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(Exception, _unexpected_error)
