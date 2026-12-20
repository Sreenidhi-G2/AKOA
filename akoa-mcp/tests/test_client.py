import httpx
import pytest

from akoa_mcp.client import AkoaApi, ApiError
from akoa_mcp.config import Config

pytestmark = pytest.mark.anyio


def api(handler, **cfg):
    return AkoaApi(Config(api_url="http://backend.test", **cfg), transport=httpx.MockTransport(handler))


async def test_sends_bearer_token_and_drops_none_params():
    seen = {}

    def handler(req):
        seen["auth"], seen["url"] = req.headers.get("authorization"), str(req.url)
        return httpx.Response(200, json={"ok": 1})

    assert await api(handler).get("/api/x", {"a": 1, "b": None}, token="T") == {"ok": 1}
    assert seen == {"auth": "Bearer T", "url": "http://backend.test/api/x?a=1"}


async def test_only_api_paths_and_only_get():
    a = api(lambda r: httpx.Response(200, json={}))
    with pytest.raises(ValueError):
        await a.get("http://evil.example/steal")
    with pytest.raises(ValueError):
        await a.get("/not-api")
    assert not any(hasattr(a, m) for m in ("post", "put", "patch", "delete"))


@pytest.mark.parametrize("status,body,code", [
    (401, {"error": {"code": "token_expired", "message": "Your session expired."}}, "token_expired"),
    (403, {"error": {"code": "forbidden", "message": "Admins only."}}, "forbidden"),
    (404, {"error": {"code": "service_not_found", "message": "No such service."}}, "service_not_found"),
    (422, {"detail": [{"loc": ["query", "range"]}]}, "invalid_request"),
])
async def test_backend_errors_become_apierror_with_the_backends_words(status, body, code):
    with pytest.raises(ApiError) as e:
        await api(lambda r: httpx.Response(status, json=body)).get("/api/x")
    assert e.value.code == code and e.value.status == status


async def test_unreachable_and_timeout_are_distinct_errors():
    def boom(req):
        raise httpx.ConnectError("refused")

    def slow(req):
        raise httpx.ReadTimeout("slow")

    with pytest.raises(ApiError) as e1:
        await api(boom).get("/api/x")
    with pytest.raises(ApiError) as e2:
        await api(slow).get("/api/x")
    assert (e1.value.code, e2.value.code) == ("unreachable", "timeout")


async def test_non_json_success_is_an_error_not_a_crash():
    with pytest.raises(ApiError) as e:
        await api(lambda r: httpx.Response(200, text="<html>")).get("/api/x")
    assert e.value.code == "bad_response"
