from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from html import unescape
from typing import Any
from urllib.parse import quote, unquote, urlparse

import httpx

from poe2brain.config import (
    DEFAULT_LEAGUE,
    POE2_PATCH,
    GameRealm,
    get_game_realm,
    get_pob2_paths,
    normalize_league_name,
    set_game_realm,
)
try:
    from poe2brain.mcp import get_mcp_server
except ImportError:
    from poe2brain.mcp_server import get_mcp_server  # type: ignore[no-redef]

MAX_TOOL_ROUNDS = 8
MAX_TOOL_OUTPUT_CHARS = 24_000
MAX_SESSIONS = 50
MAX_OPENAI_HISTORY = 24
MCP_TOOL_TIMEOUT_SEC = 45.0
LLM_HTTP_TIMEOUT_MS = 45_000
DEFAULT_GEMINI_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)

_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_TOOL_LOCK = asyncio.Lock()
_TOOL_CACHE: dict[str, list[dict[str, Any]]] = {}
_OPENCC_T2S: Any = None
_OPENCC_INITIALIZED = False

_LOOKUP_RETRY_TOOLS = {
    "poe2_search_knowledge",
    "poe2_explain_mechanic",
    "poe2_inspect_gem",
    "poe2_inspect_base",
    "poe2_inspect_unique",
    "poe2_inspect_augment",
    "poe2_inspect_ascendancy",
}

_LOOKUP_TEXT_KEYS = ("query", "topic", "name", "base_name", "skill", "ascendancy")

# Supplement poe2brain's built-in ZH_TO_EN_ALIASES for no-API-key direct lookup
_EXTRA_ZH_TO_EN: tuple[tuple[str, str], ...] = tuple(
    sorted(
        {
            "辅助宝石": "Support Gems",
            "技能宝石": "Skill Gems",
            "精魂宝石": "Spirit Gems",
            "升华": "Ascendancy",
            "调谐法杖": "Attuned Wand",
            "上限": "cap",
            "机制": "mechanics",
            "做装": "crafting",
            "通货": "currency",
            "抗性": "resistance",
            "护盾": "Energy Shield",
            "能量护盾": "Energy Shield",
            "混沌免疫": "Chaos Inoculation",
            "异能魔力": "Eldritch Battery",
            "心灵升华": "Mind Over Matter",
        }.items(),
        key=lambda kv: len(kv[0]),
        reverse=True,
    )
)


def _normalize_direct_zh(text: str) -> str:
    simp = to_simplified(text)
    out = simp
    for zh, en in _EXTRA_ZH_TO_EN:
        if zh in out:
            out = out.replace(zh, f" {en} ")
    return " ".join(out.split())

SYSTEM_INSTRUCTION = f"""你是「PoE2Brain 繁中平板助手」，專門服務正在用平板查詢《流放之路 2》（Path of Exile 2, Patch {POE2_PATCH} / {DEFAULT_LEAGUE}）的玩家。

## 核心鐵律（絕對遵守）
1. **一律使用繁體中文回答**：內文說明、標題、結論、表格請全數使用繁體中文；專有名詞可在首次出現時附上官方英文原名（例如：`調諧法杖 (Attuned Wand)`、`能量護盾 (Energy Shield)`、`混沌免疫 (Chaos Inoculation)`）。
2. **嚴禁靠記憶編造 PoE2 {POE2_PATCH} 數值、機制或 BD 榜單**：絕對不可猜測格擋上限、做裝期望成本、詞綴權重、輔助寶石限制、引路石規則、PoB2 面板數字，或任何榜單／流派名稱。遇到任何機制、物品、做裝、BD 或計算問題，**必須先呼叫 `poe2_*` 工具取得真實結果再回答**；若 `poe2_ninja_search`／`poe2_meta_ladder` 回傳 0 筆資料，**嚴禁自行從記憶捏造 BD、技能或武器（尤其是 PoE1 的劍類流派）**，只能如實告知目前查無榜單資料並建議改選「開放中」的賽季。
3. **繁體中文查詢前請先翻譯為標準英文或簡體術語**：`poe2brain` 底層資料庫以英文與簡體為主，呼叫知識庫／做裝／BD 工具時請優先填入準確英文詞彙（不確定時先用 `poe2_search_knowledge` 或 `poe2_inspect_base` 確認英文原名），例如：
   - 調諧法杖 → `Attuned Wand`
   - 能量護盾 → `Energy Shield`
   - 格擋上限 / 偏斜 → `block cap` / `deflection`
   - 閃電法術技能等級 → `Lightning Spell Skills`
   - 法術傷害 → `Spell Damage`
4. **做裝期望成本與「自己做 vs 直接買」問題**：
   - 使用 `poe2_craft_plan` 精算期望成本（`expected_cost_exalted` / `expected_cost_divine`）、`p50_cost_exalted`、`p80_cost_exalted`、`p95_cost_exalted` 與推薦步驟（`policy_steps`）。系統會自動在回答下方繪製**做裝成本與成功率視覺圖表卡片**。
   - `poe2_craft_plan` 可直接傳入底材英文名（如 `base="Attuned Wand"`）與目標詞綴關鍵字陣列（如 `target=["Spell Damage", "Lightning Spell Skills"]`、`ilvl=82`、`buy_exalted=1200`）；若不確定名稱可先用 `poe2_search_knowledge`（或完整工具集下的 `poe2_inspect_base`）確認。
   - 針對半成品裝備下一步該點哪顆通貨或何時止損，可使用 `poe2_craft_next`；查詢目標詞綴的最佳物品等級（避免無用詞綴稀釋機率）可使用 `poe2_craft_sweetspot`（系統亦會自動繪製 ilvl 機率圖表）。
   - 若即時通貨匯率查詢在雲端環境受限，可補傳 `offline_prices=True` 重跑一次，並說明使用的是參考離線通貨價格；最後對比使用者提供的市集成品價格，給出明確結論與風險提示。
5. **PoB2 分享碼 / 角色 / `.build` 檔案匯入、雙 BD 比對與 `.build` 匯出**：
   - 工作台支援匯入其他玩家的 PoB2 分享碼、XML、GGG `.build` 檔案，以及 `pobb.in`、`poe.ninja`、`Maxroll`、`Mobalytics`、`poe2db.tw/pob`、`pob.codes`、`Pastebin`、`Rentry` 等連結。
   - 收到單一分享碼、`.build` 內容或連結時，先用 `poe2_pob_load` 載入槽位（若系統已無損預載至 `slot="main"` 則勿重複載入），再呼叫 `poe2_pob_audit`（預設可帶 `lang="zh"`）或 `poe2_pob_stats` / `poe2_pob_supports` 分析，並將結果翻成流暢的繁體中文。
   - **雙 BD 比對分析**：當使用者提供兩個角色連結、`.build` 檔或 PoB2 分享碼要求比對（例如比較自己的角色與其他玩家或忍者網 BD）時，系統會將第 1 個載入 `slot="main"`、第 2 個載入 `slot="ref"`；請直接呼叫 `poe2_pob_compare(slot_a="main", slot_b="ref", dewater=True, attribute=True, lang="zh-TW")`，以繁體中文整理去水後的 DPS／EHP 差距、歸因分析（裝備 vs 天賦 vs 寶石各貢獻多少）、關鍵裝備與天賦差異、洗點金幣費用，並給出優先改造順序。
   - **匯出 `.build` 檔案或分享連結**：當使用者要求匯出 PoE2 遊戲內 Build Planner 用的 `.build` 檔（或開荒里程碑 `.build` 包）時，請先確保角色已載入 `slot="main"`，再呼叫 `poe2_pob_export(slot="main", fmt="ggg_json")`（若要求分階段開荒包則用 `fmt="ggg_build_pack"`），並告知使用者可直接點擊訊息下方的「📥 下載 `.build` 檔」或產生 `pobb.in` / `poe2db` 連結按鈕。
6. **Trade2 即時市集與換裝查詢規範**：
   - 當使用者詢問指定預算與部位（例如「5E 買適合目前等級的十字弓」、「找 10D 以內提升」或裝備查價）時，請優先呼叫 `poe2_trade_link`（可搭配 `fetch_sample=5` 取得真實架上樣本與適當排序如 `dps_desc` / `price_asc`），或是搭配已載入的 PoB2 角色呼叫 `poe2_find_upgrades` / `poe2_plan_upgrades`。
   - 呼叫 `poe2_trade_link` 查泛用裝備類別（如十字弓、弓、法杖、長杖、胸甲、戒指等）時，**必須填在 `category`（例如 `category="weapon.crossbow"`），不可填在 `base_type`**（`base_type` 僅用於具體底材名如 `Engraved Crossbow`、`Attuned Wand`）；設定 `max_price` 時請一併指定 `price_currency`（如 `"exalted"` 或 `"divine"`）。
   - 回答市集查詢時，請列出真實抓到的樣本裝備名稱、價格、主要詞綴、即時買斷金幣費 (`gold_fee`)，並附上可點擊的官方 Trade2 搜尋連結 Markdown：`[開啟官方 Trade2 市集搜尋](<trade_url>)`（系統亦會在回答下方附上**已驗證無損的官方市集按鈕**）。
   - **賽季一致性**：呼叫任何包含 `league` 參數的市集、通貨匯率或升級工具（如 `poe2_trade_link`、`poe2_find_upgrades`、`poe2_plan_upgrades`、`poe2_currency_price`）時，務必使用使用者在首頁選擇的賽季（系統會在訊息前註明），除非使用者在提問文字中明確指定了其他賽季。
   - 若即時呼叫 GGG Trade2 API 偶發遇到 `BrowserVerificationRequired` 或 403/429 驗證限制，請如實告知使用者，並將工具產生的 `prefilled_url`（或 `trade_url`）整理成可點擊的 Markdown 超連結提供使用者自行點開查看。
7. **劇情任務物品、章節 Boss、NPC 與 `poe2db.tw` 網址查詢**：`poe2brain` 離線庫不含劇情章節與任務細節。遇到任務物品（例如 `鯊魚鰭` / `Shark Fin`）、章節支線 NPC、任務獎勵、怪物掉落出處，或使用者直接貼入 `poe2db.tw` / `poe2wiki.net` 連結，以及 `poe2_search_knowledge` 查無相關條目時，**必須呼叫 `poe2db_lookup`** 查詢繁中編年史與 PoE2 Wiki，再以繁體中文完整回答。
8. **裝備截圖解析與「洗掉指定詞條」打造建議**：
   - 當使用者上傳裝備截圖或提供解析出的詞綴清單，並詢問如何洗掉特定詞條（例如「洗掉第 1 條」或「保留某幾條、換掉某條」）時：
     1. 先確認並列出裝備的**中文與英文底材**、`ilvl`、稀有度、插槽／是否腐化，以及依序編號的**前綴 (Prefix) vs 後綴 (Suffix)** 與 T 階／詞綴等級高低。
     2. 判斷欲移除的詞條屬於**前綴或後綴**、是否為**全裝備詞綴等級最低**（只有最低等詞綴才適用 **`削減預兆 Omen of Whittling`** 精準剝離；否則需評估 **`左旋／右旋剝離預兆`** 賭機率、**`左旋／右旋死靈預兆` + 遠古肋骨/骨頭** 頂替、或 **`艾德拉血瓶` + 鮮血印記** 等 PoE2 1.0 合法手段）。
     3. **必須先呼叫 `poe2_craft_omens`** 與 **`poe2_craft_next` / `poe2_craft_odds` / `poe2_craft_plan`**（若即時行情失敗可補 `offline_prices=True`）核對真實 PoE2 1.0 預兆價格、詞綴權重與機率，**嚴禁推薦 PoE1 的重鑄石／工藝台或已移除的同質化預兆 (Homogenising Omen)**。
     4. 回覆請條列：**① 推薦操作步驟與預兆組合**、**② 成功率與誤傷保留詞的風險**、**③ 預估通貨成本**、**④ 止損建議（何時改買市集半成品或重做胚子）**。
"""

_ALLOWED_LOOKUP_HOSTS = frozenset(
    {"poe2db.tw", "www.poe2db.tw", "poe2wiki.net", "www.poe2wiki.net"}
)

POE2DB_LOOKUP_SPEC: dict[str, Any] = {
    "name": "poe2db_lookup",
    "description": (
        "Look up Path of Exile 2 campaign quests, quest items (任務物品), Act bosses, "
        "NPCs, quest rewards, or any poe2db.tw / poe2wiki.net page when poe2brain's "
        "offline DB does not cover it. Accepts query (Chinese or English) and/or url."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": (
                    "Search term in Traditional/Simplified Chinese or English "
                    "(e.g. '鯊魚鰭', 'Shark Fin', 'Tribal Medicine')."
                ),
            },
            "url": {
                "type": "string",
                "description": (
                    "Optional poe2db.tw or poe2wiki.net URL "
                    "(e.g. 'https://poe2db.tw/tw/Shark_Fin')."
                ),
            },
        },
        "required": [],
    },
}


def _clean_poe2db_html(html: str) -> tuple[str, str]:
    title_match = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    title = unescape(re.sub(r"\s+", " ", title_match.group(1))).strip() if title_match else ""

    main_match = re.search(r"<main\b[^>]*>(.*?)</main>", html, re.S | re.I)
    chunk = main_match.group(1) if main_match else html
    chunk = re.sub(r"<script.*?</script>|<style.*?</style>", " ", chunk, flags=re.S | re.I)
    text = unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", chunk))).strip()

    for marker in ("ES Spanish", "PT Português", "TH ภาษาไทย"):
        pos = text.find(marker)
        if 0 <= pos < 1200:
            text = text[pos + len(marker) :].strip()
            break
    end_pos = text.find("Edit Wikis Content is available")
    if end_pos > 0:
        text = text[:end_pos].strip()

    return title, text[:3500]


def _sync_poe2db_lookup(query: str = "", url: str = "") -> dict[str, Any]:
    q = (query or "").strip()
    u = (url or "").strip()
    if not q and not u:
        return {"ok": False, "error": "請提供 query 或 url。"}

    parsed_url = None
    if u:
        parsed_url = urlparse(u)
        if parsed_url.scheme not in ("http", "https") or (parsed_url.hostname or "").lower() not in _ALLOWED_LOOKUP_HOSTS:
            return {"ok": False, "error": "僅支援查詢 poe2db.tw 或 poe2wiki.net 網址。"}

    out: dict[str, Any] = {
        "ok": False,
        "query": q,
        "poe2db_url": None,
        "poe2db_title": "",
        "poe2db_excerpt": "",
        "english_name": "",
        "wiki_title": "",
        "wiki_url": None,
        "wiki_extract": "",
    }
    headers = {
        "User-Agent": "poe2brain-tablet/0.1 (personal helper)"
    }

    with httpx.Client(headers=headers, follow_redirects=True, timeout=12.0) as client:
        # 1. poe2db.tw lookup
        try:
            host = (parsed_url.hostname or "").lower() if parsed_url else ""
            resp = None
            if u and host in ("poe2db.tw", "www.poe2db.tw"):
                resp = client.get(u)
            elif q and not u:
                resp = client.get("https://poe2db.tw/tw/search", params={"q": q})

            if resp is not None and resp.status_code == 200:
                final_url = str(resp.url)
                title, excerpt = _clean_poe2db_html(resp.text)
                out["poe2db_url"] = final_url
                out["poe2db_title"] = title
                out["poe2db_excerpt"] = excerpt

                en_name = ""
                bt = re.search(r"BaseType\s+([A-Za-z][A-Za-z0-9' -]{1,60}?)(?:\s+BaseType|\s+Class|\s+Flags|$)", excerpt)
                if bt:
                    en_name = bt.group(1).strip()
                else:
                    slug = unquote(urlparse(final_url).path.rsplit("/", 1)[-1]).replace("_", " ").strip()
                    if slug and slug.lower() != "search" and re.fullmatch(r"[A-Za-z0-9' -]+", slug):
                        en_name = slug
                out["english_name"] = en_name
        except Exception as exc:
            out["poe2db_error"] = str(exc)

        # 2. poe2wiki.net MediaWiki API lookup (for quest walkthroughs, NPCs, rewards)
        try:
            wiki_term = out["english_name"]
            if not wiki_term and u and (parsed_url.hostname or "").lower() in ("poe2wiki.net", "www.poe2wiki.net"):
                wiki_term = unquote(parsed_url.path.rsplit("/", 1)[-1]).replace("_", " ").strip()
            if not wiki_term and q and re.fullmatch(r"[A-Za-z0-9' _-]+", q):
                wiki_term = q

            if wiki_term:
                sr = client.get(
                    "https://www.poe2wiki.net/w/api.php",
                    params={
                        "action": "query",
                        "list": "search",
                        "srsearch": wiki_term,
                        "format": "json",
                        "srlimit": 3,
                    },
                )
                if sr.status_code == 200:
                    hits = sr.json().get("query", {}).get("search", [])
                    if hits:
                        wiki_title = str(hits[0]["title"])
                        ex = client.get(
                            "https://www.poe2wiki.net/w/api.php",
                            params={
                                "action": "query",
                                "prop": "extracts",
                                "explaintext": 1,
                                "titles": wiki_title,
                                "format": "json",
                            },
                        )
                        if ex.status_code == 200:
                            pages = ex.json().get("query", {}).get("pages", {})
                            page_obj = next(iter(pages.values()), {})
                            extract = str(page_obj.get("extract") or "").strip()
                            out["wiki_title"] = wiki_title
                            out["wiki_url"] = f"https://www.poe2wiki.net/wiki/{wiki_title.replace(' ', '_')}"
                            out["wiki_extract"] = extract[:5000]
        except Exception as exc:
            out["wiki_error"] = str(exc)

    out["ok"] = bool(out["poe2db_excerpt"] or out["wiki_extract"])
    return out


async def _run_poe2db_lookup(query: str = "", url: str = "") -> dict[str, Any]:
    return await asyncio.to_thread(_sync_poe2db_lookup, query, url)


class MissingApiKeyError(ValueError):
    """Raised when no LLM API key is configured in Secrets or request."""


class BoundedSessionStore:
    """In-memory LRU session store bounded by session count."""

    def __init__(self, max_sessions: int = MAX_SESSIONS) -> None:
        self._max = max_sessions
        self._data: OrderedDict[str, dict[str, Any]] = OrderedDict()

    def get(self, session_id: str) -> dict[str, Any]:
        if session_id in self._data:
            self._data.move_to_end(session_id)
            return self._data[session_id]
        entry: dict[str, Any] = {"gemini_id": None, "openai_messages": []}
        self._data[session_id] = entry
        if len(self._data) > self._max:
            self._data.popitem(last=False)
        return entry

    def delete(self, session_id: str) -> None:
        self._data.pop(session_id, None)


_SESSIONS = BoundedSessionStore()


def to_simplified(text: str) -> str:
    """Convert Traditional Chinese text to Simplified Chinese using OpenCC."""
    global _OPENCC_T2S, _OPENCC_INITIALIZED
    if not text or not _CJK_RE.search(text):
        return text
    if not _OPENCC_INITIALIZED:
        _OPENCC_INITIALIZED = True
        try:
            from opencc import OpenCC

            _OPENCC_T2S = OpenCC("t2s")
        except Exception:
            _OPENCC_T2S = None
    if _OPENCC_T2S is None:
        return text
    try:
        return str(_OPENCC_T2S.convert(text))
    except Exception:
        return text


def ensure_default_realm(preferred: str | None = None) -> str:
    """Ensure poe2brain has a saved game realm so tools never block on init."""
    target = (preferred or os.environ.get("POE2BRAIN_REALM") or "international").strip().lower()
    if target not in (GameRealm.INTERNATIONAL.value, GameRealm.CN.value):
        target = GameRealm.INTERNATIONAL.value
    current = get_game_realm()
    if current is None or (preferred is not None and current.value != target):
        set_game_realm(GameRealm(target))
        return target
    return current.value


