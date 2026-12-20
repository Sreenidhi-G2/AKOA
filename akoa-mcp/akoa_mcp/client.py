"""Backend client. It can only GET: there is deliberately no post/patch/delete method.

That makes "this server is read-only" a property of the code, not of the tool list.
"""
from __future__ import annotations

from typing import Any

import httpx

from .config import Config


class ApiError(Exception):
    """The backend answered with an error, or could not be reached."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"{self.code} ({self.status}): {self.message}" if self.status else f"{self.code}: {self.message}"


class AkoaApi:
    def __init__(self, cfg: Config, transport: httpx.AsyncBaseTransport | None = None):
        self._cfg = cfg
        self._http = httpx.AsyncClient(
            base_url=cfg.api_url,
            timeout=cfg.timeout_s,
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": "akoa-mcp"},
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get(self, path: str, params: dict[str, Any] | None = None, token: str | None = None) -> Any:
        if not path.startswith("/api/"):
            raise ValueError("only /api/ paths may be requested")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            r = await self._http.get(path, params=clean, headers=headers)
        except httpx.TimeoutException as exc:
            raise ApiError(0, "timeout", f"The backend did not answer within {self._cfg.timeout_s:g}s.") from exc
        except httpx.HTTPError as exc:
            raise ApiError(0, "unreachable", f"Cannot reach the AKOA backend at {self._cfg.api_url}.") from exc
        if r.status_code >= 400:
            raise _to_error(r)
        try:
            return r.json()
        except ValueError as exc:
            raise ApiError(r.status_code, "bad_response", "The backend returned a non-JSON response.") from exc


def _to_error(r: httpx.Response) -> ApiError:
    code, message = "http_error", f"The backend returned HTTP {r.status_code}."
    try:
        body = r.json()
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict) and err.get("message"):
            code, message = str(err.get("code") or code), str(err["message"])
        elif isinstance(body, dict) and body.get("detail"):
            code, message = "invalid_request", "The backend rejected the request as invalid."
    except ValueError:
        pass
    if r.status_code == 401:
        code = code if code != "http_error" else "unauthorized"
    return ApiError(r.status_code, code, message)
