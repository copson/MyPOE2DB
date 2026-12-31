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
        assert "🧠 PoE2Brain" in res_home.text
        assert 'id="cfg-league"' in res_home.text
        assert 'target="_blank"' in res_home.text

        res_health = client.get("/api/health")
        assert res_health.status_code == 200
        health = res_health.json()
        assert health["ok"] is True
        assert health["patch"] == agent_bridge.POE2_PATCH
        assert isinstance(health.get("default_league"), str) and health["default_league"]
        assert isinstance(health.get("leagues"), list) and len(health["leagues"]) >= 2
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


def test_poe2db_lookup_tool_registered_and_works() -> None:
    import json

    core_names = {t["name"] for t in asyncio.run(agent_bridge.get_tool_specs("core"))}
    full_names = {t["name"] for t in asyncio.run(agent_bridge.get_tool_specs("full"))}
    assert "poe2db_lookup" in core_names
    assert "poe2db_lookup" in full_names

    class FakeResp:
        def __init__(self, status_code: int, text: str = "", url: str = "", json_data=None):
            self.status_code = status_code
            self.text = text
            self.url = url
            self._json = json_data

        def json(self):
            return self._json

    class FakeHttpClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def get(self, url, params=None):
            if "poe2db.tw" in url:
                return FakeResp(
                    200,
                    text="<html><head><title>鯊魚鰭 - 流亡2編年史</title></head><body><main>鯊魚鰭 任務物品 BaseType Shark Fin Class 任務物品</main></body></html>",
                    url="https://poe2db.tw/tw/Shark_Fin",
                )
            if "poe2wiki.net" in url:
                if params and params.get("list") == "search":
                    return FakeResp(200, json_data={"query": {"search": [{"title": "Tribal Medicine"}]}})
                return FakeResp(
                    200,
                    json_data={
                        "query": {
                            "pages": {
                                "10825": {
                                    "title": "Tribal Medicine",
                                    "extract": "Take the Shark Fin to Kaimana in Ngakanu for Kaom's Lesson.",
                                }
                            }
                        }
                    },
                )
            return FakeResp(404)

    with patch("agent_bridge.httpx.Client", FakeHttpClient):
        out, is_err, _ = asyncio.run(
            agent_bridge.invoke_mcp_tool("core", "poe2db_lookup", {"query": "鯊魚鰭"})
        )
        assert not is_err
        data = json.loads(out)
        assert data["ok"] is True
        assert data["english_name"] == "Shark Fin"
        assert data["wiki_title"] == "Tribal Medicine"
        assert "Kaimana" in data["wiki_extract"]

        bad_out, bad_err, _ = asyncio.run(
            agent_bridge.invoke_mcp_tool("core", "poe2db_lookup", {"url": "https://example.com/evil"})
        )
        assert bad_err is True
        assert "poe2db.tw" in bad_out


def test_update_status_endpoint() -> None:
    import json

    async def fake_invoke(_profile, _name, _args):
        payload = {
            "version": "0.3.3",
            "patch": "0.5.5",
            "update": {
                "latest_version": "0.3.4",
                "latest_poe2_patch": "0.5.6",
                "update_available": True,
                "patch_outdated": False,
                "should_notify": True,
                "checked_at": "2026-12-07T02:30:00Z",
            },
        }
        return json.dumps(payload), False, 12

    agent_bridge._UPDATE_STATUS_CACHE["ts"] = 0.0
    agent_bridge._UPDATE_STATUS_CACHE["data"] = None
    with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
        with TestClient(app) as client:
            res = client.get("/api/update-status?force=true")
            assert res.status_code == 200
            data = res.json()
            assert data["ok"] is True
            assert data["version"] == "0.3.3"
            assert data["latest_version"] == "0.3.4"
            assert data["update_available"] is True
            assert data["patch_outdated"] is False


