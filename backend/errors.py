from uuid import uuid4

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException


def request_id_for(request: Request) -> str:
    header = request.headers.get("X-Request-ID")
    if header and header.strip():
        return header.strip()
    return f"req_{uuid4().hex}"


def problem_response(
    *,
    status: int,
    code: str,
    title: str,
    detail: str,
    instance: str,
    request_id: str | None = None,
    errors: list[dict] | None = None,
) -> JSONResponse:
    body = {
        "type": f"https://example.invalid/problems/{code}",
        "title": title,
        "status": status,
        "detail": detail,
        "instance": instance,
        "code": code,
    }
    if request_id:
        body["request_id"] = request_id
    if errors is not None:
        body["errors"] = errors
    return JSONResponse(status_code=status, content=body, media_type="application/problem+json")


def register_problem_handlers(app) -> None:
    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        errors = []
        messages = []
        for error in exc.errors():
            location = [str(part) for part in error.get("loc", [])]
            message = str(error.get("msg", "invalid value"))
            errors.append({
                "loc": location,
                "msg": message,
                "type": str(error.get("type", "validation_error")),
            })
            messages.append(f"{'.'.join(location)}: {message}")
        detail = "Request validation failed: " + "; ".join(messages)
        return problem_response(
            status=422,
            code="validation_error",
            title="Request validation failed",
            detail=detail,
            instance=request.url.path,
            request_id=request_id_for(request),
            errors=errors,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        detail = str(exc.detail) if exc.detail else "Request failed"
        return problem_response(
            status=exc.status_code,
            code="http_error",
            title="Request failed",
            detail=detail,
            instance=request.url.path,
            request_id=request_id_for(request),
        )

    @app.exception_handler(OperationalError)
    async def database_unavailable_handler(request: Request, exc: OperationalError):
        return problem_response(
            status=503,
            code="database_unavailable",
            title="Database temporarily unavailable",
            detail="The catalog database is temporarily unavailable. Retry the request later; check service logs with request_id.",
            instance=request.url.path,
            request_id=request_id_for(request),
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        return problem_response(
            status=500,
            code="internal_error",
            title="Internal server error",
            detail="An unexpected server error occurred. Share request_id with the operator and check service logs.",
            instance=request.url.path,
            request_id=request_id_for(request),
        )