def _sanitize_schema(
    node: Any,
    defs: dict[str, Any] | None = None,
    seen_refs: frozenset[str] = frozenset(),
) -> Any:
    """Recursively flatten $ref/anyOf and strip unsupported JSON Schema keys."""
    if not isinstance(node, dict):
        return node

    if defs is None:
        root_defs = {}
        for key in ("$defs", "definitions"):
            if isinstance(node.get(key), dict):
                root_defs.update(node[key])
        defs = root_defs

    if "$ref" in node and isinstance(node["$ref"], str):
        ref_name = node["$ref"].rsplit("/", 1)[-1]
        if ref_name in defs and ref_name not in seen_refs:
            resolved = dict(defs[ref_name])
            for k, v in node.items():
                if k != "$ref" and k not in resolved:
                    resolved[k] = v
            return _sanitize_schema(resolved, defs, seen_refs | {ref_name})
        return {"type": "string", "description": node.get("description", ref_name)}

    if "anyOf" in node and isinstance(node["anyOf"], list):
        non_null = [
            branch
            for branch in node["anyOf"]
            if not (isinstance(branch, dict) and branch.get("type") == "null")
        ]
        if non_null:
            chosen = dict(non_null[0]) if isinstance(non_null[0], dict) else {"type": "string"}
            for meta_key in ("description", "enum"):
                if meta_key in node and meta_key not in chosen:
                    chosen[meta_key] = node[meta_key]
            return _sanitize_schema(chosen, defs, seen_refs)
        return {"type": "string"}

    out: dict[str, Any] = {}
    strip_keys = {"$defs", "definitions", "$schema", "title", "additionalProperties"}
    for key, val in node.items():
        if key in strip_keys:
            continue
        if key == "properties" and isinstance(val, dict):
            out["properties"] = {
                prop_name: _sanitize_schema(prop_schema, defs, seen_refs)
                for prop_name, prop_schema in val.items()
            }
        elif key == "items":
            out["items"] = _sanitize_schema(val, defs, seen_refs)
        elif key in ("allOf", "oneOf") and isinstance(val, list) and val:
            merged = _sanitize_schema(val[0], defs, seen_refs)
            if isinstance(merged, dict):
                for mk, mv in merged.items():
                    out.setdefault(mk, mv)
        else:
            out[key] = val

    if "type" not in out:
        if "properties" in out:
            out["type"] = "object"
        elif "items" in out:
            out["type"] = "array"
        else:
            out["type"] = "string"

    return out


_CORE_EXTRA_TOOLS: tuple[str, ...] = (
    "poe2_explain_mechanic",
    "poe2_inspect_base",
    "poe2_regex",
    "poe2_pob_load",
    "poe2_pob_stats",
    "poe2_pob_supports",
    "poe2_pob_what_if",
    "poe2_pob_fix_gaps",
    "poe2_pob_suggest_nodes",
    "poe2_pob_compare",
    "poe2_pob_export",
    "poe2_currency_price",
    "poe2_find_upgrades",
    "poe2_plan_upgrades",
    "poe2_craft_plan",
    "poe2_craft_next",
    "poe2_craft_sweetspot",
    "poe2_craft_omens",
    "poe2_craft_odds",
    "poe2_parse_item",
    "poe2_ninja_character",
)


def _normalize_tool_parameters(raw_schema: dict[str, Any] | None) -> dict[str, Any]:
    cleaned = _sanitize_schema(raw_schema or {})
    if not isinstance(cleaned, dict):
        return {"type": "object", "properties": {}}
    cleaned["type"] = "object"
    if not isinstance(cleaned.get("properties"), dict):
        cleaned["properties"] = {}
    return cleaned


async def get_tool_specs(profile: str = "core") -> list[dict[str, Any]]:
    """Discover and cache sanitized tool specifications from FastMCP."""
    prof = "full" if str(profile).strip().lower() == "full" else "core"
    if prof in _TOOL_CACHE:
        return _TOOL_CACHE[prof]

    server = get_mcp_server(profile=prof)
    tools = await server.list_tools()
    specs: list[dict[str, Any]] = []
    for tool in tools:
        schema = getattr(tool, "inputSchema", None) or {}
        specs.append(
            {
                "name": str(tool.name),
                "description": (getattr(tool, "description", None) or "").strip()
                or f"Execute {tool.name}",
                "parameters": _normalize_tool_parameters(schema),
            }
        )
    if not any(s["name"] == POE2DB_LOOKUP_SPEC["name"] for s in specs):
        specs.append(dict(POE2DB_LOOKUP_SPEC))

    if prof == "core":
        existing_names = {s["name"] for s in specs}
        missing_extras = [n for n in _CORE_EXTRA_TOOLS if n not in existing_names]
        if missing_extras:
            full_server = get_mcp_server(profile="full")
            full_tools = await full_server.list_tools()
            for tool in full_tools:
                t_name = str(tool.name)
                if t_name in missing_extras:
                    schema = getattr(tool, "inputSchema", None) or {}
                    specs.append(
                        {
                            "name": t_name,
                            "description": (getattr(tool, "description", None) or "").strip()
                            or f"Execute {t_name}",
                            "parameters": _normalize_tool_parameters(schema),
                        }
                    )

    _TOOL_CACHE[prof] = specs
    return specs


def to_gemini_tools(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": s["name"],
            "description": s["description"],
            "parameters": s["parameters"],
        }
        for s in specs
    ]


def to_openai_tools(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": s["name"],
                "description": s["description"],
                "parameters": s["parameters"],
            },
        }
        for s in specs
    ]


def _extract_mcp_payload(raw_result: Any) -> str:
    """Handle both Sequence[ContentBlock] and (Sequence[ContentBlock], dict) return shapes."""
    blocks = raw_result
    structured: Any = None
    if isinstance(raw_result, tuple) and len(raw_result) == 2:
        blocks, structured = raw_result

    texts: list[str] = []
    if isinstance(blocks, (list, tuple)):
        for item in blocks:
            txt = getattr(item, "text", None)
            if txt is not None:
                texts.append(str(txt))
            elif isinstance(item, dict) and "text" in item:
                texts.append(str(item["text"]))
            else:
                texts.append(str(item))
    elif blocks is not None:
        texts.append(str(blocks))

    if texts:
        joined = "\n".join(t for t in texts if t)
        if joined:
            return joined
    if structured is not None:
        return json.dumps(structured, ensure_ascii=False)
    return "{}"


def _looks_empty_lookup(payload: str) -> bool:
    s = payload.strip()
    if s in ("", "[]", "{}", "null"):
        return True
    try:
        parsed = json.loads(s)
    except Exception:
        return False
    if isinstance(parsed, list):
        return len(parsed) == 0
    if isinstance(parsed, dict):
        if parsed.get("found") is False:
            return True
        if "facts" in parsed and "keywords" in parsed:
            return not parsed.get("facts") and not parsed.get("keywords")
        if "result" in parsed and isinstance(parsed["result"], list):
            return len(parsed["result"]) == 0
        if "items" in parsed and isinstance(parsed["items"], list):
            return len(parsed["items"]) == 0
    return False


def _has_cjk_text_arg(arguments: dict[str, Any]) -> bool:
    for key in _LOOKUP_TEXT_KEYS:
        val = arguments.get(key)
        if isinstance(val, str) and _CJK_RE.search(val):
            return True
    return False


def _simplify_lookup_args(arguments: dict[str, Any]) -> dict[str, Any]:
    updated = dict(arguments)
    for key in _LOOKUP_TEXT_KEYS:
        val = updated.get(key)
        if isinstance(val, str) and _CJK_RE.search(val):
            updated[key] = to_simplified(val)
    return updated


_GGG_SLOT_TO_INVENTORY_KEY: dict[str, tuple[str, int]] = {
    "Weapon 1": ("Weapon1", 0),
    "Weapon 2": ("Offhand1", 0),
    "Helmet": ("Helm1", 0),
    "Body Armour": ("BodyArmour1", 0),
    "Amulet": ("Amulet1", 0),
    "Ring 1": ("Ring1", 0),
    "Ring 2": ("Ring2", 0),
    "Ring 3": ("Ring3", 0),
    "Gloves": ("Gloves1", 0),
    "Boots": ("Boots1", 0),
    "Belt": ("Belt1", 0),
    "Trinket": ("Trinket1", 0),
    "Flask 1": ("Flask1", 0),
    "Flask 2": ("Flask1", 1),
    "Charm 1": ("Flask1", 2),
    "Charm 2": ("Flask1", 3),
    "Charm 3": ("Flask1", 4),
    "Charm 4": ("Flask1", 5),
    "Charm 5": ("Flask1", 6),
    "Charm 6": ("Flask1", 7),
    "Weapon 1 Swap": ("Weapon2", 0),
    "Weapon 2 Swap": ("Offhand2", 0),
    "Weapon 1 Set 3": ("Weapon3", 0),
    "Weapon 2 Set 3": ("Offhand3", 0),
}

_PLANNER_EQUIP_ERR_RE = re.compile(
    r"Planner item '([^']+)' cannot be equipped in ([A-Za-z0-9 ]+?)(?:[\"'\n\r.,;]|$)"
)


def _extract_planner_equip_conflict(text: str) -> tuple[str, str] | None:
    parsed = _safe_json_loads(text)
    target = (
        str(parsed.get("error") or "")
        if isinstance(parsed, dict) and parsed.get("error")
        else text
    )
    m = _PLANNER_EQUIP_ERR_RE.search(target)
    if not m:
        return None
    item_name = m.group(1).strip()
    slot_name = m.group(2).strip()
    if not item_name or not slot_name:
        return None
    return item_name, slot_name


def _strip_ggg_planner_slot(source_json: str, slot_name: str) -> tuple[str, list[str]] | None:
    inv_key = _GGG_SLOT_TO_INVENTORY_KEY.get(slot_name.strip())
    if inv_key is None:
        return None
    doc = _safe_json_loads(source_json)
    if not isinstance(doc, dict):
        return None
    target_id, target_x = inv_key
    removed_notes: list[str] = []
    removed_any = False
    for field in ("inventory_slots", "items"):
        entries = doc.get(field)
        if not isinstance(entries, list):
            continue
        kept: list[Any] = []
        for entry in entries:
            if isinstance(entry, dict):
                ent_id = str(entry.get("inventory_id") or "").strip()
                try:
                    ent_x = int(entry.get("slot_x") or 0)
                except (TypeError, ValueError):
                    ent_x = 0
                if ent_id == target_id and ent_x == target_x:
                    removed_any = True
                    note = str(entry.get("additional_text") or "").strip()
                    if note:
                        removed_notes.append(note[:160])
                    continue
            kept.append(entry)
        doc[field] = kept
    if not removed_any:
        return None
    return json.dumps(doc, ensure_ascii=False), removed_notes


_GGG_ASCENDANCY_INTERNAL_MAP: dict[str, str] = {
    "ranger1": "Deadeye",
    "ranger3": "Pathfinder",
    "huntress1": "Amazon",
    "huntress2": "Spirit Walker",
    "huntress3": "Ritualist",
    "warrior1": "Titan",
    "warrior2": "Warbringer",
    "warrior3": "Smith of Kitava",
    "mercenary1": "Tactician",
    "mercenary2": "Witchhunter",
    "mercenary3": "Gemling Legionnaire",
    "druid1": "Oracle",
    "druid2": "Shaman",
    "witch1": "Infernalist",
    "witch2": "Blood Mage",
    "witch3": "Lich",
    "witch3b": "Abyssal Lich",
    "sorceress1": "Stormweaver",
    "sorceress2": "Chronomancer",
    "sorceress3": "Disciple of Varashta",
    "monk1": "Martial Artist",
    "monk2": "Invoker",
    "monk3": "Acolyte of Chayula",
    "duelist1": "Master at Arms",
    "duelist2": "Knight",
    "shadow1": "Assassin",
    "shadow2": "Infiltrator",
}

_NUMBERED_MOD_PREFIX_RE = re.compile(r"^\s*\d+\.\s+")


def _clean_planner_item_note(note: str) -> str:
    text = (note or "").strip()
    if not text:
        return ""
    if re.match(r"^\s*Rarity:\s*[A-Za-z]+", text) or "\nRarity:" in text:
        return note
    raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not raw_lines:
        return ""
    cleaned_lines = [raw_lines[0]]
    for ln in raw_lines[1:]:
        cleaned_lines.append(_NUMBERED_MOD_PREFIX_RE.sub("", ln).strip())
    return "\n".join(ln for ln in cleaned_lines if ln)


def _format_unique_item_for_pob(unique_data: dict[str, Any]) -> str | None:
    name = str(unique_data.get("name") or "").strip()
    base_type = str(unique_data.get("base_type") or "").strip()
    if not name or not base_type:
        return None
    implicits = [str(m).strip() for m in (unique_data.get("implicits") or []) if str(m).strip()]
    explicits = [str(m).strip() for m in (unique_data.get("explicits") or []) if str(m).strip()]
    lines = ["Rarity: UNIQUE", name, base_type, f"Implicits: {len(implicits)}"]
    lines.extend(implicits)
    lines.extend(explicits)
    return "\n".join(lines)


def _dedupe_ggg_passives(passives: list[Any]) -> list[dict[str, Any]]:
    order: list[str] = []
    meta_by_id: dict[str, dict[str, Any]] = {}
    in_base: set[str] = set()
    in_ws: dict[str, set[int]] = {}

    for p in passives:
        if isinstance(p, dict):
            pid = str(p.get("id") or p.get("node_id") or p.get("nodeId") or "").strip()
            raw_ws = p.get("weapon_set")
            extra = {
                k: p[k]
                for k in (
                    "variant_effect_id",
                    "effect_id",
                    "effectId",
                    "variantEffectId",
                    "effect",
                    "additional_text",
                )
                if p.get(k) not in (None, "")
            }
        elif isinstance(p, str):
            pid = p.strip()
            raw_ws = None
            extra = {}
        else:
            continue

        if not pid:
            continue

        if pid not in meta_by_id:
            order.append(pid)
            meta_by_id[pid] = {"id": pid}
        for k, v in extra.items():
            meta_by_id[pid].setdefault(k, v)

        if pid.lower().startswith("ascendancy"):
            in_base.add(pid)
            continue

        try:
            ws = int(raw_ws) if raw_ws is not None else 0
        except (TypeError, ValueError):
            ws = 0

        if ws in (1, 2, 3):
            in_ws.setdefault(pid, set()).add(ws)
        else:
            # Base trunk nodes appear before weapon-set allocations and must stay base even if
            # duplicated later under weapon_set; trailing attribute dumps after ascendancy
            # have no weapon_set and must NOT overwrite exclusive weapon-set nodes.
            if pid not in in_ws:
                in_base.add(pid)

    out: list[dict[str, Any]] = []
    for pid in order:
        entry = dict(meta_by_id[pid])
        ws_set = in_ws.get(pid)
        if pid not in in_base and ws_set and len(ws_set) == 1:
            entry["weapon_set"] = next(iter(ws_set))
        out.append(entry)
    return out


def _infer_ggg_build_level(doc: dict[str, Any]) -> int | None:
    raw_lvl = doc.get("level")
    if isinstance(raw_lvl, int) and not isinstance(raw_lvl, bool) and 1 <= raw_lvl <= 100:
        return raw_lvl

    max_req = 0
    for field in ("inventory_slots", "items"):
        for entry in doc.get(field) or []:
            if not isinstance(entry, dict):
                continue
            interval = entry.get("level_interval")
            if isinstance(interval, list) and interval:
                try:
                    max_req = max(max_req, int(interval[0]))
                except (TypeError, ValueError):
                    pass

    for sk in doc.get("skills") or []:
        if not isinstance(sk, dict):
            continue
        interval = sk.get("level_interval")
        if isinstance(interval, list) and interval:
            try:
                max_req = max(max_req, int(interval[0]))
            except (TypeError, ValueError):
                pass
        for sup in sk.get("support_skills") or sk.get("supports") or []:
            if isinstance(sup, dict):
                s_int = sup.get("level_interval")
                if isinstance(s_int, list) and s_int:
                    try:
                        max_req = max(max_req, int(s_int[0]))
                    except (TypeError, ValueError):
                        pass

    base_ids: set[str] = set()
    ws_counts: dict[int, set[str]] = {}
    for p in doc.get("passives") or []:
        if isinstance(p, dict):
            pid = str(p.get("id") or p.get("node_id") or p.get("nodeId") or "").strip()
            raw_ws = p.get("weapon_set")
        elif isinstance(p, str):
            pid = p.strip()
            raw_ws = None
        else:
            continue
        if not pid or pid.lower().startswith("ascendancy"):
            continue
        try:
            ws = int(raw_ws) if raw_ws is not None else 0
        except (TypeError, ValueError):
            ws = 0
        if ws in (1, 2, 3):
            ws_counts.setdefault(ws, set()).add(pid)
        elif not any(pid in s for s in ws_counts.values()):
            base_ids.add(pid)

    total_points = len(base_ids) + max((len(s - base_ids) for s in ws_counts.values()), default=0)
    passive_est = max(0, total_points - 23) if total_points else 0
    inferred = max(max_req, passive_est)
    if inferred < 2:
        return None
    return min(100, inferred)


async def _preprocess_ggg_build_source(source: str) -> tuple[str, int | None]:
    stripped = source.lstrip()
    if not stripped.startswith("{"):
        return source, None
    doc = _safe_json_loads(source)
    if not isinstance(doc, dict):
        return source, None

    changed = False
    raw_asc = str(doc.get("ascendancy") or "").strip()
    mapped_asc = _GGG_ASCENDANCY_INTERNAL_MAP.get(raw_asc.lower())
    if mapped_asc and mapped_asc != raw_asc:
        doc["ascendancy"] = mapped_asc
        changed = True

    unique_cache: dict[str, str | None] = {}
    for field in ("inventory_slots", "items"):
        entries = doc.get(field)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("inventory_id") or "").strip() == "Charm1":
                try:
                    sx = int(entry.get("slot_x") or 0)
                except (TypeError, ValueError):
                    sx = 0
                entry["inventory_id"] = "Flask1"
                entry["slot_x"] = sx + 2
                changed = True

            raw_note = entry.get("additional_text")
            if isinstance(raw_note, str) and raw_note.strip():
                cleaned_note = _clean_planner_item_note(raw_note)
                if cleaned_note and cleaned_note != raw_note:
                    entry["additional_text"] = cleaned_note
                    changed = True

            unique_name = str(entry.get("unique_name") or "").strip()
            has_note = isinstance(entry.get("additional_text"), str) and bool(
                entry["additional_text"].strip()
            )
            if unique_name and not has_note:
                if unique_name not in unique_cache:
                    formatted: str | None = None
                    try:
                        u_raw, u_err, _ = await invoke_mcp_tool(
                            "full", "poe2_inspect_unique", {"name": unique_name}
                        )
                        u_data = _safe_json_loads(u_raw)
                        if (
                            not u_err
                            and isinstance(u_data, dict)
                            and u_data.get("found") is not False
                            and not u_data.get("error")
                        ):
                            formatted = _format_unique_item_for_pob(u_data)
                    except Exception:
                        formatted = None
                    unique_cache[unique_name] = formatted
                hydrated = unique_cache[unique_name]
                if hydrated:
                    entry["additional_text"] = hydrated
                    changed = True

    if isinstance(doc.get("passives"), list) and doc["passives"]:
        deduped_passives = _dedupe_ggg_passives(doc["passives"])
        if deduped_passives != doc["passives"]:
            doc["passives"] = deduped_passives
            changed = True

    inferred_level = _infer_ggg_build_level(doc)
    out_source = json.dumps(doc, ensure_ascii=False) if changed else source
    return out_source, inferred_level


