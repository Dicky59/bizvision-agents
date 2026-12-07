"""HTTP error mapping. Bodies are `{"error": {"code": ...}}`; nothing request-derived is echoed."""

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response

# routes whose 422 uses the same shape as every other error, and names fields without
# echoing what was sent (the site maps them to form messages; ADR-017)
_UNIFORM_422 = ("/v1/assessment/",)
_LOCATIONS = ("body", "query", "path", "header")


def invalid_fields(exc: RequestValidationError) -> list[str]:
    """The top-level field of each error, in order, once each ("body" if the body is unusable)."""
    fields: list[str] = []
    for error in exc.errors():
        loc = [str(part) for part in error.get("loc", ()) if not isinstance(part, int)]
        if loc and loc[0] in _LOCATIONS:
            loc = loc[1:]
        name = loc[0] if loc else "body"
        if name not in fields:
            fields.append(name)
    return fields


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        *,
        headers: dict[str, str] | None = None,
        detail: str | None = None,  # admin endpoints only; never request-derived visitor data
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.headers = headers or {}
        self.detail = detail


def forbidden() -> ApiError:
    """One answer for unknown tenant, paused tenant and disallowed origin (no enumeration)."""
    return ApiError(403, "forbidden")


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        error: dict[str, str] = {"code": exc.code}
        if exc.detail:
            error["detail"] = exc.detail
        return JSONResponse({"error": error}, status_code=exc.status, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError) -> Response:
        if not request.url.path.startswith(_UNIFORM_422):
            return await request_validation_exception_handler(request, exc)
        body = {"error": {"code": "invalid_request", "fields": invalid_fields(exc)}}
        return JSONResponse(body, status_code=422)
