from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

import agent_bridge
from app import app


def _assert_no_forbidden_keys(node: object) -> None:
    if isinstance(node, dict):
        for bad in ("$ref", "$defs", "definitions", "$schema", "title"):
            assert bad not in node, f"Unexpected key {bad} in schema: {node}"
        for v in node.values():
            _assert_no_forbidden_keys(v)
    elif isinstance(node, list):
        for item in node:
            _assert_no_forbidden_keys(item)


def test_tool_specs_and_schema_sanitization() -> None:
    core = asyncio.run(agent_bridge.get_tool_specs("core"))
    full = asyncio.run(agent_bridge.get_tool_specs("full"))
    assert len(core) >= 21
    assert len(full) >= 48

    gemini_tools = agent_bridge.to_gemini_tools(full)
    openai_tools = agent_bridge.to_openai_tools(full)
    assert len(gemini_tools) == len(full)
    assert len(openai_tools) == len(full)

    for t in gemini_tools:
        assert t["type"] == "function"
        assert t["parameters"]["type"] == "object"
        assert isinstance(t["parameters"]["properties"], dict)
        _assert_no_forbidden_keys(t["parameters"])

    for t in openai_tools:
        assert t["type"] == "function"
        _assert_no_forbidden_keys(t["function"]["parameters"])


def test_http_endpoints_and_traditional_chinese_direct_tools() -> None:
    with TestClient(app) as client:
        res_home = client.get("/")
        assert res_home.status_code == 200
        assert "PoE2Brain 0.5.5 平板工作台" in res_home.text

        res_health = client.get("/api/health")
        assert res_health.status_code == 200
        health = res_health.json()
        assert health["ok"] is True
        assert health["patch"] == "0.5.5"
        assert health["tool_counts"]["core"] >= 21
        assert health["tool_counts"]["full"] >= 48

        for zh_tw_query in ("能量護盾", "輔助寶石"):
            res_k = client.post("/api/tools/knowledge", json={"query": zh_tw_query, "limit": 6})
            assert res_k.status_code == 200
            body = res_k.json()
            facts = (body.get("mechanic") or {}).get("facts") or []
            records = body.get("records") or []
            assert facts or records, f"Expected hits for Traditional Chinese query {zh_tw_query!r}"

        res_base = client.post("/api/tools/base", json={"name": "Attuned Wand", "ilvl": 82})
        assert res_base.status_code == 200
        base_body = res_base.json()
        assert base_body["ok"] is True
        assert base_body["data"]["found"] is True
        assert len(base_body["data"]["top_prefixes"]) > 0

        res_regex = client.post("/api/tools/regex", json={"archetypes": ["ci"]})
        assert res_regex.status_code == 200
        regex_body = res_regex.json()
        assert regex_body["ok"] is True
        safe_raw = regex_body["data"].get("safe_runnable_regex") or regex_body["data"].get("regex")
        safe_regex = safe_raw["regex"] if isinstance(safe_raw, dict) else safe_raw
        assert 0 < len(safe_regex) <= 50


def test_chat_missing_key_returns_clear_zh_tw_error(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with TestClient(app) as client:
        res = client.post("/api/chat", json={"message": "能量護盾怎麼運作？"})
        assert res.status_code == 400
        assert "GEMINI_API_KEY" in res.json()["detail"]


def test_gemini_interactions_tool_loop_mock(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    calls: list[dict] = []

    def fake_create(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return SimpleNamespace(
                id="int_step_1",
                output_text=None,
                steps=[
                    SimpleNamespace(
                        type="function_call",
                        id="fc_1",
                        name="poe2_explain_mechanic",
                        arguments={"topic": "能量護盾"},
                    )
                ],
            )
        return SimpleNamespace(
            id="int_step_2",
            output_text="在 PoE2 0.5.5 中，混沌傷害對能量護盾造成雙倍傷害，流血與中毒會繞過能量護盾。",
            steps=[
                SimpleNamespace(
                    type="model_output",
                    content=[SimpleNamespace(type="text", text="done")],
                )
            ],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("google.genai.Client", return_value=fake_client):
        with TestClient(app) as client:
            res = client.post(
                "/api/chat",
                json={"session_id": "test-gem-1", "message": "能量護盾有什麼特點？", "provider": "gemini"},
            )
            assert res.status_code == 200
            data = res.json()
            assert data["provider"] == "gemini"
            assert data["model"] == "gemini-3.8-flash"
            assert "能量護盾" in data["answer"]
            assert len(data["traces"]) == 1
            assert data["traces"][0]["tool"] == "poe2_explain_mechanic"
            assert data["traces"][0]["ok"] is True

    # Verify interaction-scoped tools & system_instruction were passed on BOTH rounds
    assert len(calls) == 2
    assert calls[0]["system_instruction"]
    assert calls[1]["system_instruction"]
    assert calls[1]["previous_interaction_id"] == "int_step_1"
    assert calls[1]["input"][0]["type"] == "function_result"
    assert calls[1]["input"][0]["call_id"] == "fc_1"


def test_openai_tool_loop_mock(monkeypatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-oai-key")

    round_num = {"n": 0}

    def fake_create(**_kwargs):
        round_num["n"] += 1
        if round_num["n"] == 1:
            tc = SimpleNamespace(
                id="call_1",
                function=SimpleNamespace(
                    name="poe2_regex",
                    arguments='{"domain": "waystone", "avoid_hazards": true, "archetypes": ["es_ci"], "max_chars": 50}',
                ),
            )
            msg = SimpleNamespace(content=None, tool_calls=[tc])
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])
        msg = SimpleNamespace(content="已為你產生 CI 引路石安全正則。", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    with patch("openai.OpenAI", return_value=fake_client):
        with TestClient(app) as client:
            res = client.post(
                "/api/chat",
                json={"session_id": "test-oai-1", "message": "幫我生 CI 正則", "provider": "openai"},
            )
            assert res.status_code == 200
            data = res.json()
            assert data["provider"] == "openai"
            assert len(data["traces"]) == 1
            assert data["traces"][0]["tool"] == "poe2_regex"
            assert data["traces"][0]["ok"] is True


def test_gemini_503_auto_fallback_mock(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    tried_models: list[str] = []

    def fake_create(**kwargs):
        tried_models.append(kwargs["model"])
        if kwargs["model"] == "gemini-3.8-flash":
            raise RuntimeError("HTTP/1.1 503 Service Unavailable")
        return SimpleNamespace(
            id="int_fallback_1",
            output_text="已透過備援模型回答：被動格擋基礎上限為 50%。",
            steps=[
                SimpleNamespace(
                    type="model_output",
                    content=[SimpleNamespace(type="text", text="ok")],
                )
            ],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("google.genai.Client", return_value=fake_client):
        with TestClient(app) as client:
            res = client.post(
                "/api/chat",
                json={"session_id": "test-gem-503", "message": "格擋上限是多少？", "provider": "gemini"},
            )
            assert res.status_code == 200
            data = res.json()
            assert data["provider"] == "gemini"
            assert data["model"] == "gemini-3.5-flash-lite"
            assert data["fallback_from"] == "gemini-3.8-flash"
            assert "50%" in data["answer"]

    assert tried_models == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
