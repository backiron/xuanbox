from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.responses import error_response


class AppError(Exception):
    def __init__(
        self,
        error_code: str,
        message: str,
        status_code: int = status.HTTP_400_BAD_REQUEST,
    ) -> None:
        self.error_code = error_code
        self.message = message
        self.status_code = status_code


def validation_message(exc: RequestValidationError) -> str:
    """Which fields are wrong and why. Never the submitted values or where the code lives."""
    problems = []
    for error in exc.errors()[:20]:
        field = ".".join(str(part) for part in error.get("loc", ()) if part not in ("body", "query", "path"))
        reason = VALIDATION_REASONS.get(str(error.get("type", "")).split(".")[0], "Invalid value")
        problems.append(f"{field}: {reason}" if field else reason)
    return "; ".join(problems) or "Invalid request"


VALIDATION_REASONS = {
    "missing": "Field required",
    "string_too_short": "Too short",
    "string_too_long": "Too long",
    "too_short": "Too short",
    "too_long": "Too long",
    "json_invalid": "Invalid JSON",
    "extra_forbidden": "Unknown field",
}


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def handle_app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_response(exc.error_code, exc.message),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_response("http_error", str(exc.detail)),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=error_response("validation_error", validation_message(exc)),
        )