async def invoke_mcp_tool(
    profile: str,
    name: str,
    arguments: dict[str, Any] | None,
) -> tuple[str, bool, int]:
    """Execute a poe2brain MCP tool safely in-process with T2S fallback retry."""
    ensure_default_realm()
    prof = "full" if str(profile).strip().lower() == "full" else "core"
    args = dict(arguments or {})
    start = time.perf_counter()

    if name == "poe2db_lookup":
        try:
            res = await _run_poe2db_lookup(
                query=str(args.get("query") or ""),
                url=str(args.get("url") or ""),
            )
            text = json.dumps(res, ensure_ascii=False)
            if len(text) > MAX_TOOL_OUTPUT_CHARS:
                text = (
                    text[:MAX_TOOL_OUTPUT_CHARS]
                    + f"\n... [truncated {len(text) - MAX_TOOL_OUTPUT_CHARS} chars]"
                )
            return text, not bool(res.get("ok")), int((time.perf_counter() - start) * 1000)
        except Exception as exc:
            err_json = json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
            return err_json, True, int((time.perf_counter() - start) * 1000)

    if name == "poe2_pob_load" and isinstance(args.get("source"), str):
        args["source"] = await _resolve_pob_source(args["source"])
        if args["source"].lstrip().startswith("{"):
            normalized_src, inferred_level = await _preprocess_ggg_build_source(args["source"])
            args["source"] = normalized_src
            if args.get("level") is None and inferred_level is not None:
                args["level"] = inferred_level

    async with _TOOL_LOCK:
        try:
            exec_prof = "core" if name == "poe2_module" else "full"
            server = get_mcp_server(profile=exec_prof)
            try:
                raw = await asyncio.wait_for(
                    server.call_tool(name, args),
                    timeout=MCP_TOOL_TIMEOUT_SEC,
                )
            except Exception as first_exc:
                if "Unknown tool" in str(first_exc):
                    alt_prof = "core" if exec_prof == "full" else "full"
                    server = get_mcp_server(profile=alt_prof)
                    raw = await asyncio.wait_for(
                        server.call_tool(name, args),
                        timeout=MCP_TOOL_TIMEOUT_SEC,
                    )
                else:
                    raise
            text = _extract_mcp_payload(raw)

            if (
                name == "poe2_pob_load"
                and isinstance(args.get("source"), str)
                and args["source"].lstrip().startswith("{")
            ):
                current_source = args["source"]
                skipped_items: list[dict[str, Any]] = []
                for _ in range(6):
                    conflict = _extract_planner_equip_conflict(text)
                    if not conflict:
                        break
                    item_name, slot_name = conflict
                    stripped = _strip_ggg_planner_slot(current_source, slot_name)
                    if stripped is None:
                        break
                    current_source, removed_notes = stripped
                    skipped_items.append(
                        {
                            "slot": slot_name,
                            "item": item_name,
                            "note_preview": removed_notes[0] if removed_notes else "",
                        }
                    )
                    retry_args = dict(args)
                    retry_args["source"] = current_source
                    raw_retry_slot = await asyncio.wait_for(
                        server.call_tool(name, retry_args),
                        timeout=MCP_TOOL_TIMEOUT_SEC,
                    )
                    text = _extract_mcp_payload(raw_retry_slot)
                if skipped_items:
                    parsed_ok = _safe_json_loads(text)
                    if (
                        isinstance(parsed_ok, dict)
                        and not parsed_ok.get("error")
                        and parsed_ok.get("ok") is not False
                    ):
                        parsed_ok["skipped_planner_items"] = skipped_items
                        text = json.dumps(parsed_ok, ensure_ascii=False)

            if name in _LOOKUP_RETRY_TOOLS and _has_cjk_text_arg(args) and _looks_empty_lookup(text):
                simp_args = _simplify_lookup_args(args)
                if simp_args != args:
                    raw_retry = await asyncio.wait_for(
                        server.call_tool(name, simp_args),
                        timeout=MCP_TOOL_TIMEOUT_SEC,
                    )
                    text_retry = _extract_mcp_payload(raw_retry)
                    if not _looks_empty_lookup(text_retry):
                        text = text_retry

            if len(text) > MAX_TOOL_OUTPUT_CHARS:
                text = (
                    text[:MAX_TOOL_OUTPUT_CHARS]
                    + f"\n... [truncated {len(text) - MAX_TOOL_OUTPUT_CHARS} chars]"
                )
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            return text, False, elapsed_ms
        except asyncio.TimeoutError:
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            err_json = json.dumps(
                {
                    "error": f"工具 {name} 執行逾時（超過 {int(MCP_TOOL_TIMEOUT_SEC)} 秒），外部網站可能暫時無回應，請稍後再試。"
                },
                ensure_ascii=False,
            )
            return err_json, True, elapsed_ms
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - start) * 1000)
            err_json = json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
            return err_json, True, elapsed_ms


@dataclass(frozen=True)
class ProviderConfig:
    gemini_configured: bool
    gemini_default_model: str
    openai_configured: bool
    openai_default_model: str
    openai_base_url_set: bool
    default_provider: str | None


def get_provider_status() -> ProviderConfig:
    gemini_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    openai_key = (os.environ.get("OPENAI_API_KEY") or "").strip()
    openai_base = (os.environ.get("OPENAI_BASE_URL") or "").strip()

    gemini_model = (os.environ.get("GEMINI_MODEL") or "gemini-3.8-flash").strip()
    default_oai = "deepseek-chat" if "deepseek" in openai_base.lower() else "gpt-4o-mini"
    openai_model = (os.environ.get("OPENAI_MODEL") or default_oai).strip()

    pref = (os.environ.get("LLM_PROVIDER") or "").strip().lower()
    default_provider: str | None = None
    if pref == "gemini" and gemini_key:
        default_provider = "gemini"
    elif pref == "openai" and openai_key:
        default_provider = "openai"
    elif gemini_key:
        default_provider = "gemini"
    elif openai_key:
        default_provider = "openai"

    return ProviderConfig(
        gemini_configured=bool(gemini_key),
        gemini_default_model=gemini_model,
        openai_configured=bool(openai_key),
        openai_default_model=openai_model,
        openai_base_url_set=bool(openai_base),
        default_provider=default_provider,
    )


def _resolve_provider_and_creds(
    provider: str | None,
    model: str | None,
    api_key: str | None,
    base_url: str | None,
) -> tuple[str, str, str, str | None]:
    status = get_provider_status()
    req_prov = (provider or "").strip().lower()
    req_key = (api_key or "").strip()
    req_base = (base_url or "").strip() or None

    env_gemini = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    env_openai = (os.environ.get("OPENAI_API_KEY") or "").strip()
    env_openai_base = (os.environ.get("OPENAI_BASE_URL") or "").strip() or None

    chosen = req_prov if req_prov in ("gemini", "openai") else (status.default_provider or "")
    if not chosen:
        if req_key:
            chosen = "openai" if req_base else "gemini"
        else:
            raise MissingApiKeyError(
                "尚未設定任何 LLM API Key。請到 Hugging Face Space 的 Settings → Variables and secrets "
                "新增 GEMINI_API_KEY（或 OPENAI_API_KEY），或在右上角設定暫時貼上金鑰；"
                "也可以直接切換到「免 API Key 工具箱」查詢。"
            )

    if chosen == "gemini":
        resolved_key = req_key or env_gemini
        if not resolved_key:
            raise MissingApiKeyError(
                "已選擇 Gemini，但尚未設定 GEMINI_API_KEY。請在 Space Secrets 設定或改用暫時金鑰。"
            )
        resolved_model = (model or "").strip() or status.gemini_default_model
        return "gemini", resolved_key, resolved_model, None

    resolved_key = req_key or env_openai
    if not resolved_key:
        raise MissingApiKeyError(
            "已選擇 OpenAI 相容介面，但尚未設定 OPENAI_API_KEY。請在 Space Secrets 設定或改用暫時金鑰。"
        )
    resolved_base = req_base or env_openai_base
    resolved_model = (model or "").strip() or status.openai_default_model
    return "openai", resolved_key, resolved_model, resolved_base


def _extract_gemini_text(interaction: Any) -> str:
    txt = getattr(interaction, "output_text", None)
    if isinstance(txt, str) and txt.strip():
        return txt.strip()
    parts: list[str] = []
    for step in getattr(interaction, "steps", None) or []:
        if getattr(step, "type", None) == "model_output":
            for item in getattr(step, "content", None) or []:
                if getattr(item, "type", None) == "text" and getattr(item, "text", None):
                    parts.append(str(item.text))
    return "\n".join(parts).strip() or "（模型未回傳文字內容，請重試或換一個問法。）"


def _is_transient_gemini_error(exc: Exception) -> bool:
    code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if code in (429, 502, 503, 504):
        return True
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in (
            "503",
            "429",
            "service unavailable",
            "unavailable",
            "resource_exhausted",
            "overloaded",
            "too many requests",
            "timeout",
            "timed out",
            "readtimeout",
        )
    )


def _gemini_candidate_models(primary: str) -> list[str]:
    raw_env = (os.environ.get("GEMINI_FALLBACK_MODELS") or "").strip()
    extras = (
        tuple(m.strip() for m in raw_env.split(",") if m.strip())
        if raw_env
        else DEFAULT_GEMINI_FALLBACK_MODELS
    )
    candidates: list[str] = []
    for name in (primary, *extras):
        if name and name not in candidates:
            candidates.append(name)
    return candidates


_EXPLICIT_LEAGUE_RE = re.compile(
    r"(?:\b(?:hc|hardcore|ssf|hcssf|standard|forbidden\s+rites|conquerors(?:\s+of\s+wraeclast)?|wraeclast)\b|永久|專家|专家|獨狼|独狼|自力|標準服|标准服|禁忌|征服者|瓦爾克拉斯|瓦尔克拉斯)",
    re.IGNORECASE,
)


def get_available_leagues() -> list[dict[str, str]]:
    """Return selectable PoE2 leagues derived from poe2brain's current DEFAULT_LEAGUE."""
    base = DEFAULT_LEAGUE
    return [
        {"value": base, "label": f"{base}（當前賽季普通）"},
        {"value": f"HC {base}", "label": f"HC {base}（當前賽季專家）"},
        {"value": f"SSF {base}", "label": f"SSF {base}（當前賽季獨狼）"},
        {"value": f"HC SSF {base}", "label": f"HC SSF {base}（專家獨狼）"},
        {"value": "Standard", "label": "Standard（永久標準服）"},
        {"value": "Hardcore", "label": "Hardcore（永久專家服）"},
    ]


_LIVE_LEAGUES_TTL_SEC = 600.0
_LIVE_LEAGUES_CACHE: dict[str, Any] = {"ts": 0.0, "ids": None}


def _fetch_live_trade2_league_ids() -> list[str] | None:
    """Query GGG official Trade2 leagues endpoint for currently open leagues."""
    try:
        with httpx.Client(
            follow_redirects=True,
            timeout=5.0,
            headers={"User-Agent": "poe2brain-tablet/0.1 (personal helper)"},
        ) as client:
            resp = client.get("https://www.pathofexile.com/api/trade2/data/leagues")
            if resp.status_code != 200:
                return None
            payload = resp.json()
        rows = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return None
        ids = [
            str(r["id"]).strip()
            for r in rows
            if isinstance(r, dict) and str(r.get("id") or "").strip()
        ]
        return ids or None
    except Exception:
        return None


def _format_league_label(league_id: str, *, live: bool) -> str:
    if not live:
        return f"{league_id}（尚未開服・預載新賽季）"
    if league_id == DEFAULT_LEAGUE:
        return f"{league_id}（開放中・當前賽季）"
    if league_id == "Standard":
        return "Standard（開放中・永久標準服）"
    if league_id == "Hardcore":
        return "Hardcore（開放中・永久專家服）"
    if league_id.startswith("HC SSF "):
        return f"{league_id}（開放中・專家獨狼）"
    if league_id.startswith("HC "):
        return f"{league_id}（開放中・專家）"
    if league_id.startswith("SSF "):
        return f"{league_id}（開放中・獨狼）"
    return f"{league_id}（開放中）"


async def get_live_leagues_info(force: bool = False) -> tuple[str, list[dict[str, Any]]]:
    """Return (default_league, league_options) synced with live GGG Trade2 league availability."""
    now = time.monotonic()
    cached_ids = _LIVE_LEAGUES_CACHE.get("ids")
    if (
        not force
        and cached_ids is not None
        and (now - float(_LIVE_LEAGUES_CACHE.get("ts") or 0.0)) < _LIVE_LEAGUES_TTL_SEC
    ):
        live_ids: list[str] | None = list(cached_ids)
    else:
        live_ids = await asyncio.to_thread(_fetch_live_trade2_league_ids)
        if live_ids:
            _LIVE_LEAGUES_CACHE["ts"] = now
            _LIVE_LEAGUES_CACHE["ids"] = list(live_ids)

    if live_ids:
        items: list[dict[str, Any]] = [
            {"value": lid, "label": _format_league_label(lid, live=True), "live": True}
            for lid in live_ids
        ]
        if DEFAULT_LEAGUE not in live_ids:
            items.append(
                {
                    "value": DEFAULT_LEAGUE,
                    "label": _format_league_label(DEFAULT_LEAGUE, live=False),
                    "live": False,
                }
            )
        default_league = (
            DEFAULT_LEAGUE
            if DEFAULT_LEAGUE in live_ids
            else ("Standard" if "Standard" in live_ids else live_ids[0])
        )
        return default_league, items

    fallback = [{**item, "live": True} for item in get_available_leagues()]
    return DEFAULT_LEAGUE, fallback


def _apply_selected_league(
    tool_name: str,
    tool_args: dict[str, Any],
    specs_by_name: dict[str, dict[str, Any]],
    selected_league: str,
    raw_user_message: str,
) -> dict[str, Any]:
    """Ensure tools with a `league` parameter use the homepage-selected league unless overridden."""
    spec = specs_by_name.get(tool_name) or {}
    props = (spec.get("parameters") or {}).get("properties") or {}
    if "league" not in props:
        return tool_args
    args = dict(tool_args)
    cur = str(args.get("league") or "").strip()
    if not cur:
        args["league"] = selected_league
        return args
    if normalize_league_name(cur) != selected_league and not _EXPLICIT_LEAGUE_RE.search(raw_user_message):
        args["league"] = selected_league
    return args


_POB_REQUIRED_SLOT_TOOLS: frozenset[str] = frozenset(
    {
        "poe2_pob_load",
        "poe2_pob_stats",
        "poe2_pob_audit",
        "poe2_pob_eval_item",
        "poe2_pob_stat_weights",
        "poe2_pob_suggest_nodes",
        "poe2_pob_optimize_runes",
        "poe2_pob_hc_audit",
        "poe2_pob_calc_breakdown",
        "poe2_pob_supports",
        "poe2_pob_radius_jewels",
        "poe2_pob_what_if",
        "poe2_pob_import_local",
        "poe2_pob_import_character",
        "poe2_pob_export",
        "poe2_pob_fix_gaps",
        "poe2_pob_spirit",
        "poe2_pob_tree",
        "poe2_pob_ablate",
        "poe2_pob_undo",
        "poe2_pob_redo",
        "poe2_pob_verify",
        "poe2_find_upgrades",
        "poe2_plan_upgrades",
    }
)

_POB_OPTIONAL_SLOT_TOOLS: frozenset[str] = frozenset(
    {
        "poe2_regex",
        "poe2_farming_strategy",
        "poe2_filter_generate",
        "poe2_filter_restyle",
    }
)


def _session_slot_prefix(session_id: str) -> str:
    digest = hashlib.sha256(session_id.strip().encode("utf-8")).hexdigest()[:10]
    return f"s_{digest}_"


def _scope_pob_slot(session_id: str | None, logical_slot: str | None) -> str:
    base = (logical_slot or "main").strip() or "main"
    sid = (session_id or "").strip()
    if not sid:
        return base
    prefix = _session_slot_prefix(sid)
    return base if base.startswith(prefix) else f"{prefix}{base}"


def _unscope_pob_slot(session_id: str | None, slot: str | None) -> str:
    raw = (slot or "main").strip() or "main"
    sid = (session_id or "").strip()
    if sid:
        prefix = _session_slot_prefix(sid)
        if raw.startswith(prefix):
            raw = raw[len(prefix) :] or "main"
    return raw


_POB_ACTIVITY_TOOLS: frozenset[str] = frozenset(
    {
        "poe2_pob_load",
        "poe2_pob_audit",
        "poe2_pob_export",
        "poe2_pob_fix_gaps",
        "poe2_pob_optimize_runes",
        "poe2_pob_what_if",
        "poe2_pob_tree",
        "poe2_pob_compare",
        "poe2_pob_stats",
        "poe2_pob_supports",
        "poe2_pob_hc_audit",
        "poe2_pob_import_character",
        "poe2_pob_import_local",
    }
)

_EXPORT_MIME_BY_FMT: dict[str, tuple[str, str]] = {
    "ggg_json": (".build", "application/json; charset=utf-8"),
    "ggg_build_pack": ("_pack.json", "application/json; charset=utf-8"),
    "xml": (".xml", "application/xml; charset=utf-8"),
    "code": (".txt", "text/plain; charset=utf-8"),
}


def _sanitize_build_filename(name: str | None, fmt: str) -> str:
    ext, _ = _EXPORT_MIME_BY_FMT.get(fmt, (".txt", "text/plain; charset=utf-8"))
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", (name or "")).strip().strip(".")
    cleaned = re.sub(r"\s+", "_", cleaned)[:80]
    stem = cleaned or "poe2_build"
    return f"{stem}{ext}"


def _record_pob_slot(pob_slots: list[dict[str, Any]], logical_slot: str) -> None:
    slot = (logical_slot or "main").strip() or "main"
    if any(item.get("slot") == slot for item in pob_slots):
        return
    label = (
        "主槽位 (main)"
        if slot == "main"
        else ("參考槽位 (ref)" if slot == "ref" else f"槽位 ({slot})")
    )
    pob_slots.append({"slot": slot, "label": label})


def _collect_pob_activity(
    tool_name: str,
    tool_args: dict[str, Any],
    out_text: str,
    is_err: bool,
    session_id: str | None,
    pob_slots: list[dict[str, Any]] | None,
    build_exports: list[dict[str, Any]] | None,
) -> None:
    if is_err or tool_name not in _POB_ACTIVITY_TOOLS:
        return
    parsed = _safe_json_loads(out_text)
    if isinstance(parsed, dict) and parsed.get("error"):
        return
    if pob_slots is not None:
        if tool_name == "poe2_pob_compare":
            _record_pob_slot(
                pob_slots, _unscope_pob_slot(session_id, str(tool_args.get("slot_a") or "main"))
            )
            _record_pob_slot(
                pob_slots, _unscope_pob_slot(session_id, str(tool_args.get("slot_b") or "ref"))
            )
            return
        logical_slot = _unscope_pob_slot(session_id, str(tool_args.get("slot") or "main"))
        _record_pob_slot(pob_slots, logical_slot)
    else:
        logical_slot = _unscope_pob_slot(session_id, str(tool_args.get("slot") or "main"))

    if build_exports is not None and tool_name == "poe2_pob_export" and isinstance(parsed, dict):
        exported = parsed.get("exported")
        fmt = str(parsed.get("format") or tool_args.get("fmt") or "").strip()
        if isinstance(exported, str) and exported.strip() and fmt in _EXPORT_MIME_BY_FMT:
            inferred_name = None
            if fmt == "ggg_json":
                doc = _safe_json_loads(exported)
                if isinstance(doc, dict):
                    inferred_name = doc.get("name")
            _, mime = _EXPORT_MIME_BY_FMT[fmt]
            build_exports.append(
                {
                    "slot": logical_slot,
                    "format": fmt,
                    "filename": _sanitize_build_filename(inferred_name, fmt),
                    "mime": mime,
                    "content": exported,
                }
            )


def _apply_session_pob_slots(
    tool_name: str,
    tool_args: dict[str, Any],
    session_id: str | None,
) -> dict[str, Any]:
    """Scope PoB2 build slots per session_id so concurrent users never overwrite each other."""
    sid = (session_id or "").strip()
    if not sid:
        return tool_args

    args = dict(tool_args)
    if tool_name == "poe2_pob_compare":
        args["slot_a"] = _scope_pob_slot(sid, str(args.get("slot_a") or "early"))
        args["slot_b"] = _scope_pob_slot(sid, str(args.get("slot_b") or "main"))
    elif tool_name in _POB_REQUIRED_SLOT_TOOLS:
        if not (tool_name == "poe2_find_upgrades" and args.get("no_pob")):
            args["slot"] = _scope_pob_slot(sid, str(args.get("slot") or "main"))
    elif tool_name == "poe2_ninja_character":
        if args.get("load_into_pob") or args.get("audit") or str(args.get("slot") or "").strip():
            args["slot"] = _scope_pob_slot(sid, str(args.get("slot") or "main"))
    elif tool_name in _POB_OPTIONAL_SLOT_TOOLS:
        if str(args.get("slot") or "").strip():
            args["slot"] = _scope_pob_slot(sid, str(args["slot"]))

    if tool_name == "poe2_pob_what_if" and str(args.get("borrow_from_slot") or "").strip():
        args["borrow_from_slot"] = _scope_pob_slot(sid, str(args["borrow_from_slot"]))
    if tool_name == "poe2_craft_plan" and str(args.get("pob_slot") or "").strip():
        args["pob_slot"] = _scope_pob_slot(sid, str(args["pob_slot"]))
    return args


def _normalize_trade_link_args(tool_name: str, tool_args: dict[str, Any]) -> dict[str, Any]:
    """Fix common LLM parameter mistakes in `poe2_trade_link` (e.g. generic class in `base_type`)."""
    if tool_name != "poe2_trade_link":
        return tool_args

    args = dict(tool_args)
    try:
        from poe2brain.trade.item_parser import resolve_slot_or_category
    except Exception:
        resolve_slot_or_category = None

    if resolve_slot_or_category is not None:
        base_val = args.get("base_type")
        if base_val and not args.get("category"):
            cand = resolve_slot_or_category(to_simplified(str(base_val).strip()))
            if cand and "." in cand:
                args["category"] = cand
                args.pop("base_type", None)

        cat_val = args.get("category")
        if cat_val:
            cand_cat = resolve_slot_or_category(to_simplified(str(cat_val).strip()))
            if cand_cat:
                args["category"] = cand_cat

    if (args.get("max_price") is not None or args.get("min_price") is not None) and not str(
        args.get("price_currency") or ""
    ).strip():
        args["price_currency"] = "exalted"

    if (
        not args.get("list_presets")
        and not args.get("search_stats")
        and not args.get("exchange_want")
        and not args.get("exchange_have")
    ):
        if not args.get("fetch_sample"):
            args["fetch_sample"] = 5

    return args


