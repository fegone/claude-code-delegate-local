"""D-2. Comprobar el destino y el rechazo antes de cualquier petición."""

import httpx
import pytest

from test_bifrost_local_url import CODE_URL, LOCAL_URL
from test_gateway_t09 import _bifrost_client, run_coro, server


@pytest.fixture(autouse=True)
def bifrost(monkeypatch):
    monkeypatch.setattr(server, "GATEWAY", server.GATEWAY_BIFROST)
    monkeypatch.setattr(server, "BIFROST_URL", CODE_URL)
    monkeypatch.setattr(server, "BIFROST_LOCAL_URL", LOCAL_URL)
    monkeypatch.setattr(server, "BIFROST_VK_LOCAL", "local-key")
    monkeypatch.setattr(server, "BIFROST_VK_CODE", "code-key")
    monkeypatch.setattr(server, "BIFROST_API", "openai")


def test_clinical_alias_stays_local(monkeypatch):
    monkeypatch.setattr(server, "DELEGATE_STREAMING", False)
    response = httpx.Response(200, request=httpx.Request("POST", LOCAL_URL), json={
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {},
    })
    calls = _bifrost_client(response, monkeypatch)
    run_coro(server._call_backend([], "sys", model="neola-soap"))
    assert [c["url"] for c in calls] == [LOCAL_URL + "/v1/chat/completions"]
    assert calls[0]["headers"]["Authorization"] == "Bearer local-key"
    assert calls[0]["json"]["model"] == "neola-soap"


@pytest.mark.parametrize("alias", [
    "unknown", "local-unknown", "ornith-unknown", "neola-soap ",
    "deepseek-v4-flash-extra", "DEEPSEEK-V4-FLASH", "glm-coding-plan", "",
])
def test_unknown_alias_never_reaches_http(monkeypatch, alias):
    monkeypatch.setattr(server, "_get_http_client", lambda: pytest.fail("HTTP"))
    with pytest.raises(ValueError, match="Alias no autorizado"):
        run_coro(server._call_backend([], "sys", model=alias))


def test_missing_local_url_never_reaches_http(monkeypatch):
    monkeypatch.setattr(server, "BIFROST_LOCAL_URL", "")
    monkeypatch.setattr(server, "_get_http_client", lambda: pytest.fail("HTTP"))
    with pytest.raises(ValueError, match="DELEGATE_BIFROST_LOCAL_URL"):
        run_coro(server._call_backend([], "sys", model="neola-soap"))
    assert server._gateway_for("deepseek-v4-flash")[1] == "code-key"


def test_status_reports_missing_local_url_without_http(monkeypatch):
    monkeypatch.setattr(server, "DEFAULT_MODEL", "ornith")
    monkeypatch.setattr(server, "BIFROST_LOCAL_URL", "")
    monkeypatch.setattr(server.httpx, "AsyncClient", lambda **_: pytest.fail("HTTP"))
    status = run_coro(server.local_backend_status())
    assert "DELEGATE_BIFROST_LOCAL_URL" in status["error"]


def test_failover_cannot_authorize_an_alias(monkeypatch):
    monkeypatch.setenv("DELEGATE_FAILOVER", "1")
    monkeypatch.setattr(server, "DEFAULT_MODEL", "glm-coding-plan")
    monkeypatch.setattr(server, "_get_provider_semaphore", lambda *_: pytest.fail("queue"))
    result = run_coro(server._dispatch_with_admission("general", "task"))
    assert result["success"] is False
    assert "Alias no autorizado" in result["error"]
    monkeypatch.setitem(server.FAILOVER_CHAINS, "glm-5-3-flash",
                        ["neola-soap", "unknown", "deepseek-v4-flash"])
    assert server._failover_candidates("glm-5-3-flash") == ["deepseek-v4-flash"]