def test_chat_auto_preloads_raw_pob_code_without_passing_blob_to_llm(monkeypatch) -> None:
    import json

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    part1 = "eN" + ("A" * 248)
    part2 = "B" * 250
    expected_compact = part1 + part2
    user_message = f"幫我分析這個分享碼：\n{part1}\n{part2}\n哪裡可以提升？"

    loaded_calls: list[dict] = []
    llm_inputs: list[str] = []

    async def fake_invoke(profile, name, args):
        loaded_calls.append({"profile": profile, "name": name, "args": args})
        return json.dumps({"slot": "main", "class_name": "Ranger", "ascendancy_name": "Deadeye"}), False, 42

    def fake_create(**kwargs):
        llm_inputs.append(str(kwargs["input"]))
        return SimpleNamespace(
            id="int_pob_preload_1",
            output_text="已幫你分析完成：銳眼 DPS 與抗性配置如下。",
            steps=[
                SimpleNamespace(
                    type="model_output",
                    content=[SimpleNamespace(type="text", text="ok")],
                )
            ],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
        with patch("google.genai.Client", return_value=fake_client):
            with TestClient(app) as client:
                res = client.post(
                    "/api/chat",
                    json={"session_id": "test-pob-preload", "message": user_message, "provider": "gemini"},
                )
                assert res.status_code == 200
                data = res.json()
                assert data["traces"][0]["tool"] == "poe2_pob_load (auto)"
                assert data["traces"][0]["ok"] is True

    assert len(loaded_calls) == 1
    assert loaded_calls[0]["name"] == "poe2_pob_load"
    assert loaded_calls[0]["args"]["source"] == expected_compact
    assert loaded_calls[0]["args"]["slot"] == agent_bridge._scope_pob_slot("test-pob-preload", "main")
    assert len(llm_inputs) == 1
    assert expected_compact not in llm_inputs[0]
    assert 'slot="main"' in llm_inputs[0]


def test_ninja_zh_tw_profile_url_resolution_and_preload() -> None:
    import json

    url = "https://poe.ninja/zh-tw/poe2/profile/CL-Liu-CA-1749/forbiddenrites/character/魯萊魯厚"
    src, _ = agent_bridge._extract_pob_source(f"請幫我分析這個角色 {url}")
    assert src == url

    fake_code = "eN" + ("X" * 160)
    calls: list[dict] = []

    async def fake_invoke(profile, name, args):
        calls.append({"profile": profile, "name": name, "args": args})
        return json.dumps({"slot": "main", "character": "魯萊魯厚"}), False, 10

    with patch("agent_bridge._sync_fetch_ninja_profile_pob", return_value=fake_code) as m_fetch:
        with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
            note_msg, traces = asyncio.run(
                agent_bridge._preload_pob_if_present(f"幫我看 {url}")
            )
            m_fetch.assert_called_once_with(url)
            assert len(calls) == 1
            assert calls[0]["args"]["source"] == fake_code
            assert traces[0]["ok"] is True
            assert 'slot="main"' in note_msg


def test_league_selection_enforced_for_trade_tools(monkeypatch) -> None:
    import json

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    captured_calls: list[dict] = []
    round_state = {"step": 0, "tool_league": None}

    async def fake_invoke(profile, name, args):
        captured_calls.append({"profile": profile, "name": name, "args": dict(args)})
        return json.dumps({"trade_url": "https://www.pathofexile.com/trade2/search/poe2/test", "sample_listings": []}), False, 15

    def fake_create(**_kwargs):
        round_state["step"] += 1
        if round_state["step"] % 2 == 1:
            tc_args = {"category": "weapon.crossbow", "max_price": 5, "price_currency": "exalted"}
            if round_state["tool_league"] is not None:
                tc_args["league"] = round_state["tool_league"]
            return SimpleNamespace(
                id=f"int_trade_{round_state['step']}",
                output_text=None,
                steps=[
                    SimpleNamespace(
                        type="function_call",
                        id=f"fc_trade_{round_state['step']}",
                        name="poe2_trade_link",
                        arguments=tc_args,
                    )
                ],
            )
        return SimpleNamespace(
            id=f"int_trade_done_{round_state['step']}",
            output_text="已查詢完成。",
            steps=[
                SimpleNamespace(
                    type="model_output",
                    content=[SimpleNamespace(type="text", text="done")],
                )
            ],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
        with patch("google.genai.Client", return_value=fake_client):
            with TestClient(app) as client:
                # 1) Tool omits league -> homepage-selected Standard must be injected
                res1 = client.post(
                    "/api/chat",
                    json={
                        "session_id": "test-league-1",
                        "message": "5E 買十字弓",
                        "provider": "gemini",
                        "league": "Standard",
                    },
                )
                assert res1.status_code == 200
                data1 = res1.json()
                assert data1["league"] == "Standard"
                assert captured_calls[0]["args"]["league"] == "Standard"

                # 2) User explicitly asks for HC in message -> explicit HC Forbidden Rites preserved
                round_state["tool_league"] = "HC Forbidden Rites"
                res2 = client.post(
                    "/api/chat",
                    json={
                        "session_id": "test-league-2",
                        "message": "幫我查專家服 (HC) 5E 十字弓",
                        "provider": "gemini",
                        "league": "Standard",
                    },
                )
                assert res2.status_code == 200
                assert captured_calls[1]["args"]["league"] == "HC Forbidden Rites"


def test_trade_link_base_type_auto_converted_to_category_and_lossless_links(monkeypatch) -> None:
    import json

    n1 = agent_bridge._normalize_trade_link_args("poe2_trade_link", {"base_type": "Crossbow", "max_price": 5})
    assert n1["category"] == "weapon.crossbow"
    assert "base_type" not in n1
    assert n1["price_currency"] == "exalted"
    assert n1["fetch_sample"] == 5

    n2 = agent_bridge._normalize_trade_link_args("poe2_trade_link", {"base_type": "十字弓", "max_price": 5})
    assert n2["category"] == "weapon.crossbow"
    assert "base_type" not in n2

    n3 = agent_bridge._normalize_trade_link_args("poe2_trade_link", {"base_type": "Engraved Crossbow", "max_price": 5})
    assert n3["base_type"] == "Engraved Crossbow"
    assert "category" not in n3

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    captured_calls: list[dict] = []
    calls = {"n": 0}
    gzip_qid = "H4sIAAAAAAAAAAAAAAAAAAAAAAAAA"
    verified_url = f"https://www.pathofexile.com/trade2/search/poe2/Forbidden%20Rites/{gzip_qid}"
    prefilled_url = "https://www.pathofexile.com/trade2/search/poe2/Forbidden%20Rites?q=%7B%22query%22%3A%7B%7D%7D"

    # Short non-gzip server query_id should be preserved untouched
    short_raw = json.dumps(
        {
            "verified": True,
            "query_id": "AbCdEf1234",
            "trade_url": "https://www.pathofexile.com/trade2/search/poe2/Forbidden%20Rites/AbCdEf1234",
            "prefilled_url": prefilled_url,
        }
    )
    assert json.loads(agent_bridge._prefer_browser_trade_url("poe2_trade_link", short_raw, False))["trade_url"].endswith("/AbCdEf1234")

    async def fake_invoke(profile, name, args):
        captured_calls.append({"profile": profile, "name": name, "args": dict(args)})
        return (
            json.dumps(
                {
                    "verified": True,
                    "league": "Forbidden Rites",
                    "query_id": gzip_qid,
                    "total_matches": 10000,
                    "trade_url": verified_url,
                    "prefilled_url": prefilled_url,
                    "summary": "weapon.crossbow | <=5",
                }
            ),
            False,
            20,
        )

    def fake_create(**_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(
                id="int_norm_1",
                output_text=None,
                steps=[
                    SimpleNamespace(
                        type="function_call",
                        id="fc_norm_1",
                        name="poe2_trade_link",
                        arguments={"base_type": "Crossbow", "max_price": 5},
                    )
                ],
            )
        return SimpleNamespace(
            id="int_norm_2",
            output_text="已幫你查好 5E 以內十字弓。",
            steps=[SimpleNamespace(type="model_output", content=[SimpleNamespace(type="text", text="done")])],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
        with patch("google.genai.Client", return_value=fake_client):
            with TestClient(app) as client:
                res = client.post(
                    "/api/chat",
                    json={
                        "session_id": "test-trade-norm-1",
                        "message": "5E 買十字弓",
                        "provider": "gemini",
                        "league": "Forbidden Rites",
                    },
                )
                assert res.status_code == 200
                data = res.json()
                assert captured_calls[0]["args"]["category"] == "weapon.crossbow"
                assert "base_type" not in captured_calls[0]["args"]
                assert captured_calls[0]["args"]["price_currency"] == "exalted"
                assert captured_calls[0]["args"]["fetch_sample"] == 5
                assert len(data["trade_links"]) == 1
                assert data["trade_links"][0]["url"] == prefilled_url
                assert data["trade_links"][0]["verified"] is True
                assert data["trade_links"][0]["total_matches"] == 10000


def test_core_includes_pob_compare_and_dual_preload() -> None:
    import json

    core_names = {t["name"] for t in asyncio.run(agent_bridge.get_tool_specs("core"))}
    assert "poe2_pob_compare" in core_names
    assert "poe2_pob_stats" in core_names

    msg = (
        "這是我的角色 https://poe.ninja/zh-tw/poe2/profile/CL-Liu-CA-1749/forbiddenrites/character/魯萊魯厚，"
        "我想比對這個古靈 https://poe.ninja/zh-tw/poe2/builds/forbiddenrites/character/TopPlayer-9999/GemlingGod。"
    )
    sources, _cleaned = agent_bridge._extract_pob_sources(msg)
    assert len(sources) == 2
    assert sources[0] == "https://poe.ninja/zh-tw/poe2/profile/CL-Liu-CA-1749/forbiddenrites/character/魯萊魯厚"
    assert sources[1] == "https://poe.ninja/zh-tw/poe2/builds/forbiddenrites/character/TopPlayer-9999/GemlingGod"

    fake_code = "eN" + ("Z" * 160)
    calls: list[dict] = []

    async def fake_invoke(profile, name, args):
        calls.append({"profile": profile, "name": name, "args": dict(args)})
        return json.dumps({"slot": args["slot"], "ok": True}), False, 12

    with patch("agent_bridge._sync_fetch_ninja_profile_pob", return_value=fake_code) as m_fetch:
        with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
            note_msg, traces = asyncio.run(agent_bridge._preload_pob_if_present(msg))
            m_fetch.assert_called_once_with(sources[0])
            assert len(calls) == 2
            assert calls[0]["args"]["slot"] == "main"
            assert calls[0]["args"]["source"] == fake_code
            assert calls[1]["args"]["slot"] == "ref"
            assert calls[1]["args"]["source"] == "https://poe.ninja/poe2/builds/forbiddenrites/character/TopPlayer-9999/GemlingGod"
            assert len(traces) == 2
            assert all(t["ok"] is True for t in traces)
            assert 'slot="main"' in note_msg
            assert 'slot="ref"' in note_msg
            assert "poe2_pob_compare" in note_msg


def test_optional_access_key_protection(monkeypatch) -> None:
    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    with TestClient(app) as client:
        h_open = client.get("/api/health").json()
        assert h_open["auth_required"] is False
        assert client.post("/api/tools/knowledge", json={"query": "能量護盾", "limit": 2}).status_code == 200

    monkeypatch.setenv("APP_ACCESS_KEY", "poe2-secret-123")
    with TestClient(app) as client:
        home = client.get("/")
        assert home.status_code == 200
        assert 'id="auth-modal"' in home.text

        h_locked = client.get("/api/health").json()
        assert h_locked["auth_required"] is True

        assert client.post("/api/chat", json={"message": "hi"}).status_code == 401
        assert client.post("/api/tools/knowledge", json={"query": "能量護盾", "limit": 2}).status_code == 401

        assert client.post("/api/auth/verify", json={"access_key": "wrong"}).status_code == 401
        ok_verify = client.post("/api/auth/verify", json={"access_key": "poe2-secret-123"})
        assert ok_verify.status_code == 200
        assert ok_verify.json()["ok"] is True

        r_hdr = client.post(
            "/api/tools/knowledge",
            json={"query": "能量護盾", "limit": 2},
            headers={"X-Access-Key": "poe2-secret-123"},
        )
        assert r_hdr.status_code == 200

        r_bearer = client.post(
            "/api/tools/knowledge",
            json={"query": "能量護盾", "limit": 2},
            headers={"Authorization": "Bearer poe2-secret-123"},
        )
        assert r_bearer.status_code == 200


def test_pob_slots_isolated_per_session(monkeypatch) -> None:
    import json
    from poe2brain.cli._fast_common import _fast_is_valid_slot_name

    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    alice_main = agent_bridge._scope_pob_slot("alice", "main")
    alice_ref = agent_bridge._scope_pob_slot("alice", "ref")
    bob_main = agent_bridge._scope_pob_slot("bob", "main")
    bob_ref = agent_bridge._scope_pob_slot("bob", "ref")

    assert alice_main != bob_main
    assert alice_ref != bob_ref
    assert _fast_is_valid_slot_name(alice_main)
    assert _fast_is_valid_slot_name(bob_ref)
    assert agent_bridge._scope_pob_slot("alice", alice_main) == alice_main

    cmp_scoped = agent_bridge._apply_session_pob_slots(
        "poe2_pob_compare", {"slot_a": "main", "slot_b": "ref"}, "alice"
    )
    assert cmp_scoped["slot_a"] == alice_main
    assert cmp_scoped["slot_b"] == alice_ref

    audit_scoped = agent_bridge._apply_session_pob_slots("poe2_pob_audit", {}, "alice")
    assert audit_scoped["slot"] == alice_main

    regex_untouched = agent_bridge._apply_session_pob_slots(
        "poe2_regex", {"domain": "waystone"}, "alice"
    )
    assert "slot" not in regex_untouched

    captured_calls: list[dict] = []

    async def fake_invoke(profile, name, args):
        captured_calls.append({"profile": profile, "name": name, "args": dict(args)})
        return json.dumps({"ok": True}), False, 10

    step = {"n": 0}

    def fake_create(**_kwargs):
        step["n"] += 1
        round_in_user = (step["n"] - 1) % 3
        if round_in_user == 0:
            return SimpleNamespace(
                id=f"int_{step['n']}",
                output_text=None,
                steps=[
                    SimpleNamespace(
                        type="function_call",
                        id=f"fc_a_{step['n']}",
                        name="poe2_pob_audit",
                        arguments={"lang": "zh"},
                    )
                ],
            )
        if round_in_user == 1:
            return SimpleNamespace(
                id=f"int_{step['n']}",
                output_text=None,
                steps=[
                    SimpleNamespace(
                        type="function_call",
                        id=f"fc_b_{step['n']}",
                        name="poe2_pob_compare",
                        arguments={"slot_a": "main", "slot_b": "ref"},
                    )
                ],
            )
        return SimpleNamespace(
            id=f"int_{step['n']}",
            output_text="比對與審計完成。",
            steps=[SimpleNamespace(type="model_output", content=[SimpleNamespace(type="text", text="done")])],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    code_alice = "eN" + ("A" * 160)
    code_bob = "eN" + ("B" * 160)

    with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
        with patch("google.genai.Client", return_value=fake_client):
            with TestClient(app) as client:
                r_alice = client.post(
                    "/api/chat",
                    json={"session_id": "alice", "message": f"分析 {code_alice}", "provider": "gemini"},
                )
                assert r_alice.status_code == 200

                r_bob = client.post(
                    "/api/chat",
                    json={"session_id": "bob", "message": f"分析 {code_bob}", "provider": "gemini"},
                )
                assert r_bob.status_code == 200

    # Expect 3 calls per session: preload poe2_pob_load, poe2_pob_audit, poe2_pob_compare
    assert len(captured_calls) == 6
    alice_calls = captured_calls[:3]
    bob_calls = captured_calls[3:]

    assert alice_calls[0]["name"] == "poe2_pob_load"
    assert alice_calls[0]["args"]["slot"] == alice_main
    assert alice_calls[1]["name"] == "poe2_pob_audit"
    assert alice_calls[1]["args"]["slot"] == alice_main
    assert alice_calls[2]["name"] == "poe2_pob_compare"
    assert alice_calls[2]["args"]["slot_a"] == alice_main
    assert alice_calls[2]["args"]["slot_b"] == alice_ref

    assert bob_calls[0]["name"] == "poe2_pob_load"
    assert bob_calls[0]["args"]["slot"] == bob_main
    assert bob_calls[1]["name"] == "poe2_pob_audit"
    assert bob_calls[1]["args"]["slot"] == bob_main
    assert bob_calls[2]["name"] == "poe2_pob_compare"
    assert bob_calls[2]["args"]["slot_a"] == bob_main
    assert bob_calls[2]["args"]["slot_b"] == bob_ref


def test_craft_charts_in_chat_and_direct_toolbox(monkeypatch) -> None:
    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    core_names = {t["name"] for t in asyncio.run(agent_bridge.get_tool_specs("core"))}
    assert "poe2_craft_next" in core_names
    assert "poe2_craft_sweetspot" in core_names

    with TestClient(app) as client:
        home = client.get("/")
        assert home.status_code == 200
        assert 'id="btn-craft"' in home.text
        assert "renderCraftCharts" in home.text

        # Real in-process craft planner calculation (offline prices)
        res_direct = client.post(
            "/api/tools/craft-plan",
            json={
                "base": "Attuned Wand",
                "target": ["Spell Damage", "Lightning Spell Skills"],
                "ilvl": 82,
                "buy_exalted": 1200,
                "offline_prices": True,
            },
        )
        assert res_direct.status_code == 200
        body = res_direct.json()
        assert body["ok"] is True
        chart = body["chart"]
        assert chart["kind"] == "craft_plan"
        assert chart["p50_cost_exalted"] > 0
        assert chart["p80_cost_exalted"] >= chart["p50_cost_exalted"]
        assert chart["trade_vs_craft"]["recommendation"] == "buy"
        assert len(chart["policy_steps"]) >= 1
        assert len(chart["candidate_actions"]) >= 1

    # Verify chat also attaches craft_charts automatically when LLM calls poe2_craft_plan
    calls = {"n": 0}

    def fake_create(**_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(
                id="int_craft_1",
                output_text=None,
                steps=[
                    SimpleNamespace(
                        type="function_call",
                        id="fc_craft_1",
                        name="poe2_craft_plan",
                        arguments={
                            "base": "Attuned Wand",
                            "target": ["Spell Damage", "Lightning Spell Skills"],
                            "ilvl": 82,
                            "buy_exalted": 1200,
                            "offline_prices": True,
                        },
                    )
                ],
            )
        return SimpleNamespace(
            id="int_craft_2",
            output_text="精算完成：建議直接從市集購買。",
            steps=[SimpleNamespace(type="model_output", content=[SimpleNamespace(type="text", text="done")])],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("google.genai.Client", return_value=fake_client):
        with TestClient(app) as client:
            res_chat = client.post(
                "/api/chat",
                json={
                    "session_id": "test-craft-chart-1",
                    "message": "82 級調諧法杖做 T1 法傷 + 閃電法術技能等級成本多少？",
                    "provider": "gemini",
                },
            )
            assert res_chat.status_code == 200
            chat_data = res_chat.json()
            assert len(chat_data["craft_charts"]) == 1
            assert chat_data["craft_charts"][0]["kind"] == "craft_plan"
            assert chat_data["craft_charts"][0]["base_type"] == "Attuned Wand"


def test_live_leagues_discovery_marks_unreleased_season() -> None:
    agent_bridge._LIVE_LEAGUES_CACHE["ts"] = 0.0
    agent_bridge._LIVE_LEAGUES_CACHE["ids"] = None

    with patch("agent_bridge._fetch_live_trade2_league_ids", return_value=["Standard", "Hardcore"]):
        default_lg, options = asyncio.run(agent_bridge.get_live_leagues_info(force=True))
        assert default_lg == "Standard"
        by_val = {o["value"]: o for o in options}
        assert by_val["Standard"]["live"] is True
        assert "開放中" in by_val["Standard"]["label"]
        assert agent_bridge.DEFAULT_LEAGUE in by_val
        assert by_val[agent_bridge.DEFAULT_LEAGUE]["live"] is False
        assert "尚未開服" in by_val[agent_bridge.DEFAULT_LEAGUE]["label"]

    with patch(
        "agent_bridge._fetch_live_trade2_league_ids",
        return_value=[agent_bridge.DEFAULT_LEAGUE, "Standard", "Hardcore"],
    ):
        default_lg2, options2 = asyncio.run(agent_bridge.get_live_leagues_info(force=True))
        assert default_lg2 == agent_bridge.DEFAULT_LEAGUE
        by_val2 = {o["value"]: o for o in options2}
        assert by_val2[agent_bridge.DEFAULT_LEAGUE]["live"] is True
        assert "開放中" in by_val2[agent_bridge.DEFAULT_LEAGUE]["label"]


def test_empty_ninja_search_blocks_llm_hallucination(monkeypatch) -> None:
    import json

    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def fake_invoke(_profile, _name, _args):
        return (
            json.dumps(
                {
                    "league": "Conquerors of Wraeclast",
                    "league_matched": False,
                    "corpus_total_builds": 0,
                    "matched_builds": 0,
                    "returned_builds": 0,
                }
            ),
            False,
            15,
        )

    calls = {"n": 0}

    def fake_create(**_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(
                id="int_ninja_empty_1",
                output_text=None,
                steps=[
                    SimpleNamespace(
                        type="function_call",
                        id="fc_ninja_1",
                        name="poe2_ninja_search",
                        arguments={"league": "Conquerors of Wraeclast", "preset": "sleeper"},
                    )
                ],
            )
        return SimpleNamespace(
            id="int_ninja_empty_2",
            output_text="推薦 3 套黑馬 BD：1. 雙手劍旋風斬...",
            steps=[SimpleNamespace(type="model_output", content=[SimpleNamespace(type="text", text="bad")])],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
        with patch("google.genai.Client", return_value=fake_client):
            with TestClient(app) as client:
                res = client.post(
                    "/api/chat",
                    json={
                        "session_id": "test-anti-hallucination",
                        "message": "推薦目前賽季 Top 3 黑馬 BD",
                        "provider": "gemini",
                        "league": "Conquerors of Wraeclast",
                    },
                )
                assert res.status_code == 200
                ans = res.json()["answer"]
                assert "雙手劍" not in ans
                assert "旋風斬" not in ans
                assert "查無" in ans
                assert "Conquerors of Wraeclast" in ans
                assert "Standard" in ans


def test_mcp_tool_timeout_releases_lock_cleanly(monkeypatch) -> None:
    import json

    monkeypatch.setattr(agent_bridge, "MCP_TOOL_TIMEOUT_SEC", 0.05)

    class SlowServer:
        async def call_tool(self, _name, _args):
            await asyncio.sleep(0.5)
            return []

    with patch("agent_bridge.get_mcp_server", return_value=SlowServer()):
        out_text, is_err, _elapsed = asyncio.run(
            agent_bridge.invoke_mcp_tool("core", "poe2_ninja_search", {"league": "Standard"})
        )
        assert is_err is True
        parsed = json.loads(out_text)
        assert "逾時" in parsed["error"]
        assert not agent_bridge._TOOL_LOCK.locked()

    with TestClient(app) as client:
        home = client.get("/")
        assert 'id="btn-cancel"' in home.text
        assert "AbortController" in home.text
        assert 'id="btn-chat-import-file"' in home.text
        assert 'id="btn-pob-export-build"' in home.text
        assert 'id="btn-pob-share-pobbin"' in home.text
        assert 'id="btn-pob-share-poe2db"' in home.text
        assert 'class="composer-sub-actions"' in home.text
        assert "@media (max-width: 680px)" in home.text


def test_share_site_download_url_resolution() -> None:
    resolve = agent_bridge._resolve_share_site_download_url
    assert resolve("https://pobb.in/abc123") == ("pobb.in", "https://pobb.in/pob/abc123")
    assert resolve("https://maxroll.gg/poe2/pob/xyz") == ("Maxroll", "https://maxroll.gg/poe2/api/pob/xyz")
    assert resolve("https://poe.ninja/poe2/pob/abc") == ("poe.ninja", "https://poe.ninja/poe2/pob/raw/abc")
    assert resolve("https://poe2.ninja/pob/abc") == ("poe.ninja", "https://poe.ninja/poe2/pob/raw/abc")
    assert resolve("https://poe2db.tw/pob/abc") == ("poe2db.tw", "https://poe2db.tw/pob/abc/raw")
    assert resolve("https://poedb.tw/pob/abc") == ("poedb.tw", "https://poedb.tw/pob/abc/raw")
    assert resolve("https://pob.codes/b/abc") == ("pob.codes", "https://api.pob.codes/abc/raw")
    assert resolve("https://pastebin.com/AbC123") == ("Pastebin.com", "https://pastebin.com/raw/AbC123")
    assert resolve("https://pastebinp.com/AbC123") == ("PastebinP.com", "https://pastebinp.com/raw/AbC123")
    assert resolve("https://rentry.co/mypaste") == ("Rentry.co", "https://rentry.co/paste/mypaste/raw")
    assert resolve("https://example.com/whatever") is None
    assert resolve("https://maxroll.gg/poe2/build-guides/deadeye") is None
    assert "poe2_pob_export" in agent_bridge._CORE_EXTRA_TOOLS


def test_extract_pob_sources_multisite_and_ggg_build_json() -> None:
    import json

    sample_build = json.dumps(
        {
            "version": 1,
            "name": "Conqueror Spark",
            "class": "Sorceress",
            "ascendancy": "Stormweaver",
            "tree": [101, 202, 303],
            "skillGroups": [{"label": "Main", "gems": ["Spark"]}],
        }
    )
    msg_json = f"請幫我健檢這個官方檔案：\n{sample_build}\n另外順便忽略 {{not_a_build: 1}}。"
    sources_json, cleaned_json = agent_bridge._extract_pob_sources(msg_json)
    assert sources_json == [sample_build]
    assert "[已省略 GGG .build 檔案內容]" in cleaned_json
    assert "{not_a_build: 1}" in cleaned_json

    msg_urls = (
        "先看 https://poe2db.tw/pob/Abc99 ，再比對 https://rentry.co/my-poe2-build "
        "和 https://pob.codes/b/XYZ"
    )
    sources_urls, _ = agent_bridge._extract_pob_sources(msg_urls, max_sources=3)
    assert sources_urls == [
        "https://poe2db.tw/pob/Abc99",
        "https://rentry.co/my-poe2-build",
        "https://pob.codes/b/XYZ",
    ]


def test_pob_import_and_export_endpoints(monkeypatch) -> None:
    import json

    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    fake_paths = SimpleNamespace(is_ready=True)
    calls: list[tuple[str, str, dict]] = []

    async def fake_invoke(profile, name, args):
        calls.append((profile, name, dict(args)))
        if name == "poe2_pob_load":
            return json.dumps({"class": "Ranger", "ascendancy": "Deadeye", "level": 92}), False, 10
        if name == "poe2_pob_export":
            if args.get("fmt") == "ggg_json":
                payload = json.dumps({"version": 1, "name": "Deadeye: Tornado/Shot?", "tree": [1, 2]})
                return json.dumps({"slot": args["slot"], "format": "ggg_json", "exported": payload}), False, 12
            if args.get("fmt") == "code":
                return json.dumps({"slot": args["slot"], "format": "code", "exported": "eN" + ("A" * 100)}), False, 8
        return json.dumps({"error": f"unexpected {name}"}), True, 5

    class FakeHttpResp:
        status_code = 200
        text = "eN" + ("B" * 120)

    class FakeHttpClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url):
            assert url == "https://poe2db.tw/pob/demo123/raw"
            return FakeHttpResp()

    with patch("agent_bridge.get_pob2_paths", return_value=fake_paths):
        with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
            with patch("agent_bridge.httpx.Client", FakeHttpClient):
                with TestClient(app) as client:
                    res_imp = client.post(
                        "/api/tools/pob-import",
                        json={"source": "https://poe2db.tw/pob/demo123", "slot": "main", "session_id": "sess-1"},
                    )
                    assert res_imp.status_code == 200
                    imp_body = res_imp.json()
                    assert imp_body["ok"] is True
                    assert imp_body["slot"] == "main"
                    assert imp_body["load"]["ascendancy"] == "Deadeye"
                    assert calls[0][2]["source"] == "eN" + ("B" * 120)

                    res_exp = client.post(
                        "/api/tools/pob-export",
                        json={"slot": "main", "fmt": "ggg_json", "session_id": "sess-1"},
                    )
                    assert res_exp.status_code == 200
                    exp_body = res_exp.json()
                    assert exp_body["ok"] is True
                    assert exp_body["format"] == "ggg_json"
                    assert exp_body["filename"] == "Deadeye_Tornado_Shot.build"
                    assert '"tree": [1, 2]' in exp_body["content"]

                    res_bad = client.post(
                        "/api/tools/pob-export",
                        json={"slot": "main", "fmt": "bad_fmt", "session_id": "sess-1"},
                    )
                    assert res_bad.status_code == 200
                    assert res_bad.json()["ok"] is False


def test_pob_share_endpoint_pobbin_and_poe2db(monkeypatch) -> None:
    import json

    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    fake_paths = SimpleNamespace(is_ready=True)
    posts: list[dict] = []

    async def fake_invoke(_profile, name, args):
        assert name == "poe2_pob_export"
        assert args["fmt"] == "code"
        return json.dumps({"slot": args["slot"], "format": "code", "exported": "eN" + ("C" * 100)}), False, 5

    class FakeShareResp:
        def __init__(self, url_key: str):
            self.status_code = 200
            self.text = url_key

    class FakeShareClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, url, headers=None, content=b""):
            posts.append({"url": url, "headers": headers or {}, "content": content})
            if "pobb.in" in url:
                return FakeShareResp("share999")
            return FakeShareResp("https://poe2db.tw/pob/tw888")

    with patch("agent_bridge.get_pob2_paths", return_value=fake_paths):
        with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
            with patch("agent_bridge.httpx.Client", FakeShareClient):
                with TestClient(app) as client:
                    r1 = client.post(
                        "/api/tools/pob-share",
                        json={"site": "pobb.in", "slot": "main", "session_id": "sess-share"},
                    )
                    assert r1.status_code == 200
                    b1 = r1.json()
                    assert b1["ok"] is True
                    assert b1["site"] == "pobb.in"
                    assert b1["url"] == "https://pobb.in/share999"

                    r2 = client.post(
                        "/api/tools/pob-share",
                        json={"site": "poe2db.tw", "slot": "main", "session_id": "sess-share"},
                    )
                    assert r2.status_code == 200
                    b2 = r2.json()
                    assert b2["ok"] is True
                    assert b2["site"] == "poe2db.tw"
                    assert b2["url"] == "https://poe2db.tw/pob/tw888"

    assert len(posts) == 2
    assert posts[0]["url"] == "https://pobb.in/pob/"
    assert posts[0]["headers"]["Content-Type"] == "text/plain"
    assert posts[1]["url"] == "https://poe2db.tw/pob/api/gen"


def test_chat_surfaces_pob_slots_and_inline_build_exports(monkeypatch) -> None:
    import json

    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def fake_invoke(_profile, name, args):
        assert name == "poe2_pob_export"
        exported_json = json.dumps({"version": 1, "name": "Ice Shot Deadeye", "tree": [10, 20]})
        return (
            json.dumps({"slot": args["slot"], "format": "ggg_json", "exported": exported_json}),
            False,
            14,
        )

    calls = {"n": 0}

    def fake_create(**_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return SimpleNamespace(
                id="int_exp_1",
                output_text=None,
                steps=[
                    SimpleNamespace(
                        type="function_call",
                        id="fc_exp_1",
                        name="poe2_pob_export",
                        arguments={"slot": "main", "fmt": "ggg_json"},
                    )
                ],
            )
        return SimpleNamespace(
            id="int_exp_2",
            output_text="已幫你匯出 `.build` 檔案，請點擊下方按鈕下載。",
            steps=[SimpleNamespace(type="model_output", content=[SimpleNamespace(type="text", text="ok")])],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
        with patch("google.genai.Client", return_value=fake_client):
            with TestClient(app) as client:
                res = client.post(
                    "/api/chat",
                    json={"session_id": "test-export-chat", "message": "匯出成 .build 檔", "provider": "gemini"},
                )
                assert res.status_code == 200
                body = res.json()
                assert body["pob_slots"] == [{"slot": "main", "label": "主槽位 (main)"}]
                assert len(body["build_exports"]) == 1
                exp = body["build_exports"][0]
                assert exp["slot"] == "main"
                assert exp["format"] == "ggg_json"
                assert exp["filename"] == "Ice_Shot_Deadeye.build"
                assert '"Ice Shot Deadeye"' in exp["content"]


def test_invoke_mcp_tool_dispatches_full_and_falls_back_on_unknown_tool() -> None:
    import json

    seen_profiles: list[tuple[str, str]] = []

    class FakeServer:
        def __init__(self, prof: str) -> None:
            self.prof = prof

        async def call_tool(self, name: str, args: dict):
            seen_profiles.append((self.prof, name))
            if name == "poe2_custom" and self.prof == "full":
                raise RuntimeError("ToolError: Unknown tool: poe2_custom")
            return [SimpleNamespace(text=json.dumps({"ok": True, "profile": self.prof, "name": name}))]

    with patch("agent_bridge.ensure_default_realm", return_value="international"):
        with patch("agent_bridge.get_mcp_server", side_effect=lambda profile="core": FakeServer(profile)):
            out1, err1, _ = asyncio.run(
                agent_bridge.invoke_mcp_tool("core", "poe2_pob_load", {"source": "x"})
            )
            assert err1 is False
            assert json.loads(out1)["profile"] == "full"

            out2, err2, _ = asyncio.run(
                agent_bridge.invoke_mcp_tool("core", "poe2_module", {"action": "list"})
            )
            assert err2 is False
            assert json.loads(out2)["profile"] == "core"

            out3, err3, _ = asyncio.run(
                agent_bridge.invoke_mcp_tool("core", "poe2_custom", {})
            )
            assert err3 is False
            assert json.loads(out3)["profile"] == "core"

    assert seen_profiles == [
        ("full", "poe2_pob_load"),
        ("core", "poe2_module"),
        ("full", "poe2_custom"),
        ("core", "poe2_custom"),
    ]


def test_pob_load_retries_ggg_build_skipping_unequippable_quiver_slot() -> None:
    import json

    build_doc = {
        "version": 1,
        "name": "Starter - [1.0] Fubgun Gas Arrow Shadow",
        "class": "Shadow",
        "passives": ["node_1", "node_2"],
        "skills": [{"id": "gas_arrow"}],
        "inventory_slots": [
            {
                "inventory_id": "Offhand1",
                "slot_x": 0,
                "additional_text": "<rare>{<b>{Imported Item\nPrimed Quiver}}\n",
            },
            {
                "inventory_id": "Helm1",
                "slot_x": 0,
                "additional_text": "<rare>{<b>{Life Helm\nTwig Circlet}}\n",
            },
        ],
    }
    calls: list[str] = []

    class FakeServer:
        async def call_tool(self, name: str, args: dict):
            assert name == "poe2_pob_load"
            src = args["source"]
            calls.append(src)
            parsed = json.loads(src)
            inv_ids = {entry["inventory_id"] for entry in parsed["inventory_slots"]}
            if "Offhand1" in inv_ids:
                return [
                    SimpleNamespace(
                        text=json.dumps(
                            {
                                "ok": False,
                                "error": "Could not load planner build: Planner item 'Imported Item, Primed Quiver' cannot be equipped in Weapon 2",
                                "error_type": "Pob2BridgeError",
                            }
                        )
                    )
                ]
            return [
                SimpleNamespace(
                    text=json.dumps(
                        {"class": "Shadow", "ascendancy": "", "level": 50, "main_skill": "Gas Arrow"}
                    )
                )
            ]

    with patch("agent_bridge.ensure_default_realm", return_value="international"):
        with patch("agent_bridge.get_mcp_server", return_value=FakeServer()):
            out, err, _ = asyncio.run(
                agent_bridge.invoke_mcp_tool(
                    "full",
                    "poe2_pob_load",
                    {"source": json.dumps(build_doc), "slot": "main", "lang": "zh"},
                )
            )

    assert err is False
    assert len(calls) == 2
    retried_doc = json.loads(calls[1])
    assert [s["inventory_id"] for s in retried_doc["inventory_slots"]] == ["Helm1"]
    result = json.loads(out)
    assert result["class"] == "Shadow"
    assert result["skipped_planner_items"] == [
        {
            "slot": "Weapon 2",
            "item": "Imported Item, Primed Quiver",
            "note_preview": "<rare>{<b>{Imported Item\nPrimed Quiver}}",
        }
    ]


def test_preprocess_ggg_build_hydrates_uniques_charms_numbered_mods_and_level() -> None:
    import json

    build_doc = {
        "author": "Fubgun",
        "ascendancy": "Shadow2",
        "name": "Starter - [1.0] Fubgun Gas Arrow Shadow",
        "inventory_slots": [
            {"inventory_id": "Weapon1", "slot_x": 0, "unique_name": "The Flame of Hope"},
            {
                "inventory_id": "Offhand1",
                "slot_x": 0,
                "level_interval": [51, 100],
                "additional_text": "Primed Quiver\n1. Adds 12 to 22 Physical Damage to Attacks\n2. +1 to Level of all Projectile Skills",
            },
            {
                "inventory_id": "Weapon2",
                "slot_x": 0,
                "level_interval": [72, 100],
                "additional_text": "Honed Dagger\n1. +31 to Intelligence\n2. 26% increased Attack Speed",
            },
            {
                "inventory_id": "Offhand2",
                "slot_x": 0,
                "level_interval": [72, 100],
                "additional_text": "Honed Dagger\n1. +31 to Intelligence",
            },
            {
                "inventory_id": "BodyArmour1",
                "slot_x": 0,
                "level_interval": [75, 100],
                "additional_text": "Falconer's Jacket\n1. +182 to Evasion Rating",
            },
            {"inventory_id": "Boots1", "slot_x": 0, "unique_name": "Birth of Fury"},
            {"inventory_id": "Charm1", "slot_x": 0, "additional_text": "Thawing Charm\n1. Recover 96 Life when Used"},
            {"inventory_id": "Charm1", "slot_x": 1, "unique_name": "The Fall of the Axe"},
            {"inventory_id": "Charm1", "slot_x": 2, "additional_text": "Dousing Charm\n1. 31% increased maximum Charges"},
        ],
        "passives": [{"id": f"node_{i}"} for i in range(100)] + [{"id": "ws_node", "weapon_set": 1}],
        "skills": [{"id": "Metadata/Items/Gem/SkillGemGasArrow", "level_interval": [22, 100]}],
    }

    unique_db = {
        "The Flame of Hope": {
            "name": "The Flame of Hope",
            "base_type": "Shortbow",
            "implicits": [],
            "explicits": ["Adds 10 to 20 Fire Damage"],
        },
        "Birth of Fury": {
            "name": "Birth of Fury",
            "base_type": "Stone Greaves",
            "implicits": [],
            "explicits": ["20% increased Movement Speed"],
        },
        "The Fall of the Axe": {
            "name": "The Fall of the Axe",
            "base_type": "Silver Charm",
            "implicits": [],
            "explicits": ["Grants Onslaught when Used"],
        },
    }
    captured_load_args: list[dict] = []

    class FakeServer:
        async def call_tool(self, name: str, args: dict):
            if name == "poe2_inspect_unique":
                return [SimpleNamespace(text=json.dumps(unique_db[args["name"]]))]
            assert name == "poe2_pob_load"
            captured_load_args.append(dict(args))
            return [SimpleNamespace(text=json.dumps({"class": "Shadow", "ascendancy": "Infiltrator", "level": args["level"]}))]

    with patch("agent_bridge.ensure_default_realm", return_value="international"):
        with patch("agent_bridge.get_mcp_server", return_value=FakeServer()):
            out, err, _ = asyncio.run(
                agent_bridge.invoke_mcp_tool(
                    "full",
                    "poe2_pob_load",
                    {"source": json.dumps(build_doc), "slot": "main", "lang": "zh"},
                )
            )

    assert err is False
    assert len(captured_load_args) == 1
    assert captured_load_args[0]["level"] == 78
    processed = json.loads(captured_load_args[0]["source"])
    assert processed["ascendancy"] == "Infiltrator"

    by_slot = {(s["inventory_id"], s["slot_x"]): s for s in processed["inventory_slots"]}
    assert "Rarity: UNIQUE\nThe Flame of Hope\nShortbow" in by_slot[("Weapon1", 0)]["additional_text"]
    assert "Rarity: UNIQUE\nBirth of Fury\nStone Greaves" in by_slot[("Boots1", 0)]["additional_text"]
    assert "1. Adds 12" not in by_slot[("Offhand1", 0)]["additional_text"]
    assert "\nAdds 12 to 22 Physical Damage to Attacks\n" in by_slot[("Offhand1", 0)]["additional_text"]
    assert ("Weapon2", 0) in by_slot and ("Offhand2", 0) in by_slot
    assert "1. +31" not in by_slot[("Weapon2", 0)]["additional_text"]
    assert ("Charm1", 0) not in by_slot and ("Flask1", 2) in by_slot
    assert "Rarity: UNIQUE\nThe Fall of the Axe\nSilver Charm" in by_slot[("Flask1", 3)]["additional_text"]
    assert ("Flask1", 4) in by_slot
    assert json.loads(out)["level"] == 78


def test_dedupe_ggg_passives_prevents_weapon_set_severing_base_tree() -> None:
    raw_passives = [
        {"id": "shadow_monk_notable2"},
        {"id": "dexterity6"},
        {"id": "area_attacks58", "weapon_set": 1},
        {"id": "dexterity6", "weapon_set": 1},
        {"id": "shared_ws_node", "weapon_set": 1},
        {"id": "shared_ws_node", "weapon_set": 2},
        {"id": "intelligence79", "weapon_set": 2},
        {"id": "shadow_monk_notable2", "weapon_set": 2},
        {"id": "AscendancyShadow2Notable4"},
        {"id": "intelligence79"},
        {"id": "dexterity42"},
    ]
    deduped = agent_bridge._dedupe_ggg_passives(raw_passives)
    by_id = {entry["id"]: entry for entry in deduped}
    assert len(deduped) == 6
    assert "weapon_set" not in by_id["shadow_monk_notable2"]
    assert "weapon_set" not in by_id["dexterity6"]
    assert "weapon_set" not in by_id["shared_ws_node"]
    assert "weapon_set" not in by_id["AscendancyShadow2Notable4"]
    assert "weapon_set" not in by_id["dexterity42"]
    assert by_id["area_attacks58"].get("weapon_set") == 1
    assert by_id["intelligence79"].get("weapon_set") == 2


def test_parse_image_data_url_validation() -> None:
    import pytest

    assert agent_bridge._parse_image_data_url(None) is None
    assert agent_bridge._parse_image_data_url("") is None
    mime, b64 = agent_bridge._parse_image_data_url("data:image/jpg;base64,aGVsbG8=")
    assert mime == "image/jpeg"
    assert b64 == "aGVsbG8="

    with pytest.raises(ValueError):
        agent_bridge._parse_image_data_url("data:text/plain;base64,aGVsbG8=")


def test_chat_with_image_and_item_parse_endpoints(monkeypatch) -> None:
    import json

    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    fake_img = "data:image/png;base64,aGVsbG8="
    captured_inputs: list = []

    def fake_create(**kwargs):
        captured_inputs.append(kwargs["input"])
        if kwargs.get("store") is False:
            return SimpleNamespace(
                id="int_parse_1",
                output_text=json.dumps(
                    {
                        "name": "Gale Tread",
                        "base_type_zh": "華麗脛甲",
                        "base_type_en": "Ornate Greaves",
                        "item_class": "Boots",
                        "rarity": "Rare",
                        "ilvl": 82,
                        "sockets": 2,
                        "corrupted": False,
                        "implicits": [],
                        "mods": [
                            {
                                "index": 1,
                                "side": "prefix",
                                "tier": "T1",
                                "text_zh": "移動速度提高 35%",
                                "text_en": "35% increased Movement Speed",
                            },
                            {
                                "index": 2,
                                "side": "suffix",
                                "tier": "T6",
                                "text_zh": "+15 力量和敏捷",
                                "text_en": "+15 to Strength and Dexterity",
                            },
                        ],
                        "pob_item_text": "Rarity: RARE\nGale Tread\nOrnate Greaves",
                    }
                ),
                steps=[],
            )
        return SimpleNamespace(
            id="int_chat_img_1",
            output_text="建議使用左旋剝離預兆搭配剝離石，或以艾德拉血瓶替換後綴。",
            steps=[],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("google.genai.Client", return_value=fake_client):
        with TestClient(app) as client:
            home = client.get("/")
            assert 'id="btn-chat-image"' in home.text
            assert 'id="chat-image-preview"' in home.text
            assert 'id="btn-item-parse"' in home.text
            assert 'id="item-parsed-box"' in home.text

            r_chat = client.post(
                "/api/chat",
                json={"session_id": "img-chat-1", "message": "洗掉第 2 條怎麼做？", "image_data": fake_img, "provider": "gemini"},
            )
            assert r_chat.status_code == 200
            assert isinstance(captured_inputs[0], list)
            assert captured_inputs[0][1]["type"] == "image"
            assert captured_inputs[0][1]["mime_type"] == "image/png"
            assert captured_inputs[0][1]["data"] == "aGVsbG8="

            r_parse = client.post(
                "/api/tools/item-parse",
                json={"image_data": fake_img, "provider": "gemini"},
            )
            assert r_parse.status_code == 200
            body = r_parse.json()
            assert body["ok"] is True
            assert body["item"]["base_type_en"] == "Ornate Greaves"
            assert len(body["item"]["mods"]) == 2
            assert body["item"]["mods"][0]["side"] == "prefix"
            assert body["item"]["mods"][1]["side"] == "suffix"


def test_health_exposes_google_client_id_and_bookmark_ui(monkeypatch) -> None:
    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)

    with TestClient(app) as client:
        h1 = client.get("/api/health")
        assert h1.status_code == 200
        assert h1.json()["google_client_id"] == ""

        monkeypatch.setenv("GOOGLE_CLIENT_ID", "123456.apps.googleusercontent.com")
        h2 = client.get("/api/health")
        assert h2.status_code == 200
        assert h2.json()["google_client_id"] == "123456.apps.googleusercontent.com"

        home = client.get("/")
        assert home.status_code == 200
        for marker in (
            'id="btn-bm-import"',
            'id="btn-bm-export"',
            'id="btn-bm-gdrive-load"',
            'id="btn-bm-gdrive-save"',
            'id="bm-tree"',
            "https://www.googleapis.com/auth/drive.file",
        ):
            assert marker in home.text
        assert 'id="cfg-google-client-id"' not in home.text


def test_ps5_item_price_and_panel_ranking_endpoints(monkeypatch) -> None:
    import json

    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    fake_img = "data:image/png;base64,aGVsbG8="

    async def fake_invoke(profile, name, args):
        if name == "poe2_trade_link":
            return (
                json.dumps(
                    {
                        "trade_url": "https://pathofexile2.com/trade/search/poe2/Standard/abc123",
                        "sample_listings": [
                            {"price": 25, "currency": "exalted", "seller": "ExileA", "summary": "Unique ring"},
                            {"price": 40, "currency": "exalted", "seller": "ExileB", "summary": "Unique ring"},
                        ],
                    }
                ),
                False,
                12,
            )
        if name == "poe2_currency_price":
            item_name = str(args.get("item") or "").lower()
            if "divine" in item_name:
                return json.dumps({"exalted": 150, "divine": 1}), False, 10
            return json.dumps({"exalted": 2}), False, 10
        return json.dumps({}), False, 5

    vision_mode = {"cur": "ritual"}

    def fake_create(**kwargs):
        if vision_mode["cur"] == "well":
            return SimpleNamespace(
                id="int_well_1",
                output_text=json.dumps(
                    {
                        "panel_type": "well",
                        "summary_zh": "推薦選 #1 移速詞綴。",
                        "entries": [],
                        "options": [
                            {"index": 1, "side": "prefix", "tier_est": "T1", "text_zh": "35% 移速", "text_en": "35% increased Movement Speed", "rating": "S", "reason_zh": "頂級通用詞"},
                            {"index": 2, "side": "suffix", "tier_est": "T3", "text_zh": "+30% 火抗", "text_en": "+30% Fire Resistance", "rating": "B", "reason_zh": "補抗可用"},
                            {"index": 3, "side": "suffix", "tier_est": "T5", "text_zh": "+12 力量", "text_en": "+12 Strength", "rating": "C", "reason_zh": "數值偏低"},
                        ],
                    }
                ),
                steps=[],
            )
        return SimpleNamespace(
            id="int_ritual_1",
            output_text=json.dumps(
                {
                    "panel_type": "ritual",
                    "summary_zh": "建議優先延遲神聖石。",
                    "entries": [
                        {"name_zh": "富豪石", "name_en": "Regal Orb", "kind": "currency", "stack": 1, "tribute_cost": 400},
                        {"name_zh": "神聖石", "name_en": "Divine Orb", "kind": "currency", "stack": 1, "tribute_cost": 3200},
                    ],
                    "options": [],
                }
            ),
            steps=[],
        )

    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("agent_bridge._lookup_economy_quote", return_value=None):
        with patch("agent_bridge._run_advisor_price_check", return_value=None):
            with patch("agent_bridge.invoke_mcp_tool", side_effect=fake_invoke):
                with patch("google.genai.Client", return_value=fake_client):
                    with TestClient(app) as client:
                        home = client.get("/")
                        for marker in (
                            'id="btn-item-camera"',
                            'capture="environment"',
                            'id="btn-panel-camera"',
                            'id="panel-out"',
                        ):
                            assert marker in home.text

                        r_price = client.post(
                            "/api/tools/item-price",
                            json={
                                "item": {"name": "Astramentis", "base_type_en": "Stellar Amulet", "rarity": "Unique", "item_class": "Amulet"},
                                "league": "Standard",
                            },
                        )
                        assert r_price.status_code == 200
                        p_body = r_price.json()
                        assert p_body["ok"] is True
                        assert "abc123" in p_body["trade_url"]
                        assert len(p_body["sample_listings"]) == 2

                        vision_mode["cur"] = "ritual"
                        r_ritual = client.post(
                            "/api/tools/panel-price",
                            json={"image_data": fake_img, "mode": "ritual", "league": "Standard", "provider": "gemini"},
                        )
                        assert r_ritual.status_code == 200
                        rit_body = r_ritual.json()
                        assert rit_body["ok"] is True
                        assert rit_body["panel"]["entries"][0]["name_en"] == "Divine Orb"
                        assert rit_body["panel"]["entries"][1]["name_en"] == "Regal Orb"

                        vision_mode["cur"] = "well"
                        r_well = client.post(
                            "/api/tools/panel-price",
                            json={"image_data": fake_img, "mode": "well", "league": "Standard", "provider": "gemini"},
                        )
                        assert r_well.status_code == 200
                        well_body = r_well.json()
                        assert well_body["ok"] is True
                        assert len(well_body["panel"]["options"]) == 3
                        assert well_body["panel"]["options"][0]["rating"] == "S"


def test_item_price_check_uses_advisor_stat_filters_and_valuation(monkeypatch) -> None:
    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)

    clip = agent_bridge._build_poe2_clipboard_text(
        {
            "name": "Gale Tread",
            "base_type_en": "Ornate Greaves",
            "item_class": "Boots",
            "rarity": "Rare",
            "ilvl": 82,
            "corrupted": False,
            "mods": [
                {"index": 1, "text_en": "35% increased Movement Speed"},
                {"index": 2, "text_en": "+12 to Strength"},
            ],
        },
        selected_mods=[{"index": 1, "text_en": "35% increased Movement Speed"}],
    )
    assert "Ornate Greaves" in clip
    assert "35% increased Movement Speed" in clip
    assert "+12 to Strength" not in clip

    fake_advisor_res = {
        "recommended_exalted": 120.0,
        "estimated_divine": 0.8,
        "p25_exalted": 95.0,
        "median_exalted": 120.0,
        "total_matches": 14,
        "matched_filters": ["35% increased Movement Speed"],
        "dropped_filters": [],
        "relaxation_steps": 0,
        "craft_verdict": "賣出",
        "price_basis": "trade2:securable",
        "trade_url": "https://pathofexile2.com/trade/search/poe2/Standard/xyz789",
        "listings": [
            {"price": 90, "currency": "exalted", "price_exalted": 90.0, "seller": "Seller1", "name": "Boots1", "summary": "35% MS"}
        ],
    }
    with patch("agent_bridge._run_advisor_price_check", return_value=fake_advisor_res):
        with TestClient(app) as client:
            res = client.post(
                "/api/tools/item-price",
                json={
                    "item": {
                        "name": "Gale Tread",
                        "base_type_en": "Ornate Greaves",
                        "item_class": "Boots",
                        "rarity": "Rare",
                        "ilvl": 82,
                    },
                    "selected_mods": [{"index": 1, "text_en": "35% increased Movement Speed"}],
                    "tolerance": 0.85,
                    "league": "Standard",
                },
            )
            assert res.status_code == 200
            body = res.json()
            assert body["ok"] is True
            assert body["engine"] == "price_check_item"
            assert body["valuation"]["recommended_exalted"] == 120.0
            assert body["valuation"]["p25_exalted"] == 95.0
            assert body["valuation"]["matched_filters"] == ["35% increased Movement Speed"]
            assert "xyz789" in body["trade_url"]


def test_unique_item_uses_live_economy_price_without_ai_guessing(monkeypatch) -> None:
    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    fake_quote = {"name": "Ingenuity", "divine": 2.0, "exalted": 300.0, "chaos": 100.0, "source": "poe2scout"}

    with patch("agent_bridge._lookup_economy_quote", return_value=fake_quote):
        with patch("google.genai.Client") as m_client:
            with TestClient(app) as client:
                res = client.post(
                    "/api/tools/item-price",
                    json={
                        "item": {
                            "name": "精妙",
                            "name_en": "Ingenuity",
                            "base_type_en": "Utility Belt",
                            "item_class": "Belt",
                            "rarity": "Unique",
                        },
                        "league": "Standard",
                    },
                )
                assert res.status_code == 200
                body = res.json()
                assert body["ok"] is True
                assert body["engine"] == "economy_live"
                assert body["valuation"]["estimated_divine"] == 2.0
                assert body["valuation"]["recommended_exalted"] == 300.0
                assert "2 D" in body["summary_zh"]
                m_client.assert_not_called()


def test_rare_item_blocked_returns_mod_review_without_fake_price(monkeypatch) -> None:
    import json

    monkeypatch.delenv("APP_ACCESS_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    def fake_create(**kwargs):
        return SimpleNamespace(
            id="int_mod_rev_1",
            output_text=json.dumps(
                {
                    "tier_verdict": "過渡裝",
                    "sell_or_craft": "建議先揭露／再加工",
                    "reason_zh": "閃抗 39% 不錯，但還有一條未揭露褻瀆詞綴，建議先去靈魂之井揭露。",
                }
            ),
            steps=[],
        )

    blocked = {
        "error": "403 BrowserVerificationRequired",
        "trade_url": "https://pathofexile2.com/trade/search/poe2/Standard/blocked",
    }
    fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
    with patch("agent_bridge._run_advisor_price_check", return_value=blocked):
        with patch("google.genai.Client", return_value=fake_client):
            with TestClient(app) as client:
                res = client.post(
                    "/api/tools/item-price",
                    json={
                        "item": {
                            "name": "Mind Buckle",
                            "base_type_zh": "寬大腰帶",
                            "base_type_en": "Wide Belt",
                            "item_class": "Belt",
                            "rarity": "Rare",
                            "mods": [{"index": 1, "side": "suffix", "text_zh": "+39% 閃電抗性", "text_en": "+39% to Lightning Resistance"}],
                        },
                        "league": "Standard",
                        "provider": "gemini",
                    },
                )
                assert res.status_code == 200
                body = res.json()
                assert body["ok"] is True
                assert body["engine"] == "mod_review_only"
                assert "ai_estimate" not in body
                assert body["ai_review"]["tier_verdict"] == "過渡裝"
                assert body["trade_url"] == "https://pathofexile2.com/trade/search/poe2/Standard/blocked"