_GZIP_TRADE_QID_RE = re.compile(r"/H4sI[A-Za-z0-9_-]{20,}$")


def _prefer_browser_trade_url(tool_name: str, out_text: str, is_err: bool) -> str:
    """Replace transient gzipped `/H4sI...` search IDs with stateless `?q=` URLs for reliable browser opening."""
    if is_err or tool_name != "poe2_trade_link":
        return out_text
    data = _safe_json_loads(out_text)
    if not isinstance(data, dict):
        return out_text
    trade_url = str(data.get("trade_url") or "").strip()
    prefilled_url = str(data.get("prefilled_url") or "").strip()
    qid = str(data.get("query_id") or "").strip()
    if prefilled_url.startswith(("https://", "http://")) and (
        qid.startswith("H4sI") or _GZIP_TRADE_QID_RE.search(trade_url)
    ):
        data["trade_url"] = prefilled_url
        return json.dumps(data, ensure_ascii=False)
    return out_text


def _collect_trade_links(
    tool_name: str,
    out_text: str,
    is_err: bool,
    collected: list[dict[str, Any]],
) -> None:
    """Extract lossless Trade2 URLs from tool responses so links never suffer LLM transcription bugs."""
    if is_err or tool_name not in ("poe2_trade_link", "poe2_find_upgrades", "poe2_plan_upgrades"):
        return
    data = _safe_json_loads(out_text)
    if not isinstance(data, dict):
        return
    trade_url = str(data.get("trade_url") or "").strip()
    prefilled_url = str(data.get("prefilled_url") or "").strip()
    qid = str(data.get("query_id") or "").strip()
    if prefilled_url.startswith(("https://", "http://")) and (
        qid.startswith("H4sI") or _GZIP_TRADE_QID_RE.search(trade_url)
    ):
        url = prefilled_url
    else:
        url = trade_url or prefilled_url
    if not url.startswith(("https://", "http://")):
        return
    entry = {
        "url": url,
        "verified": bool(data.get("verified", False)),
        "league": str(data.get("league") or ""),
        "summary": str(data.get("summary") or ""),
        "total_matches": data.get("total_matches"),
        "tool": tool_name,
    }
    collected.append(entry)


