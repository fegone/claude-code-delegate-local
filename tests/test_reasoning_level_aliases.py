"""The 16 reasoning-level aliases (2026-12-14) are routed by the Bifrost gateway."""
import pytest

import server

CODE = [
    "deepseek-v4-flash-off", "deepseek-v4-flash-high", "qwen-3-8-max-high", "qwen-3-8-max-off",
    "mimo-pro-off", "glm-5-3-flash-low", "glm-5-3-flash-medium", "glm-5-3-flash-high",
]
LOCAL = [
    f"local-qwen-3-8{k}-{lvl}" for k in ("", "-abliterated") for lvl in ("off", "low", "medium", "xhigh")
]
OLD = ["glm-5-3-flash", "qwen-3-8-max", "qwen-3-8-max-think", "deepseek-v4-flash",
       "deepseek-v4-flash-max", "minimax-m3", "local-qwen-3-6-35b", "ornith", "neola-soap"]


def test_sixteen_new_names():
    assert len(CODE) + len(LOCAL) == 16
    assert server.BIFROST_CODE_LEVEL_ALIASES == frozenset(CODE)
    assert server.BIFROST_LOCAL_LEVEL_ALIASES == frozenset(LOCAL)


def test_levels_land_in_the_right_lane_only():
    assert set(CODE) <= server.BIFROST_CODE_ALIASES and not set(CODE) & server.BIFROST_LOCAL_ALIASES
    assert set(LOCAL) <= server.BIFROST_LOCAL_ALIASES and not set(LOCAL) & server.BIFROST_CODE_ALIASES


def test_existing_aliases_unchanged():
    for name in OLD:
        assert name in server.BIFROST_CODE_ALIASES | server.BIFROST_LOCAL_ALIASES


def test_unknown_level_still_rejected():
    for bad in ("qwen-3-8-max-low", "qwen-3-8-max-medium", "deepseek-v4-flash-low",
                "local-qwen-3-8-high", "local-qwen-3-8-max", "glm-5-3-flash-off", "ornith-low"):
        assert bad not in server.BIFROST_CODE_ALIASES | server.BIFROST_LOCAL_ALIASES


def test_gateway_routes_level_names(monkeypatch):
    monkeypatch.setattr(server, "GATEWAY", server.GATEWAY_BIFROST)
    monkeypatch.setattr(server, "BIFROST_URL", "http://127.0.0.1:4010")
    monkeypatch.setattr(server, "BIFROST_LOCAL_URL", "http://127.0.0.1:4011")
    for name in CODE + LOCAL:
        endpoint, _ = server._gateway_for(name)
        assert endpoint.startswith("http://127.0.0.1:")
    with pytest.raises(ValueError):
        server._gateway_for("deepseek-v4-flash-low")