def _finalize_trade_links(collected: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate collected trade links and order verified links first."""
    by_url: dict[str, dict[str, Any]] = {}
    for item in collected:
        url = item["url"]
        prev = by_url.get(url)
        if prev is None or (item.get("verified") and not prev.get("verified")):
            by_url[url] = item
    ordered = list(by_url.values())
    ordered.sort(key=lambda x: (0 if x.get("verified") else 1))
    return ordered


def _build_craft_chart_payload(tool_name: str, data: dict[str, Any]) -> dict[str, Any] | None:
    """Extract compact, chart-ready payload from crafting tools."""
    if tool_name == "poe2_craft_plan" and data.get("expected_cost_exalted") is not None:
        raw_actions = data.get("candidate_actions") or []
        actions: list[dict[str, Any]] = []
        for act in raw_actions:
            if not isinstance(act, dict):
                continue
            actions.append(
                {
                    "action_label": str(act.get("action_label") or act.get("lever_id") or ""),
                    "step_cost_exalted": act.get("step_cost_exalted"),
                    "hit_probability": act.get("hit_probability"),
                    "expected_attempts_to_hit": act.get("expected_attempts_to_hit"),
                    "expected_cost_to_hit_exalted": act.get("expected_cost_to_hit_exalted"),
                    "cost_63_ex": act.get("cost_63_ex"),
                    "cost_80_ex": act.get("cost_80_ex"),
                    "cost_90_ex": act.get("cost_90_ex"),
                }
            )
        actions.sort(
            key=lambda a: (
                float(a["expected_cost_to_hit_exalted"])
                if a.get("expected_cost_to_hit_exalted") is not None
                else float("inf")
            )
        )
        actions = actions[:6]

        raw_steps = data.get("policy_steps") or []
        steps: list[dict[str, Any]] = []
        for st in raw_steps[:8]:
            if not isinstance(st, dict):
                continue
            steps.append(
                {
                    "step_index": st.get("step_index"),
                    "when_state": str(st.get("when_state") or ""),
                    "recommended_action": str(st.get("recommended_action") or ""),
                    "step_cost_exalted": st.get("step_cost_exalted"),
                    "transition_probability": st.get("transition_probability"),
                    "on_miss": str(st.get("on_miss") or ""),
                }
            )

        return {
            "kind": "craft_plan",
            "base_type": str(data.get("base_type") or ""),
            "item_level": data.get("item_level"),
            "league": str(data.get("league") or ""),
            "target_descriptions": list(data.get("target_descriptions") or []),
            "expected_cost_exalted": data.get("expected_cost_exalted"),
            "expected_cost_divine": data.get("expected_cost_divine"),
            "p50_cost_exalted": data.get("p50_cost_exalted"),
            "p80_cost_exalted": data.get("p80_cost_exalted"),
            "p95_cost_exalted": data.get("p95_cost_exalted"),
            "success_probability_per_base": data.get("success_probability_per_base"),
            "trade_vs_craft": data.get("trade_vs_craft")
            if isinstance(data.get("trade_vs_craft"), dict)
            else None,
            "candidate_actions": actions,
            "policy_steps": steps,
            "price_source": str(data.get("price_source") or ""),
        }

    if tool_name == "poe2_craft_sweetspot":
        bps = data.get("breakpoints")
        if isinstance(bps, list) and bps:
            return {
                "kind": "craft_sweetspot",
                "base_type": str(data.get("base_type") or ""),
                "lever_name": str(data.get("lever_name") or ""),
                "target_descriptions": list(data.get("target_descriptions") or []),
                "unlock_ilvl": data.get("unlock_ilvl"),
                "optimal_ilvl": data.get("optimal_ilvl"),
                "optimal_hit_probability_pct": data.get("optimal_hit_probability_pct"),
                "optimal_expected_attempts": data.get("optimal_expected_attempts"),
                "breakpoints": [
                    {
                        "ilvl": b.get("ilvl"),
                        "hit_probability_pct": b.get("hit_probability_pct"),
                        "expected_attempts": b.get("expected_attempts"),
                        "newly_unlocked_dilution_weight": b.get(
                            "newly_unlocked_dilution_weight", 0
                        ),
                    }
                    for b in bps[:16]
                    if isinstance(b, dict)
                ],
                "dilution_traps_avoided": list(data.get("dilution_traps_avoided") or [])[:6],
            }

    return None


def _collect_craft_charts(
    tool_name: str,
    out_text: str,
    is_err: bool,
    collected: list[dict[str, Any]],
) -> None:
    if is_err or tool_name not in ("poe2_craft_plan", "poe2_craft_sweetspot"):
        return
    if len(collected) >= 3:
        return
    data = _safe_json_loads(out_text)
    if not isinstance(data, dict):
        return
    payload = _build_craft_chart_payload(tool_name, data)
    if payload is not None:
        collected.append(payload)


def _build_gemini_client(api_key: str) -> Any:
    from google import genai
    from google.genai import types

    try:
        return genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=LLM_HTTP_TIMEOUT_MS,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
    except TypeError:
        try:
            return genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    retry_options=types.HttpRetryOptions(attempts=1)
                ),
            )
        except TypeError:
            return genai.Client(api_key=api_key)


_LADDER_SEARCH_TOOLS: frozenset[str] = frozenset(
    {"poe2_ninja_search", "poe2_meta_ladder", "poe2_ninja_snapshots"}
)


def _inspect_ladder_result(
    tool_name: str, out_text: str, is_err: bool
) -> dict[str, Any] | None:
    if tool_name not in _LADDER_SEARCH_TOOLS:
        return None
    if is_err:
        return {
            "empty": True,
            "league": "",
            "league_matched": False,
            "corpus_total": 0,
            "ninja_url": "",
            "tool": tool_name,
        }
    data = _safe_json_loads(out_text)
    if not isinstance(data, dict):
        return None
    league_matched = data.get("league_matched")
    returned = data.get("returned_builds")
    matched = data.get("matched_builds")
    sample_size = data.get("sample_size")
    corpus_total = int(data.get("corpus_total_builds") or data.get("total_builds") or 0)
    ninja_url = str(data.get("ninja_search_url") or "").strip()
    if not ninja_url.startswith("https://"):
        ninja_url = ""
    builds_list = (
        data.get("builds")
        if isinstance(data.get("builds"), list)
        else (data.get("top_builds") if isinstance(data.get("top_builds"), list) else None)
    )
    is_empty = (
        bool(data.get("error"))
        or (league_matched is False)
        or (returned == 0)
        or (matched == 0)
        or (sample_size == 0)
        or (builds_list is not None and len(builds_list) == 0)
    )
    return {
        "empty": bool(is_empty),
        "league": str(data.get("league") or ""),
        "league_matched": league_matched is not False,
        "corpus_total": corpus_total,
        "ninja_url": ninja_url,
        "tool": tool_name,
    }


def _annotate_empty_ladder_output(info: dict[str, Any] | None, out_text: str) -> str:
    if not info or not info.get("empty"):
        return out_text
    return (
        out_text
        + "\n\n[系統強制警告：此賽季目前在 poe.ninja 榜單查詢結果為 0 筆（新賽季可能尚未開服或尚無公開角色快照）。"
        "嚴禁自行編造任何 BD、技能或 PoE1 武器，請如實回報查無榜單資料並建議改選「開放中」賽季。]"
    )


def _build_empty_ladder_guard_reply(empty_infos: list[dict[str, Any]]) -> str:
    info = empty_infos[-1]
    league = info.get("league") or "目前選擇的賽季"
    corpus_total = int(info.get("corpus_total") or 0)
    league_matched = bool(info.get("league_matched"))
    ninja_url = str(info.get("ninja_url") or "")
    ninja_line = f"\n3. 直接前往查看官網快照：[開啟 poe.ninja 該聯盟頁面]({ninja_url})" if ninja_url else ""
    if not league_matched or corpus_total == 0:
        return (
            f"### ⚠️ 目前查無「{league}」的忍者網（poe.ninja）BD 榜單資料\n\n"
            f"- 實測 `{info.get('tool')}` 回傳：**`0 筆`角色快照（`corpus_total_builds = 0`）**。\n"
            f"- 通常代表此預載新賽季（目前資料庫版本 `{POE2_PATCH}`）在 poe.ninja **尚未開服或尚未發布角色榜單**。\n"
            "- 為避免 AI 憑記憶捏造不屬於 PoE2 的流派或武器（例如 PoE1 劍類 BD），系統已攔截未經查證的猜測回覆。\n\n"
            "**建議做法**：\n"
            "1. 點上方賽季選單切回標記為 **「開放中」** 的聯盟（例如 **`Standard`**）後再查一次。\n"
            f"2. 或等官方新賽季正式開服、poe.ninja 公布榜單資料後再行查詢。{ninja_line}"
        )
    return (
        f"### ⚠️ 在「{league}」中查無符合條件的 BD\n\n"
        f"- 目前該聯盟共收錄 **{corpus_total:,}** 筆角色快照，但符合你篩選條件的結果為 **`0 筆`**。\n"
        f"- 為避免 AI 憑記憶捏造流派，系統已停止推測；建議放寬篩選條件（例如移除特定傳奇或裝備限制）後再試一次。{ninja_line}"
    )


_IMAGE_DATA_URL_RE = re.compile(
    r"^data:(image/(?:png|jpeg|jpg|webp|gif));base64,([A-Za-z0-9+/=\s]+)$",
    re.IGNORECASE,
)
_MAX_IMAGE_B64_CHARS = 10_000_000


def _parse_image_data_url(image_data: str | None) -> tuple[str, str] | None:
    raw = (image_data or "").strip()
    if not raw:
        return None
    m = _IMAGE_DATA_URL_RE.match(raw)
    if not m:
        raise ValueError("圖片格式不支援，請上傳 PNG、JPG、WebP 或 GIF 圖片。")
    mime = m.group(1).lower()
    if mime == "image/jpg":
        mime = "image/jpeg"
    b64 = re.sub(r"\s+", "", m.group(2))
    if not b64:
        raise ValueError("圖片內容為空，請重新選擇圖片。")
    if len(b64) > _MAX_IMAGE_B64_CHARS:
        raise ValueError("圖片檔案過大（上限約 7 MB），請裁切或壓縮後再上傳。")
    return mime, b64


async def _run_gemini_chat(
    *,
    session_id: str,
    message: str,
    api_key: str,
    model: str,
    profile: str,
    selected_league: str,
    raw_user_message: str,
    image_pair: tuple[str, str] | None = None,
    pob_slots_out: list[dict[str, Any]] | None = None,
    build_exports_out: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str, str | None]:
    client = _build_gemini_client(api_key)
    specs = await get_tool_specs(profile)
    specs_by_name = {s["name"]: s for s in specs}
    tools = to_gemini_tools(specs)
    session = _SESSIONS.get(session_id)
    candidates = _gemini_candidate_models(model)

    traces: list[dict[str, Any]] = []
    trade_links: list[dict[str, Any]] = []
    craft_charts: list[dict[str, Any]] = []
    empty_ladder_infos: list[dict[str, Any]] = []
    had_nonempty_ladder = False
    had_other_tool = False
    last_transient_err: Exception | None = None

    for idx, candidate_model in enumerate(candidates):
        prev_id: str | None = session.get("gemini_id") if idx == 0 else None
        if idx > 0 and traces:
            tool_summary = "\n".join(
                f"- {t['tool']}({json.dumps(t['arguments'], ensure_ascii=False)}): {t['preview']}"
                for t in traces
            )
            prompt_text = (
                f"使用者問題：{message}\n\n"
                f"已先取得的工具查詢結果摘要：\n{tool_summary}\n\n"
                "請根據以上資訊（若不足可再呼叫工具）用繁體中文回答。"
            )
        else:
            prompt_text = message

        if image_pair is not None:
            mime_type, b64_data = image_pair
            current_input: Any = [
                {"type": "text", "text": prompt_text},
                {"type": "image", "data": b64_data, "mime_type": mime_type},
            ]
        else:
            current_input = prompt_text

        switched = False
        for _ in range(MAX_TOOL_ROUNDS):
            kwargs: dict[str, Any] = {
                "model": candidate_model,
                "input": current_input,
                "tools": tools,
                "system_instruction": SYSTEM_INSTRUCTION,
            }
            if prev_id:
                kwargs["previous_interaction_id"] = prev_id

            try:
                interaction = await asyncio.to_thread(client.interactions.create, **kwargs)
            except Exception as exc:
                if _is_transient_gemini_error(exc) and idx + 1 < len(candidates):
                    last_transient_err = exc
                    switched = True
                    break
                if _is_transient_gemini_error(exc):
                    tried = " → ".join(candidates)
                    raise RuntimeError(
                        f"Gemini 目前暫時忙碌（嘗試過 {tried} 皆回傳 503/429），請過幾秒再試，或改用「免 API Key 工具箱」。"
                    ) from exc
                raise

            prev_id = getattr(interaction, "id", None) or prev_id

            function_calls = [
                step
                for step in (getattr(interaction, "steps", None) or [])
                if getattr(step, "type", None) == "function_call"
            ]
            if not function_calls:
                session["gemini_id"] = prev_id
                fallback_from = model if candidate_model != model else None
                answer_text = _extract_gemini_text(interaction)
                if empty_ladder_infos and not had_nonempty_ladder and not had_other_tool:
                    answer_text = _build_empty_ladder_guard_reply(empty_ladder_infos)
                return (
                    answer_text,
                    traces,
                    _finalize_trade_links(trade_links),
                    craft_charts,
                    candidate_model,
                    fallback_from,
                )

            tool_results: list[dict[str, Any]] = []
            for fc in function_calls:
                fc_name = str(getattr(fc, "name", ""))
                fc_id = str(getattr(fc, "id", ""))
                fc_args = getattr(fc, "arguments", None) or {}
                if not isinstance(fc_args, dict):
                    fc_args = {}
                fc_args = _apply_selected_league(
                    fc_name, fc_args, specs_by_name, selected_league, raw_user_message
                )
                fc_args = _normalize_trade_link_args(fc_name, fc_args)
                fc_args = _apply_session_pob_slots(fc_name, fc_args, session_id)
                out_text, is_err, elapsed_ms = await invoke_mcp_tool(profile, fc_name, fc_args)
                out_text = _prefer_browser_trade_url(fc_name, out_text, is_err)
                ladder_info = _inspect_ladder_result(fc_name, out_text, is_err)
                if ladder_info is not None:
                    if ladder_info["empty"]:
                        empty_ladder_infos.append(ladder_info)
                        out_text = _annotate_empty_ladder_output(ladder_info, out_text)
                    else:
                        had_nonempty_ladder = True
                else:
                    had_other_tool = True
                _collect_trade_links(fc_name, out_text, is_err, trade_links)
                _collect_craft_charts(fc_name, out_text, is_err, craft_charts)
                _collect_pob_activity(
                    fc_name,
                    fc_args,
                    out_text,
                    is_err,
                    session_id,
                    pob_slots_out,
                    build_exports_out,
                )
                traces.append(
                    {
                        "tool": fc_name,
                        "arguments": fc_args,
                        "ok": not is_err,
                        "elapsed_ms": elapsed_ms,
                        "preview": out_text[:280],
                    }
                )
                tool_results.append(
                    {
                        "type": "function_result",
                        "call_id": fc_id,
                        "name": fc_name,
                        "result": out_text,
                        "is_error": is_err,
                    }
                )
            current_input = tool_results

        if switched:
            continue

        session["gemini_id"] = prev_id
        fallback_from = model if candidate_model != model else None
        return (
            "工具呼叫已達單輪上限，請把問題拆小一點再試一次。",
            traces,
            _finalize_trade_links(trade_links),
            craft_charts,
            candidate_model,
            fallback_from,
        )

    raise RuntimeError(f"Gemini 備援模型皆暫時無法使用：{last_transient_err}")


async def _run_openai_chat(
    *,
    session_id: str,
    message: str,
    api_key: str,
    model: str,
    base_url: str | None,
    profile: str,
    selected_league: str,
    raw_user_message: str,
    image_pair: tuple[str, str] | None = None,
    pob_slots_out: list[dict[str, Any]] | None = None,
    build_exports_out: list[dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    from openai import OpenAI

    client = OpenAI(api_key=api_key, base_url=base_url, timeout=45.0)
    specs = await get_tool_specs(profile)
    specs_by_name = {s["name"]: s for s in specs}
    tools = to_openai_tools(specs)
    session = _SESSIONS.get(session_id)
    history: list[dict[str, Any]] = list(session.get("openai_messages") or [])
    if image_pair is not None:
        mime_type, b64_data = image_pair
        history.append({"role": "user", "content": f"[已附上裝備圖片] {message}"})
        live_user_msg: dict[str, Any] = {
            "role": "user",
            "content": [
                {"type": "text", "text": message},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{b64_data}"},
                },
            ],
        }
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_INSTRUCTION},
            *history[:-1],
            live_user_msg,
        ]
    else:
        history.append({"role": "user", "content": message})
        messages = [{"role": "system", "content": SYSTEM_INSTRUCTION}, *history]
    traces: list[dict[str, Any]] = []
    trade_links: list[dict[str, Any]] = []
    craft_charts: list[dict[str, Any]] = []
    empty_ladder_infos: list[dict[str, Any]] = []
    had_nonempty_ladder = False
    had_other_tool = False

    for _ in range(MAX_TOOL_ROUNDS):
        resp = await asyncio.to_thread(
            client.chat.completions.create,
            model=model,
            messages=messages,
            tools=tools,
            tool_choice="auto",
        )
        msg = resp.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None) or []
        if not tool_calls:
            reply_text = (msg.content or "").strip() or "（模型未回傳文字內容，請重試。）"
            if empty_ladder_infos and not had_nonempty_ladder and not had_other_tool:
                reply_text = _build_empty_ladder_guard_reply(empty_ladder_infos)
            history.append({"role": "assistant", "content": reply_text})
            session["openai_messages"] = history[-MAX_OPENAI_HISTORY:]
            return reply_text, traces, _finalize_trade_links(trade_links), craft_charts

        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": msg.content or "",
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments or "{}",
                    },
                }
                for tc in tool_calls
            ],
        }
        messages.append(assistant_msg)
        history.append(assistant_msg)

        for tc in tool_calls:
            tc_name = tc.function.name
            try:
                tc_args = json.loads(tc.function.arguments or "{}")
                if not isinstance(tc_args, dict):
                    tc_args = {}
            except Exception:
                tc_args = {}
            tc_args = _apply_selected_league(
                tc_name, tc_args, specs_by_name, selected_league, raw_user_message
            )
            tc_args = _normalize_trade_link_args(tc_name, tc_args)
            tc_args = _apply_session_pob_slots(tc_name, tc_args, session_id)
            out_text, is_err, elapsed_ms = await invoke_mcp_tool(profile, tc_name, tc_args)
            out_text = _prefer_browser_trade_url(tc_name, out_text, is_err)
            ladder_info = _inspect_ladder_result(tc_name, out_text, is_err)
            if ladder_info is not None:
                if ladder_info["empty"]:
                    empty_ladder_infos.append(ladder_info)
                    out_text = _annotate_empty_ladder_output(ladder_info, out_text)
                else:
                    had_nonempty_ladder = True
            else:
                had_other_tool = True
            _collect_trade_links(tc_name, out_text, is_err, trade_links)
            _collect_craft_charts(tc_name, out_text, is_err, craft_charts)
            _collect_pob_activity(
                tc_name,
                tc_args,
                out_text,
                is_err,
                session_id,
                pob_slots_out,
                build_exports_out,
            )
            traces.append(
                {
                    "tool": tc_name,
                    "arguments": tc_args,
                    "ok": not is_err,
                    "elapsed_ms": elapsed_ms,
                    "preview": out_text[:280],
                }
            )
            tool_msg = {"role": "tool", "tool_call_id": tc.id, "content": out_text}
            messages.append(tool_msg)
            history.append(tool_msg)

    session["openai_messages"] = history[-MAX_OPENAI_HISTORY:]
    return (
        "工具呼叫已達單輪上限，請把問題拆小一點再試一次。",
        traces,
        _finalize_trade_links(trade_links),
        craft_charts,
    )


_POB_XML_RE = re.compile(r"<PathOfBuilding\b[\s\S]*?</PathOfBuilding>")
_POB_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9_+=/\-])(eN[A-Za-z0-9_+/=\s-]{120,})(?![A-Za-z0-9_+=/\-])"
)
_POB_SHARE_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:"
    r"poe2?\.ninja/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:poe2/)?(?:pob|profile|builds)/[^\s<>\"'，。、；：！？）】》」』]+"
    r"|pobb\.in/[^\s<>\"'，。、；：！？）】》」』]+"
    r"|poe2?db\.tw/pob/[^\s<>\"'，。、；：！？）】》」』]+"
    r"|pob\.codes/b/[^\s<>\"'，。、；：！？）】》」』]+"
    r"|maxroll\.gg/poe2/(?:pob|planner|build-guides)/[^\s<>\"'，。、；：！？）】》」』]+"
    r"|mobalytics\.gg/poe-2/(?:builds|profile)/[^\s<>\"'，。、；：！？）】》」』]+"
    r"|pastebin\.com/[^\s<>\"'，。、；：！？）】》」』]+"
    r"|pastebinp\.com/[^\s<>\"'，。、；：！？）】》」』]+"
    r"|rentry\.co/[^\s<>\"'，。、；：！？）】》」』]+"
    r")",
    re.IGNORECASE,
)
_NINJA_PROFILE_CHAR_RE = re.compile(
    r"^https?://(?:www\.)?poe2?\.ninja/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:poe2/)?profile/([^/?#]+)/([^/?#]+)/character/([^/?#]+)/?$",
    re.IGNORECASE,
)
_NINJA_LOCALE_PREFIX_RE = re.compile(
    r"^(https?://(?:www\.)?poe2?\.ninja)/[a-z]{2}(?:-[a-z]{2})?/((?:poe2/)?(?:pob|profile|builds)/.+)$",
    re.IGNORECASE,
)

_GGG_BUILD_STRUCT_KEYS: frozenset[str] = frozenset(
    {"tree", "passives", "passiveTree", "nodes", "skillGroups", "skills", "passives_tree"}
)
_GGG_BUILD_META_KEYS: frozenset[str] = frozenset(
    {"class", "className", "ascendancy", "ascendancyName", "version", "name", "buildName"}
)

POE2_SHARE_UPLOAD_TARGETS: dict[str, dict[str, str]] = {
    "pobb.in": {
        "label": "pobb.in",
        "post_url": "https://pobb.in/pob/",
        "post_fields": "",
        "code_out": "https://pobb.in/",
    },
    "poe2db.tw": {
        "label": "poe2db.tw",
        "post_url": "https://poe2db.tw/pob/api/gen",
        "post_fields": "",
        "code_out": "",
    },
    "maxroll": {
        "label": "Maxroll",
        "post_url": "https://maxroll.gg/poe2/api/pob",
        "post_fields": "pobCode=",
        "code_out": "https://maxroll.gg/poe2/pob/",
    },
    "poe.ninja": {
        "label": "poe.ninja",
        "post_url": "https://poe.ninja/poe2/pob/api/upload",
        "post_fields": "code=",
        "code_out": "",
    },
}


def _resolve_share_site_download_url(url: str) -> tuple[str, str] | None:
    """Map PoB share-site URLs (mirroring pob-redux sites.rs) to (site_label, raw_download_url)."""
    raw = url.strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.strip("/")
    if not path:
        return None
    query = f"?{parsed.query}" if parsed.query else ""
    first_seg = path.split("/", 1)[0]

    if host == "maxroll.gg":
        if path.startswith("poe2/pob/") and len(path) > len("poe2/pob/"):
            bid = path[len("poe2/pob/") :]
            return ("Maxroll", f"https://maxroll.gg/poe2/api/pob/{bid}{query}")
        return None
    if host == "pobb.in":
        if path.startswith("pob/") and len(path) > 4:
            return ("pobb.in", f"https://pobb.in/{path}{query}")
        return ("pobb.in", f"https://pobb.in/pob/{path}{query}")
    if host == "pob.codes":
        if path.startswith("b/") and len(path) > 2:
            bid = path[2:]
            return ("pob.codes", f"https://api.pob.codes/{bid}/raw")
        return None
    if host in ("poe.ninja", "poe2.ninja"):
        poe2 = host == "poe2.ninja" or path.startswith("poe2/")
        if not poe2:
            return None
        p = path[len("poe2/") :] if path.startswith("poe2/") else path
        if p.startswith("pob/raw/") and len(p) > len("pob/raw/"):
            return ("poe.ninja", f"https://poe.ninja/poe2/{p}{query}")
        if p.startswith("pob/") and len(p) > len("pob/"):
            bid = p[len("pob/") :]
            return ("poe.ninja", f"https://poe.ninja/poe2/pob/raw/{bid}{query}")
        return None
    if host == "poe2db.tw":
        if path.startswith("pob/") and len(path) > len("pob/"):
            rest = path[len("pob/") :]
            if rest.endswith("/raw"):
                return ("poe2db.tw", f"https://poe2db.tw/pob/{rest}")
            return ("poe2db.tw", f"https://poe2db.tw/pob/{rest}/raw")
        return None
    if host == "poedb.tw":
        if path.startswith("pob/") and len(path) > len("pob/"):
            rest = path[len("pob/") :]
            if rest.endswith("/raw"):
                return ("poedb.tw", f"https://poedb.tw/pob/{rest}")
            return ("poedb.tw", f"https://poedb.tw/pob/{rest}/raw")
        return None
    if host == "pastebin.com":
        if path.startswith("raw/") and len(path) > 4:
            return ("Pastebin.com", f"https://pastebin.com/{path}")
        return ("Pastebin.com", f"https://pastebin.com/raw/{first_seg}")
    if host == "pastebinp.com":
        if path.startswith("raw/") and len(path) > 4:
            return ("PastebinP.com", f"https://pastebinp.com/{path}")
        return ("PastebinP.com", f"https://pastebinp.com/raw/{first_seg}")
    if host == "rentry.co":
        if path.startswith("paste/") and path.endswith("/raw"):
            return ("Rentry.co", f"https://rentry.co/{path}")
        if path.startswith("paste/") and len(path) > 6:
            pid = path[6:]
            return ("Rentry.co", f"https://rentry.co/paste/{pid}/raw")
        return ("Rentry.co", f"https://rentry.co/paste/{first_seg}/raw")
    return None


def _is_valid_raw_build_text(text: str) -> bool:
    body = text.strip()
    if not body:
        return False
    low = body[:200].lower()
    if low.startswith("<!doctype") or low.startswith("<html"):
        return False
    if body.startswith("<PathOfBuilding") or body.startswith("{"):
        return True
    return len(body) >= 80 and not body.startswith("<")


def _sync_fetch_share_site_code(url: str) -> str | None:
    resolved = _resolve_share_site_download_url(url)
    if not resolved:
        return None
    _, raw_url = resolved
    headers = {"User-Agent": "poe2brain-tablet/0.1 Path of Building"}
    try:
        with httpx.Client(headers=headers, follow_redirects=True, timeout=15.0) as client:
            resp = client.get(raw_url)
            if resp.status_code == 200 and _is_valid_raw_build_text(resp.text):
                return resp.text.strip()
    except Exception:
        pass
    try:
        from curl_cffi import requests as cf_requests

        resp2 = cf_requests.get(raw_url, impersonate="chrome", timeout=15)
        if resp2.status_code == 200 and _is_valid_raw_build_text(resp2.text):
            return resp2.text.strip()
    except Exception:
        pass
    return None


def _find_ggg_build_json_spans(message: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    decoder = json.JSONDecoder()
    idx = 0
    n = len(message)
    while idx < n:
        brace = message.find("{", idx)
        if brace < 0:
            break
        try:
            obj, end_idx = decoder.raw_decode(message, brace)
        except Exception:
            idx = brace + 1
            continue
        raw_slice = message[brace:end_idx]
        if (
            isinstance(obj, dict)
            and len(raw_slice) >= 40
            and any(k in obj for k in _GGG_BUILD_STRUCT_KEYS)
            and any(k in obj for k in _GGG_BUILD_META_KEYS)
        ):
            spans.append((brace, end_idx, raw_slice.strip()))
            idx = end_idx
        else:
            idx = brace + 1
    return spans


def _sync_fetch_ninja_profile_pob(url: str) -> str | None:
    m = _NINJA_PROFILE_CHAR_RE.match(url.strip())
    if not m:
        return None
    account = quote(unquote(m.group(1)), safe="")
    league = quote(unquote(m.group(2)), safe="")
    character = quote(unquote(m.group(3)), safe="")
    raw_url = f"https://poe.ninja/poe2/pob/raw/profile/code/{account}/{league}/{character}"

    try:
        from curl_cffi import requests as cf_requests

        resp = cf_requests.get(raw_url, impersonate="chrome", timeout=15)
        if resp.status_code == 200:
            code = resp.text.strip()
            if code.startswith("eN") and len(code) >= 80:
                return code
    except Exception:
        pass

    try:
        with httpx.Client(follow_redirects=True, timeout=15.0) as client:
            resp2 = client.get(raw_url)
            if resp2.status_code == 200:
                code = resp2.text.strip()
                if code.startswith("eN") and len(code) >= 80:
                    return code
    except Exception:
        pass
    return None


async def _resolve_pob_source(source: str) -> str:
    s = source.strip()
    if _NINJA_PROFILE_CHAR_RE.match(s):
        resolved = await asyncio.to_thread(_sync_fetch_ninja_profile_pob, s)
        if resolved:
            return resolved
    m_loc = _NINJA_LOCALE_PREFIX_RE.match(s)
    if m_loc:
        s = f"{m_loc.group(1)}/{m_loc.group(2)}"
    share_match = _resolve_share_site_download_url(s)
    if share_match is not None:
        fetched = await asyncio.to_thread(_sync_fetch_share_site_code, s)
        if fetched:
            return fetched
    return s


_URL_TRAIL_PUNCT = ".,;:!?)]}>。，、；：！？）】》」』"


def _extract_pob_sources(message: str, max_sources: int = 2) -> tuple[list[str], str]:
    candidates: list[tuple[int, int, str, str, str]] = []
    for m in _POB_XML_RE.finditer(message):
        candidates.append((m.start(), m.end(), "xml", m.group(0).strip(), "[已省略 PoB2 原始 XML]"))
    for start, end, raw_json in _find_ggg_build_json_spans(message):
        candidates.append((start, end, "ggg_build", raw_json, "[已省略 GGG .build 檔案內容]"))
    for m in _POB_CODE_RE.finditer(message):
        compact = re.sub(r"\s+", "", m.group(1))
        if len(compact) >= 120:
            candidates.append((m.start(), m.end(), "code", compact, "[已省略 PoB2 原始匯出碼]"))
    for m in _POB_SHARE_URL_RE.finditer(message):
        raw_url = m.group(0).rstrip(_URL_TRAIL_PUNCT)
        if raw_url:
            candidates.append((m.start(), m.start() + len(raw_url), "url", raw_url, ""))

    if not candidates:
        return [], message

    candidates.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    non_overlapping: list[tuple[int, int, str, str, str]] = []
    last_end = -1
    for item in candidates:
        if item[0] >= last_end:
            non_overlapping.append(item)
            last_end = item[1]

    sources: list[str] = []
    seen: set[str] = set()
    replace_spans: list[tuple[int, int, str]] = []
    for start, end, kind, val, repl in non_overlapping:
        if kind in ("xml", "code", "ggg_build"):
            replace_spans.append((start, end, repl))
        if val not in seen and len(sources) < max_sources:
            seen.add(val)
            sources.append(val)

    cleaned = message
    for start, end, repl in sorted(replace_spans, key=lambda s: s[0], reverse=True):
        cleaned = cleaned[:start] + repl + cleaned[end:]
    cleaned = cleaned.strip()
    if not cleaned:
        cleaned = (
            "請幫我對比這兩個 PoB2 構筑。"
            if len(sources) >= 2
            else "請幫我分析這個 PoB2 構筑。"
        )
    return sources, cleaned


def _extract_pob_source(message: str) -> tuple[str | None, str]:
    sources, cleaned = _extract_pob_sources(message, max_sources=1)
    return (sources[0], cleaned) if sources else (None, cleaned)


async def _preload_pob_if_present(
    message: str,
    session_id: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    sources, cleaned_message = _extract_pob_sources(message, max_sources=2)
    if not sources:
        return message, []

    slots = ("main", "ref")
    traces: list[dict[str, Any]] = []
    results: list[tuple[str, bool, str]] = []

    for idx, source in enumerate(sources):
        logical_slot = slots[idx]
        physical_slot = _scope_pob_slot(session_id, logical_slot)
        resolved_source = await _resolve_pob_source(source)
        out_text, is_err, elapsed_ms = await invoke_mcp_tool(
            "full", "poe2_pob_load", {"source": resolved_source, "slot": physical_slot, "lang": "zh"}
        )
        parsed = _safe_json_loads(out_text)
        ok = (not is_err) and not (isinstance(parsed, dict) and parsed.get("error"))
        trace_args: dict[str, Any] = {"slot": logical_slot, "source_len": len(source)}
        if physical_slot != logical_slot:
            trace_args["scoped_slot"] = physical_slot
        traces.append(
            {
                "tool": "poe2_pob_load (auto)",
                "arguments": trace_args,
                "ok": ok,
                "elapsed_ms": elapsed_ms,
                "preview": out_text[:280],
            }
        )
        results.append((logical_slot, ok, out_text))

    if len(results) == 1:
        _, ok, out_text = results[0]
        if ok:
            note = (
                "\n\n[系統已無損預載入使用者提供的 PoB2 構筑至 slot=\"main\"，"
                "請勿重複呼叫 poe2_pob_load，請直接對 slot=\"main\" 呼叫 "
                "poe2_pob_audit、poe2_pob_stats、poe2_pob_supports 或 poe2_pob_what_if 進行分析。"
                f"\n載入摘要：\n{out_text[:1800]}\n]"
            )
        else:
            note = (
                "\n\n[系統嘗試自動載入使用者提供的 PoB2 分享碼 / 連結至 slot=\"main\" 失敗，"
                f"錯誤訊息：{out_text[:800]}。"
                "請根據此錯誤如實向使用者說明原因（例如分享碼是否截斷、或 poe.ninja / 角色頁面是否設為公開）。]"
            )
        return cleaned_message + note, traces

    all_ok = all(r[1] for r in results)
    if all_ok:
        summary_parts = [f'- slot="{s}" 載入摘要：\n{txt[:1000]}' for s, _, txt in results]
        note = (
            "\n\n[系統已無損預載入使用者提供的兩個 PoB2 構筑（第 1 個載入至 slot=\"main\"，第 2 個載入至 slot=\"ref\"），"
            "請勿重複呼叫 poe2_pob_load，請直接呼叫 "
            "poe2_pob_compare(slot_a=\"main\", slot_b=\"ref\", dewater=True, attribute=True, lang=\"zh-TW\") "
            "進行去水比對、DPS/EHP 歸因分析與升級建議。\n"
            + "\n".join(summary_parts)
            + "\n]"
        )
    else:
        status_parts = [
            (
                f'- slot="{s}" 載入成功：\n{txt[:700]}'
                if ok
                else f'- slot="{s}" 載入失敗，錯誤訊息：{txt[:600]}'
            )
            for s, ok, txt in results
        ]
        note = (
            "\n\n[系統嘗試自動載入兩個 PoB2 構筑，結果如下：\n"
            + "\n".join(status_parts)
            + "\n請如實說明失敗原因，並對已成功載入的槽位進行分析或引導補充公開角色連結。]"
        )
    return cleaned_message + note, traces


async def chat(
    *,
    session_id: str,
    message: str,
    image_data: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    profile: str = "core",
    realm: str | None = None,
    league: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    if realm:
        ensure_default_realm(realm)
    else:
        ensure_default_realm()

    image_pair = _parse_image_data_url(image_data)
    effective_message = (message or "").strip()
    if not effective_message and image_pair is not None:
        effective_message = (
            "請幫我解析這張 PoE2 裝備截圖的所有詞條（依序編號並標明前綴／後綴與 T 階），"
            "並分析這件裝備的打造與洗詞建議。"
        )
    if not effective_message:
        raise ValueError("請輸入問題或上傳裝備圖片。")

    selected_league = normalize_league_name(league)

    chosen_provider, resolved_key, resolved_model, resolved_base = _resolve_provider_and_creds(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
    )
    prof = "full" if str(profile).strip().lower() == "full" else "core"
    start = time.perf_counter()

    llm_message, preload_traces = await _preload_pob_if_present(
        effective_message, session_id=session_id
    )
    pob_slots: list[dict[str, Any]] = []
    build_exports: list[dict[str, Any]] = []
    for tr in preload_traces:
        if tr.get("ok"):
            tr_args = tr.get("arguments") or {}
            _record_pob_slot(pob_slots, str(tr_args.get("slot") or "main"))

    llm_message = (
        f"[目前首頁選擇的賽季：{selected_league}；市集、通貨與升級查詢請優先使用此賽季。]\n"
        + llm_message
    )

    fallback_from: str | None = None
    if chosen_provider == "gemini":
        answer, traces, trade_links, craft_charts, resolved_model, fallback_from = await _run_gemini_chat(
            session_id=session_id,
            message=llm_message,
            api_key=resolved_key,
            model=resolved_model,
            profile=prof,
            selected_league=selected_league,
            raw_user_message=effective_message,
            image_pair=image_pair,
            pob_slots_out=pob_slots,
            build_exports_out=build_exports,
        )
    else:
        answer, traces, trade_links, craft_charts = await _run_openai_chat(
            session_id=session_id,
            message=llm_message,
            api_key=resolved_key,
            model=resolved_model,
            base_url=resolved_base,
            profile=prof,
            selected_league=selected_league,
            raw_user_message=effective_message,
            image_pair=image_pair,
            pob_slots_out=pob_slots,
            build_exports_out=build_exports,
        )

    all_traces = [*preload_traces, *traces]
    out: dict[str, Any] = {
        "session_id": session_id,
        "provider": chosen_provider,
        "model": resolved_model,
        "profile": prof,
        "league": selected_league,
        "answer": answer,
        "trade_links": trade_links,
        "craft_charts": craft_charts,
        "pob_slots": pob_slots,
        "build_exports": build_exports,
        "traces": all_traces,
        "elapsed_ms": int((time.perf_counter() - start) * 1000),
    }
    if fallback_from:
        out["fallback_from"] = fallback_from
    return out


def reset_session(session_id: str) -> None:
    _SESSIONS.delete(session_id)


def _safe_json_loads(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return raw


async def direct_knowledge_search(query: str, limit: int = 8) -> dict[str, Any]:
    """Zero-API-key Traditional Chinese search across 0.5.5 mechanics & knowledge DB."""
    q_orig = query.strip()
    if not q_orig:
        return {"query": q_orig, "normalized_query": "", "mechanic": {}, "records": []}

    q_simp = to_simplified(q_orig)
    q_norm = _normalize_direct_zh(q_orig)

    async def _try_mech(topic: str) -> dict[str, Any]:
        raw, _, _ = await invoke_mcp_tool("core", "poe2_explain_mechanic", {"topic": topic})
        data = _safe_json_loads(raw)
        return data if isinstance(data, dict) else {}

    async def _try_search(q: str) -> list[Any]:
        raw, _, _ = await invoke_mcp_tool(
            "core", "poe2_search_knowledge", {"query": q, "limit": limit}
        )
        data = _safe_json_loads(raw)
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("result"), list):
            return data["result"]
        return []

    mech_data = await _try_mech(q_orig)
    if not mech_data.get("facts") and not mech_data.get("keywords"):
        for cand in (q_simp, q_norm):
            if cand and cand != q_orig:
                cand_mech = await _try_mech(cand)
                if cand_mech.get("facts") or cand_mech.get("keywords"):
                    mech_data = cand_mech
                    break

    records = await _try_search(q_orig)
    if not records:
        for cand in (q_simp, q_norm):
            if cand and cand != q_orig:
                cand_recs = await _try_search(cand)
                if cand_recs:
                    records = cand_recs
                    break

    web_lookup: dict[str, Any] | None = None
    if not records:
        try:
            if q_orig.startswith(("http://", "https://")):
                cand_web = await _run_poe2db_lookup(url=q_orig)
            else:
                cand_web = await _run_poe2db_lookup(query=q_orig)
            if cand_web.get("ok"):
                web_lookup = cand_web
        except Exception:
            web_lookup = None

    return {
        "query": q_orig,
        "normalized_query": q_norm,
        "patch": POE2_PATCH,
        "mechanic": mech_data,
        "records": records,
        "web_lookup": web_lookup,
    }


async def direct_waystone_regex(
    archetypes: list[str] | None = None,
    avoid_keywords: list[str] | None = None,
    want_keywords: list[str] | None = None,
) -> dict[str, Any]:
    specs = await get_tool_specs("core")
    tool_names = {s["name"] for s in specs}

    if "poe2_regex" in tool_names:
        arch_map = {
            "ci": "es_ci",
            "es_ci": "es_ci",
            "archmage": "mana_heavy",
            "mana_heavy": "mana_heavy",
            "leech": "leech",
            "crit": "crit",
            "evasion": "evasion",
        }
        mapped = [arch_map.get(a, a) for a in (archetypes or ["es_ci"])]
        args: dict[str, Any] = {
            "domain": "waystone",
            "avoid_hazards": True,
            "archetypes": mapped,
            "max_chars": 50,
        }
        if avoid_keywords:
            args["exclude"] = [to_simplified(x) for x in avoid_keywords]
        if want_keywords:
            args["must_match"] = [to_simplified(x) for x in want_keywords]
        raw, is_err, _ = await invoke_mcp_tool("core", "poe2_regex", args)
        data = _safe_json_loads(raw)
        if isinstance(data, dict) and "regex" in data and "safe_runnable_regex" not in data:
            data["safe_runnable_regex"] = {
                "regex": data["regex"],
                "char_length": data.get("char_length", len(data["regex"])),
            }
        return {"ok": not is_err, "data": data}


async def direct_craft_plan(
    base: str,
    target: list[str],
    ilvl: int = 82,
    buy_exalted: float | None = None,
    league: str | None = None,
    offline_prices: bool = False,
) -> dict[str, Any]:
    """Zero-API-key crafting cost & chart planner via poe2_craft_plan (with offline price fallback)."""
    base_clean = base.strip()
    if _CJK_RE.search(base_clean):
        base_clean = _normalize_direct_zh(base_clean) or to_simplified(base_clean)

    cleaned_targets: list[str] = []
    for t in target:
        ts = str(t).strip()
        if not ts:
            continue
        if _CJK_RE.search(ts):
            ts = _normalize_direct_zh(ts) or to_simplified(ts)
        cleaned_targets.append(ts)

    args: dict[str, Any] = {
        "base": base_clean,
        "target": cleaned_targets,
        "ilvl": ilvl,
        "league": normalize_league_name(league),
        "offline_prices": bool(offline_prices),
    }
    if buy_exalted is not None and buy_exalted > 0:
        args["buy_exalted"] = float(buy_exalted)

    raw, is_err, _ = await invoke_mcp_tool("core", "poe2_craft_plan", args)
    data = _safe_json_loads(raw)

    if (is_err or (isinstance(data, dict) and data.get("error"))) and not offline_prices:
        args["offline_prices"] = True
        raw, is_err, _ = await invoke_mcp_tool("core", "poe2_craft_plan", args)
        data = _safe_json_loads(raw)

    ok = (not is_err) and isinstance(data, dict) and not data.get("error")
    chart = _build_craft_chart_payload("poe2_craft_plan", data) if ok else None
    return {"ok": ok, "data": data, "chart": chart}

    legacy_args: dict[str, Any] = {"archetypes": archetypes or ["ci"]}
    if avoid_keywords:
        legacy_args["avoid_keywords"] = [to_simplified(x) for x in avoid_keywords]
    if want_keywords:
        legacy_args["want_keywords"] = [to_simplified(x) for x in want_keywords]

    raw, is_err, _ = await invoke_mcp_tool("core", "poe2_waystone_regex", legacy_args)
    data = _safe_json_loads(raw)
    return {"ok": not is_err, "data": data}


async def direct_craft_plan(
    base: str,
    target: list[str],
    ilvl: int = 82,
    buy_exalted: float | None = None,
    league: str | None = None,
    offline_prices: bool = False,
) -> dict[str, Any]:
    """Zero-API-key crafting cost & chart planner via poe2_craft_plan (with offline price fallback)."""
    base_clean = base.strip()
    if _CJK_RE.search(base_clean):
        base_clean = _normalize_direct_zh(base_clean) or to_simplified(base_clean)

    cleaned_targets: list[str] = []
    for t in target:
        ts = str(t).strip()
        if not ts:
            continue
        if _CJK_RE.search(ts):
            ts = _normalize_direct_zh(ts) or to_simplified(ts)
        cleaned_targets.append(ts)

    args: dict[str, Any] = {
        "base": base_clean,
        "target": cleaned_targets,
        "ilvl": ilvl,
        "league": normalize_league_name(league),
        "offline_prices": bool(offline_prices),
    }
    if buy_exalted is not None and buy_exalted > 0:
        args["buy_exalted"] = float(buy_exalted)

    raw, is_err, _ = await invoke_mcp_tool("core", "poe2_craft_plan", args)
    data = _safe_json_loads(raw)

    if (is_err or (isinstance(data, dict) and data.get("error"))) and not offline_prices:
        args["offline_prices"] = True
        raw, is_err, _ = await invoke_mcp_tool("core", "poe2_craft_plan", args)
        data = _safe_json_loads(raw)

    ok = (not is_err) and isinstance(data, dict) and not data.get("error")
    chart = _build_craft_chart_payload("poe2_craft_plan", data) if ok else None
    return {"ok": ok, "data": data, "chart": chart}


async def direct_pob_import(
    source: str,
    slot: str = "main",
    session_id: str | None = None,
) -> dict[str, Any]:
    if not get_pob2_paths().is_ready:
        return {
            "ok": False,
            "error": "此環境尚未安裝無頭 PoB2 (LuaJIT) 執行檔；在雲端 Docker 部署時會自動編譯就緒。",
        }
    logical_slot = (slot or "main").strip() or "main"
    physical_slot = _scope_pob_slot(session_id, logical_slot)
    resolved_src = await _resolve_pob_source(source)
    load_raw, load_err, _ = await invoke_mcp_tool(
        "full", "poe2_pob_load", {"source": resolved_src, "slot": physical_slot, "lang": "zh"}
    )
    load_data = _safe_json_loads(load_raw)
    ok = (not load_err) and not (isinstance(load_data, dict) and load_data.get("error"))
    if not ok:
        return {"ok": False, "slot": logical_slot, "error": load_data}
    return {"ok": True, "slot": logical_slot, "load": load_data}


async def direct_pob_export(
    slot: str = "main",
    fmt: str = "ggg_json",
    session_id: str | None = None,
    source: str | None = None,
    filename: str | None = None,
) -> dict[str, Any]:
    fmt_clean = (fmt or "ggg_json").strip()
    if fmt_clean not in _EXPORT_MIME_BY_FMT:
        return {
            "ok": False,
            "error": f"不支援的匯出格式：{fmt_clean!r}（僅支援 ggg_json、ggg_build_pack、code、xml）。",
        }
    if not get_pob2_paths().is_ready:
        return {
            "ok": False,
            "error": "此環境尚未安裝無頭 PoB2 (LuaJIT) 執行檔；在雲端 Docker 部署時會自動編譯就緒。",
        }
    logical_slot = (slot or "main").strip() or "main"
    if source and source.strip():
        imp = await direct_pob_import(source.strip(), slot=logical_slot, session_id=session_id)
        if not imp.get("ok"):
            return imp

    physical_slot = _scope_pob_slot(session_id, logical_slot)
    raw, is_err, _ = await invoke_mcp_tool(
        "full", "poe2_pob_export", {"slot": physical_slot, "fmt": fmt_clean}
    )
    data = _safe_json_loads(raw)
    if is_err or (isinstance(data, dict) and data.get("error")):
        err_msg = data.get("error") if isinstance(data, dict) else data
        return {"ok": False, "slot": logical_slot, "error": err_msg or "匯出失敗。"}

    exported = data.get("exported") if isinstance(data, dict) else (raw if isinstance(raw, str) else "")
    if not isinstance(exported, str) or not exported.strip():
        return {"ok": False, "slot": logical_slot, "error": "PoB2 未回傳可匯出的構筑內容。"}

    inferred_name = filename
    if not inferred_name and fmt_clean == "ggg_json":
        doc = _safe_json_loads(exported)
        if isinstance(doc, dict) and isinstance(doc.get("name"), str):
            inferred_name = doc["name"]
    _, mime = _EXPORT_MIME_BY_FMT[fmt_clean]
    return {
        "ok": True,
        "slot": logical_slot,
        "format": fmt_clean,
        "filename": _sanitize_build_filename(inferred_name, fmt_clean),
        "mime": mime,
        "content": exported,
    }


def _sync_upload_share_code(site: str, code: str) -> dict[str, Any]:
    key = (site or "pobb.in").strip().lower()
    target = POE2_SHARE_UPLOAD_TARGETS.get(key)
    if target is None:
        supported = ", ".join(t["label"] for t in POE2_SHARE_UPLOAD_TARGETS.values())
        return {"ok": False, "error": f"不支援的分享網站 {site!r}，可用選項：{supported}。"}

    clean_code = (code or "").strip()
    if not clean_code:
        return {"ok": False, "error": "PoB2 分享碼為空，無法上傳產生連結。"}

    post_fields = target["post_fields"]
    body = f"{post_fields}{clean_code}"
    content_type = "text/plain" if not post_fields else "application/x-www-form-urlencoded"
    headers = {
        "User-Agent": "poe2brain-tablet/0.1 Path of Building",
        "Content-Type": content_type,
    }
    try:
        with httpx.Client(follow_redirects=True, timeout=25.0) as client:
            resp = client.post(target["post_url"], headers=headers, content=body.encode("utf-8"))
        text = resp.text.strip()
        if not (200 <= resp.status_code < 300):
            detail = f": {text[:200]}" if text else ""
            return {"ok": False, "error": f"{target['label']} 回傳 HTTP {resp.status_code}{detail}"}
        if not text or "<" in text:
            return {"ok": False, "error": f"{target['label']} 未回傳有效的分享連結。"}
        url = (
            text
            if text.startswith(("http://", "https://"))
            else f"{target['code_out']}{text}"
        )
        return {"ok": True, "site": target["label"], "url": url, "code": clean_code}
    except Exception as exc:
        return {"ok": False, "error": f"上傳至 {target['label']} 失敗：{exc}"}


async def direct_pob_share(
    site: str = "pobb.in",
    slot: str = "main",
    session_id: str | None = None,
    source: str | None = None,
    code: str | None = None,
) -> dict[str, Any]:
    share_code = (code or "").strip()
    if not share_code:
        exp = await direct_pob_export(
            slot=slot, fmt="code", session_id=session_id, source=source
        )
        if not exp.get("ok"):
            return exp
        share_code = str(exp.get("content") or "").strip()
    return await asyncio.to_thread(_sync_upload_share_code, site, share_code)


async def direct_pob_audit(
    source: str,
    slot: str = "main",
    session_id: str | None = None,
) -> dict[str, Any]:
    if not get_pob2_paths().is_ready:
        return {
            "ok": False,
            "error": "此環境尚未安裝無頭 PoB2 (LuaJIT) 執行檔；在 Hugging Face Docker Space 部署時會自動編譯就緒。",
        }
    physical_slot = _scope_pob_slot(session_id, slot)
    resolved_src = await _resolve_pob_source(source)
    load_raw, load_err, _ = await invoke_mcp_tool(
        "full", "poe2_pob_load", {"source": resolved_src, "slot": physical_slot, "lang": "zh"}
    )
    load_data = _safe_json_loads(load_raw)
    if load_err or (isinstance(load_data, dict) and load_data.get("error")):
        return {"ok": False, "error": load_data}

    audit_raw, audit_err, _ = await invoke_mcp_tool(
        "core", "poe2_pob_audit", {"slot": physical_slot, "lang": "zh"}
    )
    audit_data = _safe_json_loads(audit_raw)
    return {"ok": not audit_err, "slot": slot, "load": load_data, "audit": audit_data}


async def direct_inspect_base(name: str, ilvl: int = 82) -> dict[str, Any]:
    q_orig = name.strip()
    raw, is_err, _ = await invoke_mcp_tool(
        "full", "poe2_inspect_base", {"name": q_orig, "ilvl": ilvl}
    )
    data = _safe_json_loads(raw)
    if isinstance(data, dict) and data.get("found") is False and _CJK_RE.search(q_orig):
        for cand in (to_simplified(q_orig), _normalize_direct_zh(q_orig)):
            if cand and cand != q_orig:
                raw2, is_err2, _ = await invoke_mcp_tool(
                    "full", "poe2_inspect_base", {"name": cand, "ilvl": ilvl}
                )
                data2 = _safe_json_loads(raw2)
                if isinstance(data2, dict) and data2.get("found") is not False:
                    return {"ok": not is_err2, "data": data2}
    return {"ok": not is_err, "data": data}


async def direct_craft_plan(
    base: str,
    target: list[str],
    ilvl: int = 82,
    buy_exalted: float | None = None,
    league: str | None = None,
    offline_prices: bool = False,
) -> dict[str, Any]:
    """Zero-API-key crafting cost & chart planner via poe2_craft_plan (with offline price fallback)."""
    base_clean = base.strip()
    if _CJK_RE.search(base_clean):
        base_clean = _normalize_direct_zh(base_clean) or to_simplified(base_clean)

    cleaned_targets: list[str] = []
    for t in target:
        ts = str(t).strip()
        if not ts:
            continue
        if _CJK_RE.search(ts):
            ts = _normalize_direct_zh(ts) or to_simplified(ts)
        cleaned_targets.append(ts)

    args: dict[str, Any] = {
        "base": base_clean,
        "target": cleaned_targets,
        "ilvl": ilvl,
        "league": normalize_league_name(league),
        "offline_prices": bool(offline_prices),
    }
    if buy_exalted is not None and buy_exalted > 0:
        args["buy_exalted"] = float(buy_exalted)

    raw, is_err, _ = await invoke_mcp_tool("core", "poe2_craft_plan", args)
    data = _safe_json_loads(raw)

    if (is_err or (isinstance(data, dict) and data.get("error"))) and not offline_prices:
        args["offline_prices"] = True
        raw, is_err, _ = await invoke_mcp_tool("core", "poe2_craft_plan", args)
        data = _safe_json_loads(raw)

    ok = (not is_err) and isinstance(data, dict) and not data.get("error")
    chart = _build_craft_chart_payload("poe2_craft_plan", data) if ok else None
    return {"ok": ok, "data": data, "chart": chart}


_ITEM_PARSE_SYSTEM_PROMPT = """你是《流放之路 2》（Path of Exile 2）裝備結構解析器。
請仔細辨識使用者提供的裝備截圖或裝備文字，**只輸出合法的純 JSON 物件**（不要加任何前言、解釋或額外文字），欄位規格如下：
{
  "name": "裝備名稱（藍裝或白裝可留空字串）",
  "name_en": "傳奇或物品的官方英文名稱（傳奇務必填寫官方英文名，如 Astramentis / Ingenuity；藍裝白裝留空字串）",
  "base_type_zh": "繁體中文底材名稱",
  "base_type_en": "Official English Base Type",
  "item_class": "Boots / Wand / Bow / Crossbow / Ring / Amulet / Belt / Helmet / Body Armour / Gloves / Quiver / Shield / Focus / ...",
  "rarity": "Normal / Magic / Rare / Unique",
  "ilvl": 82,
  "sockets": 2,
  "corrupted": false,
  "implicits": ["固定詞綴（含數值與中英名稱）"],
  "mods": [
    {
      "index": 1,
      "side": "prefix",
      "tier": "T1",
      "text_zh": "繁體中文詞綴完整數值",
      "text_en": "Official English Mod Text"
    }
  ],
  "pob_item_text": "Rarity: RARE\\n...（標準 PoB2 英文剪貼簿文字，若無法確認某詞英文則盡量準確翻譯）"
}
規則：
- `mods` 請將所有顯性詞綴依畫面順序由 1 開始編號，盡可能辨識是 `prefix`（前綴）還是 `suffix`（後綴），不確定才填 `unknown`。
- 若截圖顯示為簡體中文，請將 `base_type_zh` 與 `text_zh` 轉為台灣繁體中文；`base_type_en` 與 `text_en` 請填官方英文。
- `ilvl` 或 `sockets` 看不出來時填 `null`。
"""


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fenced:
        candidate = fenced.group(1).strip()
        obj = _safe_json_loads(candidate)
        if isinstance(obj, dict):
            return obj
    obj = _safe_json_loads(text)
    if isinstance(obj, dict):
        return obj
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        obj = _safe_json_loads(text[start : end + 1])
        if isinstance(obj, dict):
            return obj
    return None


def _normalize_parsed_item(raw: dict[str, Any]) -> dict[str, Any]:
    mods_in = raw.get("mods") if isinstance(raw.get("mods"), list) else []
    mods_out: list[dict[str, Any]] = []
    for i, m in enumerate(mods_in, 1):
        if not isinstance(m, dict):
            continue
        side_raw = str(m.get("side") or "unknown").strip().lower()
        if side_raw not in ("prefix", "suffix", "unknown"):
            side_raw = "prefix" if "pre" in side_raw or "前" in side_raw else (
                "suffix" if "suf" in side_raw or "後" in side_raw or "后" in side_raw else "unknown"
            )
        mods_out.append(
            {
                "index": i,
                "side": side_raw,
                "tier": str(m.get("tier") or "").strip(),
                "text_zh": str(m.get("text_zh") or "").strip(),
                "text_en": str(m.get("text_en") or "").strip(),
            }
        )
    implicits = [
        str(x).strip() for x in (raw.get("implicits") or []) if str(x).strip()
    ]
    ilvl_raw = raw.get("ilvl")
    ilvl_val = int(ilvl_raw) if isinstance(ilvl_raw, (int, float)) and not isinstance(ilvl_raw, bool) and ilvl_raw > 0 else None
    sock_raw = raw.get("sockets")
    sock_val = int(sock_raw) if isinstance(sock_raw, (int, float)) and not isinstance(sock_raw, bool) and sock_raw >= 0 else None
    return {
        "name": str(raw.get("name") or "").strip(),
        "name_en": str(raw.get("name_en") or "").strip(),
        "base_type_zh": str(raw.get("base_type_zh") or "").strip(),
        "base_type_en": str(raw.get("base_type_en") or "").strip(),
        "item_class": str(raw.get("item_class") or "").strip(),
        "rarity": str(raw.get("rarity") or "Rare").strip() or "Rare",
        "ilvl": ilvl_val,
        "sockets": sock_val,
        "corrupted": bool(raw.get("corrupted", False)),
        "implicits": implicits,
        "mods": mods_out,
        "pob_item_text": str(raw.get("pob_item_text") or "").strip(),
    }


async def _call_vision_json(
    *,
    system_prompt: str,
    user_prompt: str,
    image_pair: tuple[str, str] | None,
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> tuple[dict[str, Any], str, str]:
    chosen_provider, resolved_key, resolved_model, resolved_base = _resolve_provider_and_creds(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
    )

    raw_reply = ""
    used_model = resolved_model
    if chosen_provider == "gemini":
        client = _build_gemini_client(resolved_key)
        candidates = _gemini_candidate_models(resolved_model)
        if image_pair is not None:
            mime_type, b64_data = image_pair
            gem_input: Any = [
                {"type": "text", "text": user_prompt},
                {"type": "image", "data": b64_data, "mime_type": mime_type},
            ]
        else:
            gem_input = user_prompt

        last_err: Exception | None = None
        for idx, cand in enumerate(candidates):
            try:
                interaction = await asyncio.to_thread(
                    client.interactions.create,
                    model=cand,
                    input=gem_input,
                    system_instruction=system_prompt,
                    store=False,
                )
                raw_reply = _extract_gemini_text(interaction)
                used_model = cand
                last_err = None
                break
            except Exception as exc:
                last_err = exc
                if _is_transient_gemini_error(exc) and idx + 1 < len(candidates):
                    continue
                raise
        if last_err is not None:
            raise RuntimeError(f"Gemini 視覺解析失敗：{last_err}") from last_err
    else:
        from openai import OpenAI

        client = OpenAI(api_key=resolved_key, base_url=resolved_base, timeout=45.0)
        if image_pair is not None:
            mime_type, b64_data = image_pair
            user_content: Any = [
                {"type": "text", "text": user_prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{b64_data}"},
                },
            ]
        else:
            user_content = user_prompt
        resp = await asyncio.to_thread(
            client.chat.completions.create,
            model=resolved_model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        )
        raw_reply = (resp.choices[0].message.content or "").strip()

    parsed = _extract_json_object(raw_reply)
    if not parsed:
        raise RuntimeError(f"模型未回傳有效 JSON，請重試。原始輸出：{raw_reply[:240]}")
    return parsed, chosen_provider, used_model


async def parse_item_vision(
    *,
    image_data: str | None = None,
    item_text: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    image_pair = _parse_image_data_url(image_data)
    raw_item_text = (item_text or "").strip()
    if image_pair is None and not raw_item_text:
        raise ValueError("請上傳裝備截圖，或貼上遊戲內複製的裝備文字。")

    user_prompt = "請解析這件 PoE2 裝備的所有屬性與詞綴並只回傳純 JSON。"
    if raw_item_text:
        user_prompt += f"\n\n補充裝備文字：\n{raw_item_text[:12000]}"

    parsed, chosen_provider, used_model = await _call_vision_json(
        system_prompt=_ITEM_PARSE_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        image_pair=image_pair,
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
    )
    return {
        "ok": True,
        "item": _normalize_parsed_item(parsed),
        "provider": chosen_provider,
        "model": used_model,
    }


_ITEM_CLASS_TO_TRADE_CATEGORY: dict[str, str] = {
    "boots": "armour.boots",
    "body armour": "armour.chest",
    "body armor": "armour.chest",
    "chest": "armour.chest",
    "helmet": "armour.helmet",
    "gloves": "armour.gloves",
    "shield": "armour.shield",
    "buckler": "armour.shield",
    "focus": "armour.focus",
    "quiver": "armour.quiver",
    "ring": "accessory.ring",
    "amulet": "accessory.amulet",
    "belt": "accessory.belt",
    "bow": "weapon.bow",
    "crossbow": "weapon.crossbow",
    "wand": "weapon.wand",
    "staff": "weapon.staff",
    "quarterstaff": "weapon.warstaff",
    "warstaff": "weapon.warstaff",
    "sceptre": "weapon.sceptre",
    "spear": "weapon.spear",
    "mace": "weapon.onemace",
    "flail": "weapon.flail",
    "jewel": "jewel",
}


def _item_class_to_trade_category(item_class: str) -> str | None:
    key = (item_class or "").strip().lower()
    if not key:
        return None
    if key in _ITEM_CLASS_TO_TRADE_CATEGORY:
        return _ITEM_CLASS_TO_TRADE_CATEGORY[key]
    for k, v in _ITEM_CLASS_TO_TRADE_CATEGORY.items():
        if k in key:
            return v
    return None


def _to_float_safe(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) if val >= 0 else None
    m = re.search(r"(\d+(?:\.\d+)?)", str(val).replace(",", ""))
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _extract_currency_rate_exalted(payload: Any) -> tuple[float | None, str]:
    """Best-effort extraction of Exalted-equivalent unit price and short label."""
    if not isinstance(payload, dict):
        return None, ""
    div_val = _to_float_safe(payload.get("divine")) or _to_float_safe(payload.get("price_divine"))
    ex_val = (
        _to_float_safe(payload.get("exalted"))
        or _to_float_safe(payload.get("price_exalted"))
        or _to_float_safe(payload.get("exalted_value"))
        or _to_float_safe(payload.get("exalted_price"))
        or _to_float_safe(payload.get("chaos_value"))
    )
    if ex_val is not None and ex_val > 0:
        label = f"約 {ex_val:g} E" + (f"（≈ {div_val:g} D）" if div_val and div_val >= 0.1 else "")
        return ex_val, label
    if div_val is not None and div_val > 0:
        return div_val * 100.0, f"約 {div_val:g} D"

    # Nested item/price/rates dict
    for key in ("price", "rate", "item", "data", "result", "currency"):
        sub = payload.get(key)
        if isinstance(sub, dict):
            nested_ex, nested_lbl = _extract_currency_rate_exalted(sub)
            if nested_ex is not None:
                return nested_ex, nested_lbl
    if isinstance(payload.get("value"), (int, float)) and not isinstance(payload.get("value"), bool):
        cur = str(payload.get("currency") or payload.get("unit") or "E").strip()
        v = float(payload["value"])
        if v > 0:
            if "div" in cur.lower():
                return v * 100.0, f"約 {v:g} D"
            return v, f"約 {v:g} {cur}"

    # Listings fallback
    listings = payload.get("listings") or payload.get("sample_listings") or payload.get("entries")
    if isinstance(listings, list) and listings:
        parsed_first = _normalize_sample_listings(listings)
        if parsed_first:
            p0 = parsed_first[0]
            amt = _to_float_safe(p0.get("price"))
            cur = str(p0.get("currency") or "exalted").lower()
            if amt is not None and amt > 0:
                if "div" in cur:
                    return amt * 100.0, f"最低 {amt:g} D"
                short_cur = "E" if "ex" in cur else ("C" if "ch" in cur else cur.upper()[:3])
                return amt, f"最低 {amt:g} {short_cur}"
    return None, ""


def _normalize_sample_listings(raw_listings: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_listings, list):
        return []
    out: list[dict[str, Any]] = []
    for entry in raw_listings[:5]:
        if not isinstance(entry, dict):
            continue
        price_obj = entry.get("price")
        if isinstance(price_obj, dict):
            amount = price_obj.get("amount") or price_obj.get("value")
            currency = price_obj.get("currency") or ""
        else:
            amount = entry.get("price") or entry.get("amount")
            currency = entry.get("currency") or ""
        name = entry.get("name") or entry.get("item_name") or entry.get("base_type") or ""
        summary = entry.get("summary") or entry.get("note") or ""
        if not summary and isinstance(entry.get("mods"), list):
            summary = " / ".join(str(m) for m in entry["mods"][:3])
        out.append(
            {
                "price": amount,
                "currency": str(currency).strip(),
                "seller": str(entry.get("seller") or entry.get("account") or "").strip(),
                "name": str(name).strip(),
                "summary": str(summary).strip()[:160],
            }
        )
    return out


async def _resolve_active_league(league: str | None) -> str:
    chosen = (league or "").strip()
    if chosen:
        return chosen
    default_league, _ = await get_live_leagues_info()
    return default_league or "Standard"


async def _fetch_trade_sample(args: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    raw, is_err, _ = await invoke_mcp_tool("full", "poe2_trade_link", args)
    if is_err:
        return None, str(raw)[:260]
    data = _safe_json_loads(raw)
    if isinstance(data, dict):
        return data, ""
    return None, str(raw)[:260]


def _build_poe2_clipboard_text(
    item: dict[str, Any],
    selected_mods: list[dict[str, Any]] | None = None,
) -> str:
    """Build PoE2 Ctrl+C clipboard text suitable for TradeAdvisor.price_check_item."""
    pob_text = str(item.get("pob_item_text") or "").strip()
    if not selected_mods and "Rarity:" in pob_text:
        return pob_text

    item_class = str(item.get("item_class") or "").strip()
    rarity = str(item.get("rarity") or "Rare").strip() or "Rare"
    name = str(item.get("name") or "").strip()
    base = str(item.get("base_type_en") or item.get("base_type_zh") or "").strip()
    if not base and not name:
        return pob_text if "Rarity:" in pob_text else ""

    header_lines: list[str] = []
    if item_class:
        header_lines.append(f"Item Class: {item_class}")
    header_lines.append(f"Rarity: {rarity.upper()}")
    if name and rarity.lower() in ("rare", "unique"):
        header_lines.append(name)
    if base:
        header_lines.append(base)
    elif name:
        header_lines.append(name)

    sections: list[str] = ["\n".join(header_lines)]

    ilvl = item.get("ilvl")
    if isinstance(ilvl, (int, float)) and not isinstance(ilvl, bool) and ilvl > 0:
        sections.append(f"Item Level: {int(ilvl)}")

    implicits = [str(x).strip() for x in (item.get("implicits") or []) if str(x).strip()]
    if implicits:
        sections.append("\n".join(f"{line} (implicit)" for line in implicits))

    mods_src = selected_mods if selected_mods else (item.get("mods") or [])
    mod_lines: list[str] = []
    for m in mods_src:
        if not isinstance(m, dict):
            continue
        txt = str(m.get("text_en") or m.get("text_zh") or "").strip()
        if txt:
            mod_lines.append(txt)
    if mod_lines:
        sections.append("\n".join(mod_lines))

    if item.get("corrupted"):
        sections.append("Corrupted")

    return "\n--------\n".join(sections)


def _fmt_price_num(val: float | None) -> str:
    if val is None or val <= 0:
        return ""
    if val >= 100:
        return f"{val:,.0f}"
    if val >= 20:
        return f"{val:.1f}".rstrip("0").rstrip(".")
    return f"{val:.2f}".rstrip("0").rstrip(".")


async def _run_advisor_price_check(
    raw_text: str,
    league: str,
    roll_tolerance: float,
) -> dict[str, Any] | None:
    """Invoke poe2brain's TradeAdvisor.price_check_item (same engine as xiaoc-desktop)."""
    if not raw_text.strip():
        return None
    try:
        from poe2brain.mcp import common
    except Exception:
        return None

    try:
        res = await asyncio.to_thread(
            common.get_trade_advisor().price_check_item,
            raw_text,
            league=league,
            roll_tolerance=roll_tolerance,
            securable_only=True,
        )
    except Exception as exc:
        err_url = str(getattr(exc, "trade_url", "") or "").strip()
        exc_name = type(exc).__name__
        if err_url or "RateLimit" in exc_name or "Verification" in exc_name:
            return {"error": str(exc)[:260], "trade_url": err_url}
        return None

    dist = getattr(res, "distribution", None)
    rec_ex = (
        getattr(res, "recommended_market_value_exalted", None)
        or (getattr(dist, "securable_median_exalted", None) if dist else None)
        or getattr(res, "estimated_exalted", None)
    )
    p25_ex = getattr(dist, "p25_exalted", None) if dist else None
    med_ex = (
        (getattr(dist, "securable_median_exalted", None) or getattr(dist, "median_exalted", None))
        if dist
        else None
    )
    est_div = getattr(res, "estimated_divine", None)

    raw_listings = list(getattr(res, "listings", None) or [])
    raw_listings.sort(key=lambda x: getattr(x, "price_exalted", 0) or 0)
    listings: list[dict[str, Any]] = []
    for entry in raw_listings[:6]:
        p_ex = getattr(entry, "price_exalted", None)
        p_amt = getattr(entry, "price_amount", None)
        p_cur = str(getattr(entry, "price_currency", "") or "").strip()
        if p_amt is None and p_ex is not None:
            p_amt = round(float(p_ex), 2)
            p_cur = p_cur or "exalted"
        seller = str(getattr(entry, "account", None) or getattr(entry, "seller", None) or "").strip()
        item_name = str(getattr(entry, "name", None) or getattr(entry, "base_type", None) or "").strip()
        summary = str(getattr(entry, "summary", None) or getattr(entry, "note", None) or "").strip()
        if not summary:
            mods_val = getattr(entry, "mods", None)
            if isinstance(mods_val, list) and mods_val:
                summary = " / ".join(str(m) for m in mods_val[:3])
        listings.append(
            {
                "price": p_amt,
                "currency": p_cur or "exalted",
                "price_exalted": float(p_ex) if p_ex is not None else None,
                "seller": seller,
                "name": item_name,
                "summary": (summary or item_name or seller)[:160],
            }
        )

    matched = [str(x) for x in (getattr(res, "matched_filters", None) or []) if x]
    dropped = [str(x) for x in (getattr(res, "dropped_filters", None) or []) if x]
    relax_steps = int(getattr(res, "relaxation_steps", 0) or 0)
    total_matches = int(getattr(res, "total_matches", 0) or 0)
    craft_verdict = str(getattr(res, "craft_verdict", "") or "").strip()
    price_basis = str(getattr(res, "price_basis", "") or "").strip()
    trade_url = str(getattr(res, "trade_url", "") or "").strip()

    return {
        "recommended_exalted": float(rec_ex) if rec_ex is not None else None,
        "estimated_divine": float(est_div) if est_div is not None else None,
        "p25_exalted": float(p25_ex) if p25_ex is not None else None,
        "median_exalted": float(med_ex) if med_ex is not None else None,
        "total_matches": total_matches,
        "matched_filters": matched,
        "dropped_filters": dropped,
        "relaxation_steps": relax_steps,
        "craft_verdict": craft_verdict,
        "price_basis": price_basis,
        "trade_url": trade_url,
        "listings": listings,
    }


_AI_MOD_REVIEW_SYSTEM_PROMPT = """你是《流放之路 2》（Path of Exile 2）1.0 裝備詞綴分析師。
由於官方交易站目前阻擋雲端機房抓取即時掛單，**嚴禁猜測或捏造任何通貨價格數字（回覆中不可出現幾 E、幾 D、幾 Chaos 等估價）**。
請只就詞綴實用性與打造潛力簡短評估，**只輸出合法的純 JSON 物件**：
{
  "tier_verdict": "過渡裝 | 堪用裝 | 潛力裝 | 高階好物",
  "sell_or_craft": "建議開市集細查 | 建議自用或分解 | 建議先揭露／再加工",
  "reason_zh": "1-2 句台灣繁體中文簡短點評：指出最有價值的詞綴與偏弱處；若看到未揭露的褻瀆詞綴（desecrated），務必提醒先去靈魂之井揭露再決定。不可寫任何價格數字。"
}"""


async def _lookup_economy_quote(
    candidates: list[str],
    league: str,
    *,
    category: str | None = None,
) -> dict[str, Any] | None:
    """Query poe2brain EconomyService.get_price() (poe2scout + poe.ninja) for live market quotes."""
    deduped: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        s = str(c or "").strip()
        if s and s.casefold() not in seen:
            seen.add(s.casefold())
            deduped.append(s)
    if not deduped:
        return None
    try:
        from poe2brain.mcp import common

        svc = common.get_economy_service()
    except Exception:
        return None

    for cand in deduped:
        for cat in ([category, None] if category else [None]):
            try:
                q = await asyncio.to_thread(svc.get_price, cand, league=league, category=cat)
            except Exception:
                continue
            if q is None:
                continue
            ex_v = _to_float_safe(getattr(q, "exalted", None))
            div_v = _to_float_safe(getattr(q, "divine", None))
            chaos_v = _to_float_safe(getattr(q, "chaos", None))
            if (ex_v is not None and ex_v > 0) or (div_v is not None and div_v > 0):
                return {
                    "name": str(getattr(q, "name", cand) or cand).strip(),
                    "exalted": round(ex_v, 2) if ex_v and ex_v > 0 else None,
                    "divine": round(div_v, 2) if div_v and div_v > 0 else None,
                    "chaos": round(chaos_v, 2) if chaos_v and chaos_v > 0 else None,
                    "source": str(getattr(q, "source", "economy") or "economy").strip(),
                    "category": str(getattr(q, "category", "") or "").strip(),
                }
    return None


async def _review_item_mods_ai(
    *,
    item: dict[str, Any],
    selected_mods: list[dict[str, Any]] | None,
    league: str,
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any] | None:
    try:
        mods_src = item.get("mods") or []
        mods_lines = [
            f"- #{m.get('index', i)} [{m.get('side', 'unknown')} {m.get('tier', '')}] {m.get('text_zh') or ''} ({m.get('text_en') or ''})"
            for i, m in enumerate(mods_src, 1)
            if isinstance(m, dict)
        ]
        sel_lines = [
            f"- {m.get('text_zh') or m.get('text_en') or ''}"
            for m in (selected_mods or [])
            if isinstance(m, dict)
        ]
        user_prompt = (
            f"賽季：{league}\n"
            f"裝備：{item.get('name_en') or item.get('name') or ''} · {item.get('base_type_zh') or ''} ({item.get('base_type_en') or item.get('item_class') or ''})\n"
            f"稀有度：{item.get('rarity') or 'Rare'}｜ilvl：{item.get('ilvl')}｜插槽：{item.get('sockets')}｜已腐化：{bool(item.get('corrupted'))}\n"
            f"固定詞綴：{', '.join(str(x) for x in (item.get('implicits') or [])) or '無'}\n"
            f"顯性詞綴：\n" + ("\n".join(mods_lines) or "無") + "\n"
            + (f"使用者特別關注詞綴：\n" + "\n".join(sel_lines) + "\n" if sel_lines else "")
            + "\n請回傳純 JSON 詞綴評估（絕對不可猜測價格數字）。"
        )
        parsed, used_provider, used_model = await _call_vision_json(
            system_prompt=_AI_MOD_REVIEW_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            image_pair=None,
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
        )
        verdict = str(parsed.get("tier_verdict") or "").strip()
        if not verdict:
            return None
        return {
            "tier_verdict": verdict,
            "sell_or_craft": str(parsed.get("sell_or_craft") or "建議開市集細查").strip(),
            "reason_zh": str(parsed.get("reason_zh") or "").strip(),
            "provider": used_provider,
            "model": used_model,
        }
    except Exception:
        return None


def _format_economy_quote_label(econ: dict[str, Any]) -> str:
    div_v = econ.get("divine")
    ex_v = econ.get("exalted")
    if div_v is not None and div_v >= 0.5:
        ex_part = f"（≈ {_fmt_price_num(ex_v)} E）" if ex_v else ""
        return f"約 {_fmt_price_num(div_v)} D{ex_part}"
    if ex_v is not None and ex_v > 0:
        div_part = f"（≈ {_fmt_price_num(div_v)} D）" if div_v and div_v >= 0.1 else ""
        return f"約 {_fmt_price_num(ex_v)} E{div_part}"
    return ""


async def direct_item_price_check(
    *,
    item: dict[str, Any],
    selected_mods: list[dict[str, Any]] | None = None,
    tolerance: float = 0.85,
    league: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Quick Mode-A price lookup: live EconomyService for Uniques/stackables, TradeAdvisor for Rares (no AI price guessing)."""
    active_league = await _resolve_active_league(league)
    name = str(item.get("name") or "").strip()
    name_en = str(item.get("name_en") or "").strip()
    base_en = str(item.get("base_type_en") or "").strip()
    base_zh = str(item.get("base_type_zh") or "").strip()
    item_class = str(item.get("item_class") or "").strip()
    rarity = str(item.get("rarity") or "Rare").strip()
    rarity_l = rarity.lower()
    ilvl = item.get("ilvl")

    query_name = (name_en or name) if rarity_l == "unique" else (base_en or base_zh or name_en or name)
    is_stackable = rarity_l in ("currency", "omen", "gem", "rune", "fragment") or any(
        k in item_class.lower() for k in ("currency", "omen", "rune", "soul core", "fragment", "gem")
    )

    # 1) Step A: Live poe2scout / poe.ninja market data for Uniques & stackables (never let AI guess)
    if rarity_l == "unique" or is_stackable:
        candidates = [name_en, name, base_en, base_zh] if rarity_l == "unique" else [base_en, name_en, name, base_zh]
        econ = await _lookup_economy_quote(
            candidates,
            active_league,
            category="unique" if rarity_l == "unique" else None,
        )
        if econ is not None:
            price_lbl = _format_economy_quote_label(econ)
            src_lbl = econ.get("source") or "poe.ninja / poe2scout"
            return {
                "ok": True,
                "league": active_league,
                "query_name": econ.get("name") or query_name,
                "engine": "economy_live",
                "trade_url": "",
                "sample_listings": [],
                "valuation": {
                    "recommended_exalted": econ.get("exalted"),
                    "estimated_divine": econ.get("divine"),
                    "p25_exalted": None,
                    "median_exalted": None,
                    "total_matches": 0,
                    "matched_filters": [],
                    "dropped_filters": [],
                    "relaxation_steps": 0,
                    "craft_verdict": "",
                    "price_basis": f"economy:{src_lbl}",
                },
                "ai_review": None,
                "currency_data": econ,
                "summary_zh": f"{econ.get('name') or query_name} 即時市價：{price_lbl}（來源：{src_lbl}，賽季：{active_league}）。",
                "raw_error": "",
            }

    # 2) Step B: Rares / Magic / Normal / unpriced Uniques -> TradeAdvisor.price_check_item
    clip_text = _build_poe2_clipboard_text(item, selected_mods)
    advisor_res = await _run_advisor_price_check(clip_text, active_league, tolerance)
    if isinstance(advisor_res, dict) and not advisor_res.get("error"):
        rec_ex = advisor_res.get("recommended_exalted")
        est_div = advisor_res.get("estimated_divine")
        p25_ex = advisor_res.get("p25_exalted")
        med_ex = advisor_res.get("median_exalted")
        matched = advisor_res.get("matched_filters") or []
        relax_steps = advisor_res.get("relaxation_steps") or 0
        total_matches = advisor_res.get("total_matches") or 0
        trade_url = str(advisor_res.get("trade_url") or "")
        listings = advisor_res.get("listings") or []

        if rec_ex is not None or listings:
            parts: list[str] = []
            if rec_ex is not None and rec_ex > 0:
                est_txt = f"約 {_fmt_price_num(rec_ex)} E"
                if est_div is not None and est_div >= 0.1:
                    est_txt += f"（≈ {_fmt_price_num(est_div)} D）"
                parts.append(f"{query_name or '該裝備'} 建議估價：{est_txt}（{active_league}）。")
            if p25_ex is not None and med_ex is not None and p25_ex > 0 and med_ex > 0:
                parts.append(f"P25～中位數區間：{_fmt_price_num(p25_ex)}～{_fmt_price_num(med_ex)} E。")
            if total_matches or matched:
                relax_note = "完全符合條件" if relax_steps == 0 else f"已自動放寬 {relax_steps} 次條件"
                parts.append(f"命中 {len(matched)} 條詞綴篩選（{relax_note}，共 {total_matches} 筆直購）。")
            if advisor_res.get("craft_verdict"):
                parts.append(f"判斷：{advisor_res['craft_verdict']}。")

            return {
                "ok": True,
                "league": active_league,
                "query_name": query_name,
                "engine": "price_check_item",
                "trade_url": trade_url,
                "sample_listings": listings,
                "valuation": {
                    "recommended_exalted": rec_ex,
                    "estimated_divine": est_div,
                    "p25_exalted": p25_ex,
                    "median_exalted": med_ex,
                    "total_matches": total_matches,
                    "matched_filters": matched,
                    "dropped_filters": advisor_res.get("dropped_filters") or [],
                    "relaxation_steps": relax_steps,
                    "craft_verdict": advisor_res.get("craft_verdict") or "",
                    "price_basis": advisor_res.get("price_basis") or "",
                },
                "ai_review": None,
                "currency_data": None,
                "summary_zh": " ".join(parts),
                "raw_error": "",
            }
    elif isinstance(advisor_res, dict) and advisor_res.get("error"):
        err_msg = str(advisor_res["error"])
        ai_rev = await _review_item_mods_ai(
            item=item,
            selected_mods=selected_mods,
            league=active_league,
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
        )
        summary = "⚠️ 官方交易站目前阻擋雲端機房抓取即時掛單，不提供猜測價格；請看下方詞綴評估並點擊市集連結確認實際行情。"
        if ai_rev and ai_rev.get("reason_zh"):
            summary += f" {ai_rev['reason_zh']}"
        return {
            "ok": True,
            "league": active_league,
            "query_name": query_name,
            "engine": "mod_review_only",
            "trade_url": str(advisor_res.get("trade_url") or ""),
            "sample_listings": [],
            "valuation": None,
            "ai_review": ai_rev,
            "currency_data": None,
            "summary_zh": summary,
            "raw_error": err_msg,
        }

    # 3) Fallback: MCP currency/trade_link tools
    currency_data: Any = None
    trade_data: dict[str, Any] | None = None
    raw_error = ""
    trade_url = ""
    sample_listings: list[dict[str, Any]] = []
    summary_parts: list[str] = []

    if is_stackable and query_name:
        raw_c, is_err_c, _ = await invoke_mcp_tool(
            "full", "poe2_currency_price", {"item": query_name, "league": active_league}
        )
        if not is_err_c:
            currency_data = _safe_json_loads(raw_c)
            ex_val, ex_lbl = _extract_currency_rate_exalted(currency_data)
            if ex_lbl:
                summary_parts.append(f"{query_name} 即時行情：{ex_lbl}（{active_league}）")
        else:
            raw_error = str(raw_c)[:220]

        if not summary_parts:
            trade_data, t_err = await _fetch_trade_sample(
                {"base_type": query_name, "league": active_league, "fetch_sample": 5, "sort": "price_asc"}
            )
            if t_err and not raw_error:
                raw_error = t_err
    elif rarity_l == "unique" and (name_en or name):
        u_lookup = name_en or name
        trade_data, t_err = await _fetch_trade_sample(
            {"unique_name": u_lookup, "league": active_league, "fetch_sample": 5, "sort": "price_asc"}
        )
        if trade_data is None and (base_en or u_lookup):
            trade_data, t_err2 = await _fetch_trade_sample(
                {"base_type": base_en or u_lookup, "league": active_league, "fetch_sample": 5, "sort": "price_asc"}
            )
            raw_error = t_err2 or t_err
        elif t_err:
            raw_error = t_err
    else:
        args: dict[str, Any] = {
            "league": active_league,
            "fetch_sample": 5,
            "sort": "price_asc",
        }
        if base_en:
            args["base_type"] = base_en
        else:
            cat = _item_class_to_trade_category(item_class)
            if cat:
                args["category"] = cat
        if isinstance(ilvl, (int, float)) and not isinstance(ilvl, bool) and ilvl >= 78:
            args["min_ilvl"] = int(ilvl)
        trade_data, raw_error = await _fetch_trade_sample(args)

    if isinstance(trade_data, dict):
        trade_url = str(trade_data.get("trade_url") or trade_data.get("prefilled_url") or "").strip()
        sample_listings = _normalize_sample_listings(
            trade_data.get("sample_listings") or trade_data.get("listings")
        )
        if sample_listings:
            prices = [
                f"{l['price']} {l['currency']}".strip()
                for l in sample_listings
                if l.get("price") not in (None, "")
            ]
            if prices:
                summary_parts.append(
                    f"找到 {len(sample_listings)} 筆架上樣本（最低約 {prices[0]}，前段：{', '.join(prices[:3])}）。"
                )

    ai_rev: dict[str, Any] | None = None
    if not sample_listings and not currency_data:
        ai_rev = await _review_item_mods_ai(
            item=item,
            selected_mods=selected_mods,
            league=active_league,
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
        )
        summary_parts.insert(
            0,
            "⚠️ 官方交易站目前阻擋雲端機房抓取即時掛單，不提供猜測價格；請看下方詞綴評估並點擊市集連結確認實際行情。",
        )
        if ai_rev and ai_rev.get("reason_zh"):
            summary_parts.append(ai_rev["reason_zh"])

    if not summary_parts:
        summary_parts.append(
            f"暫時無法取得 {query_name or '該物品'} 的即時價格。"
            + (f" 原因：{raw_error[:140]}" if raw_error else "")
        )

    return {
        "ok": True,
        "league": active_league,
        "query_name": query_name,
        "engine": "mod_review_only" if ai_rev else "mcp_fallback",
        "trade_url": trade_url,
        "sample_listings": sample_listings,
        "valuation": None,
        "ai_review": ai_rev,
        "currency_data": currency_data,
        "summary_zh": " ".join(summary_parts),
        "raw_error": raw_error,
    }


_PANEL_PARSE_SYSTEM_PROMPT = """你是《流放之路 2》（Path of Exile 2）PS5 電視翻拍與遊戲截圖面板解析器。
請仔細辨識畫面中的遊戲面板（祭祀「恩賜之物」獎勵清單、靈魂之井三選一褻瀆詞綴、符文塑形／遠征／通貨清單），**只輸出合法的純 JSON 物件**（不要加任何前言、解釋或額外文字），格式如下：
{
  "panel_type": "ritual | well | rune | other",
  "summary_zh": "1-2 句台灣繁體中文整體判讀與優先拿取建議",
  "entries": [
    {
      "name_zh": "台灣繁體中文物品名稱",
      "name_en": "Official English Item Name",
      "kind": "currency | omen | unique | rune | fragment | rare | other",
      "stack": 1,
      "tribute_cost": 1200,
      "note_zh": "簡短補充（如底材、堆疊或詞綴亮點）"
    }
  ],
  "options": [
    {
      "index": 1,
      "side": "prefix | suffix | unknown",
      "tier_est": "T1",
      "text_zh": "台灣繁體中文褻瀆詞綴",
      "text_en": "Official English Mod",
      "rating": "S | A | B | C",
      "reason_zh": "簡短選擇理由與適用流派"
    }
  ]
}
規則：
- 若為**祭祀（恩賜之物）／符文塑形／通貨獎勵清單**，請把畫面上看得清楚的每個物品都填入 `entries`（`options` 留空陣列），並盡量給出正確的 `name_en` 方便查詢即時行情；看不清貢禮價格時 `tribute_cost` 填 `null`。
- 若為**靈魂之井三選一揭露面板**，`panel_type` 填 `"well"`，把 3 個選項填入 `options`（`entries` 留空陣列），依 PoE2 1.0 實戰價值給出 `S / A / B / C` 評級與原因。
- 若截圖顯示為簡體中文，請將中文欄位轉為台灣繁體中文。
"""


def _normalize_panel_result(raw: dict[str, Any], forced_mode: str = "auto") -> dict[str, Any]:
    mode_l = (forced_mode or "auto").strip().lower()
    raw_type = str(raw.get("panel_type") or "other").strip().lower()
    if mode_l in ("ritual", "well", "rune"):
        panel_type = mode_l
    elif raw_type in ("ritual", "well", "rune", "other"):
        panel_type = raw_type
    elif "well" in raw_type or "靈魂" in raw_type:
        panel_type = "well"
    elif "ritual" in raw_type or "祭祀" in raw_type:
        panel_type = "ritual"
    elif "rune" in raw_type or "符文" in raw_type:
        panel_type = "rune"
    else:
        panel_type = "well" if (raw.get("options") and not raw.get("entries")) else "other"

    entries_out: list[dict[str, Any]] = []
    for e in raw.get("entries") if isinstance(raw.get("entries"), list) else []:
        if not isinstance(e, dict):
            continue
        name_zh = str(e.get("name_zh") or "").strip()
        name_en = str(e.get("name_en") or "").strip()
        if not name_zh and not name_en:
            continue
        kind_raw = str(e.get("kind") or "other").strip().lower()
        if kind_raw not in ("currency", "omen", "unique", "rune", "fragment", "rare", "other"):
            kind_raw = "other"
        stack_raw = e.get("stack")
        stack_val = int(stack_raw) if isinstance(stack_raw, (int, float)) and not isinstance(stack_raw, bool) and stack_raw >= 1 else 1
        trib_raw = e.get("tribute_cost")
        trib_val = int(trib_raw) if isinstance(trib_raw, (int, float)) and not isinstance(trib_raw, bool) and trib_raw >= 0 else None
        entries_out.append(
            {
                "name_zh": name_zh,
                "name_en": name_en,
                "kind": kind_raw,
                "stack": stack_val,
                "tribute_cost": trib_val,
                "note_zh": str(e.get("note_zh") or "").strip(),
                "unit_exalted": None,
                "total_exalted": None,
                "price_label": "",
                "trade_url": "",
            }
        )

    options_out: list[dict[str, Any]] = []
    for idx, o in enumerate(raw.get("options") if isinstance(raw.get("options"), list) else [], 1):
        if not isinstance(o, dict):
            continue
        side_raw = str(o.get("side") or "unknown").strip().lower()
        if side_raw not in ("prefix", "suffix", "unknown"):
            side_raw = "prefix" if "pre" in side_raw or "前" in side_raw else (
                "suffix" if "suf" in side_raw or "後" in side_raw or "后" in side_raw else "unknown"
            )
        rating_raw = str(o.get("rating") or "B").strip().upper()[:1]
        if rating_raw not in ("S", "A", "B", "C"):
            rating_raw = "B"
        options_out.append(
            {
                "index": idx,
                "side": side_raw,
                "tier_est": str(o.get("tier_est") or "").strip(),
                "text_zh": str(o.get("text_zh") or "").strip(),
                "text_en": str(o.get("text_en") or "").strip(),
                "rating": rating_raw,
                "reason_zh": str(o.get("reason_zh") or "").strip(),
            }
        )

    return {
        "panel_type": panel_type,
        "summary_zh": str(raw.get("summary_zh") or "").strip(),
        "entries": entries_out,
        "options": options_out,
    }


async def analyze_panel_vision(
    *,
    image_data: str,
    mode: str = "auto",
    league: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """Mode-B: Parse PS5 TV photo/screenshot of Ritual, Well of Souls, or Rune panels and rank by live price."""
    image_pair = _parse_image_data_url(image_data)
    if image_pair is None:
        raise ValueError("請拍攝或上傳面板照片。")

    active_league = await _resolve_active_league(league)
    mode_hint_map = {
        "ritual": "祭祀（恩賜之物）獎勵面板",
        "well": "靈魂之井三選一褻瀆詞綴面板",
        "rune": "符文塑形／遠征／通貨清單面板",
        "auto": "請自動判斷是祭祀、靈魂之井三選一或符文塑形／通貨面板",
    }
    mode_key = (mode or "auto").strip().lower()
    hint_txt = mode_hint_map.get(mode_key, mode_hint_map["auto"])
    user_prompt = f"請辨識這張 PoE2 面板畫面（提示：{hint_txt}），只輸出純 JSON。"

    parsed, chosen_provider, used_model = await _call_vision_json(
        system_prompt=_PANEL_PARSE_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        image_pair=image_pair,
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
    )
    panel = _normalize_panel_result(parsed, forced_mode=mode_key)

    if panel["panel_type"] != "well" and panel["entries"]:
        sem = asyncio.Semaphore(3)
        priceable_kinds = {"currency", "omen", "rune", "fragment", "unique"}
        targets = [e for e in panel["entries"] if e["kind"] in priceable_kinds][:10]

        async def _price_entry(entry: dict[str, Any]) -> None:
            q_name = entry["name_en"] or entry["name_zh"]
            if not q_name:
                return
            async with sem:
                try:
                    if entry["kind"] == "unique":
                        econ = await _lookup_economy_quote(
                            [entry["name_en"], entry["name_zh"]],
                            active_league,
                            category="unique",
                        )
                        if econ is not None:
                            unit_ex = econ.get("exalted") or ((econ.get("divine") or 0) * 100.0)
                            if unit_ex and unit_ex > 0:
                                entry["unit_exalted"] = round(float(unit_ex), 2)
                                entry["total_exalted"] = round(float(unit_ex) * entry["stack"], 2)
                                entry["price_label"] = _format_economy_quote_label(econ) or f"約 {unit_ex:g} E"
                                return
                        t_data, _ = await _fetch_trade_sample(
                            {"unique_name": q_name, "league": active_league, "fetch_sample": 3, "sort": "price_asc"}
                        )
                        if isinstance(t_data, dict):
                            entry["trade_url"] = str(t_data.get("trade_url") or t_data.get("prefilled_url") or "").strip()
                            listings = _normalize_sample_listings(
                                t_data.get("sample_listings") or t_data.get("listings")
                            )
                            if listings:
                                amt = _to_float_safe(listings[0].get("price"))
                                cur = str(listings[0].get("currency") or "exalted").lower()
                                if amt is not None and amt > 0:
                                    unit_ex = amt * 100.0 if "div" in cur else amt
                                    entry["unit_exalted"] = round(unit_ex, 2)
                                    entry["total_exalted"] = round(unit_ex * entry["stack"], 2)
                                    cur_short = "D" if "div" in cur else ("E" if "ex" in cur else cur.upper()[:3])
                                    entry["price_label"] = f"最低 {amt:g} {cur_short}"
                    else:
                        raw_c, is_err_c, _ = await invoke_mcp_tool(
                            "full", "poe2_currency_price", {"item": q_name, "league": active_league}
                        )
                        if not is_err_c:
                            c_data = _safe_json_loads(raw_c)
                            ex_val, ex_lbl = _extract_currency_rate_exalted(c_data)
                            if ex_val is not None and ex_val > 0:
                                entry["unit_exalted"] = round(ex_val, 2)
                                entry["total_exalted"] = round(ex_val * entry["stack"], 2)
                                entry["price_label"] = ex_lbl or f"約 {ex_val:g} E"
                            if isinstance(c_data, dict) and c_data.get("trade_url"):
                                entry["trade_url"] = str(c_data["trade_url"]).strip()
                except Exception:
                    pass

        await asyncio.gather(*(_price_entry(e) for e in targets))
        for e in panel["entries"]:
            if not e["price_label"]:
                e["price_label"] = "待查 / 稀有裝備" if e["kind"] == "rare" else "無即時價格"

        panel["entries"].sort(
            key=lambda e: (1 if e["total_exalted"] is not None else 0, e["total_exalted"] or 0.0),
            reverse=True,
        )

    return {
        "ok": True,
        "league": active_league,
        "panel": panel,
        "provider": chosen_provider,
        "model": used_model,
    }


_UPDATE_STATUS_TTL_SEC = 900.0
_UPDATE_STATUS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


async def check_poe2brain_update(force: bool = False) -> dict[str, Any]:
    """Check upstream poe2brain version & patch freshness with a 15-minute cache."""
    now = time.monotonic()
    cached = _UPDATE_STATUS_CACHE.get("data")
    if (
        not force
        and cached is not None
        and (now - float(_UPDATE_STATUS_CACHE.get("ts") or 0.0)) < _UPDATE_STATUS_TTL_SEC
    ):
        return dict(cached)

    try:
        from poe2brain import __version__ as local_version
    except Exception:
        local_version = ""

    try:
        raw, is_err, _ = await invoke_mcp_tool("core", "poe2_status", {})
        parsed = _safe_json_loads(raw)
        if not is_err and isinstance(parsed, dict):
            upd = parsed.get("update") if isinstance(parsed.get("update"), dict) else {}
            result = {
                "ok": True,
                "version": str(parsed.get("version") or local_version),
                "patch": str(parsed.get("patch") or POE2_PATCH),
                "latest_version": str(upd.get("latest_version") or parsed.get("version") or local_version),
                "latest_poe2_patch": str(upd.get("latest_poe2_patch") or ""),
                "update_available": bool(upd.get("update_available", False)),
                "patch_outdated": bool(upd.get("patch_outdated", False)),
                "should_notify": bool(upd.get("should_notify", False)),
                "checked_at": str(upd.get("checked_at") or ""),
            }
            _UPDATE_STATUS_CACHE["ts"] = now
            _UPDATE_STATUS_CACHE["data"] = result
            return dict(result)
    except Exception:
        pass

    return {
        "ok": False,
        "version": local_version,
        "patch": POE2_PATCH,
        "latest_version": local_version,
        "latest_poe2_patch": "",
        "update_available": False,
        "patch_outdated": False,
        "should_notify": False,
        "checked_at": "",
    }
