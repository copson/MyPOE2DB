from __future__ import annotations

import hmac
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from poe2brain.config import POE2_PATCH, get_pob2_paths

import agent_bridge

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    agent_bridge.ensure_default_realm()
    await agent_bridge.get_tool_specs("core")
    await agent_bridge.get_tool_specs("full")
    yield


app = FastAPI(title="PoE2Brain Tablet Workbench", version="0.1.0", lifespan=lifespan)

if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _expected_access_key() -> str:
    return (os.getenv("APP_ACCESS_KEY") or "").strip()


def _google_client_id() -> str:
    return (os.getenv("GOOGLE_CLIENT_ID") or "").strip()


def _extract_request_access_key(request: Request) -> str:
    key = (request.headers.get("X-Access-Key") or "").strip()
    if key:
        return key
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _is_valid_access_key(provided: str, expected: str) -> bool:
    return bool(provided) and hmac.compare_digest(provided, expected)


@app.middleware("http")
async def access_key_guard(request: Request, call_next):
    expected = _expected_access_key()
    if not expected:
        return await call_next(request)

    path = request.url.path
    if (
        request.method == "OPTIONS"
        or path == "/"
        or path.startswith("/static/")
        or path in ("/api/health", "/api/auth/verify")
    ):
        return await call_next(request)

    if path.startswith("/api/"):
        provided = _extract_request_access_key(request)
        if not _is_valid_access_key(provided, expected):
            return JSONResponse(
                status_code=401,
                content={"detail": "此工作台已啟用存取密碼保護，請先輸入正確的存取密碼。"},
            )
    return await call_next(request)


class ChatRequest(BaseModel):
    message: str = Field(default="", max_length=500000)
    image_data: str | None = Field(default=None, max_length=12_000_000)
    session_id: str | None = None
    provider: str | None = None
    model: str | None = None
    profile: str = "core"
    realm: str | None = None
    league: str | None = None
    api_key: str | None = None
    base_url: str | None = None


class ItemParseRequest(BaseModel):
    image_data: str | None = Field(default=None, max_length=12_000_000)
    item_text: str | None = Field(default=None, max_length=20000)
    provider: str | None = None
    model: str | None = None
    api_key: str | None = None
    base_url: str | None = None


class ItemPriceRequest(BaseModel):
    item: dict[str, Any]
    selected_mods: list[dict[str, Any]] = Field(default_factory=list)
    tolerance: float = Field(default=0.85, ge=0.5, le=1.0)
    league: str | None = None
    provider: str | None = None
    model: str | None = None
    api_key: str | None = None
    base_url: str | None = None


class PanelPriceRequest(BaseModel):
    image_data: str = Field(..., min_length=16, max_length=12_000_000)
    mode: str = Field(default="auto", max_length=24)
    league: str | None = None
    provider: str | None = None
    model: str | None = None
    api_key: str | None = None
    base_url: str | None = None


class ResetRequest(BaseModel):
    session_id: str = Field(..., min_length=1)


class KnowledgeRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=300)
    limit: int = Field(default=8, ge=1, le=20)


class RegexRequest(BaseModel):
    archetypes: list[str] = Field(default_factory=lambda: ["ci"])
    avoid_keywords: list[str] = Field(default_factory=list)
    want_keywords: list[str] = Field(default_factory=list)


class PobAuditRequest(BaseModel):
    source: str = Field(..., min_length=4, max_length=500000)
    slot: str = Field(default="main", min_length=1, max_length=24)
    session_id: str | None = None


class PobImportRequest(BaseModel):
    source: str = Field(..., min_length=4, max_length=500000)
    slot: str = Field(default="main", min_length=1, max_length=24)
    session_id: str | None = None


class PobExportRequest(BaseModel):
    slot: str = Field(default="main", min_length=1, max_length=24)
    fmt: str = Field(default="ggg_json", min_length=2, max_length=32)
    session_id: str | None = None
    source: str | None = Field(default=None, max_length=500000)
    filename: str | None = Field(default=None, max_length=120)


class PobShareRequest(BaseModel):
    site: str = Field(default="pobb.in", min_length=2, max_length=32)
    slot: str = Field(default="main", min_length=1, max_length=24)
    session_id: str | None = None
    source: str | None = Field(default=None, max_length=500000)
    code: str | None = Field(default=None, max_length=500000)


class BaseInspectRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    ilvl: int = Field(default=82, ge=1, le=100)


class CraftPlanRequest(BaseModel):
    base: str = Field(..., min_length=1, max_length=120)
    target: list[str] = Field(..., min_length=1, max_length=6)
    ilvl: int = Field(default=82, ge=1, le=100)
    buy_exalted: float | None = Field(default=None, gt=0)
    league: str | None = None
    offline_prices: bool = False


class AuthVerifyRequest(BaseModel):
    access_key: str = Field(default="", max_length=256)


@app.get("/")
async def serve_index() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(index_path, headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
async def health() -> dict[str, Any]:
    realm = agent_bridge.ensure_default_realm()
    prov = agent_bridge.get_provider_status()
    core_tools = await agent_bridge.get_tool_specs("core")
    full_tools = await agent_bridge.get_tool_specs("full")
    default_league, leagues = await agent_bridge.get_live_leagues_info()
    return {
        "ok": True,
        "patch": POE2_PATCH,
        "pob2_ready": get_pob2_paths().is_ready,
        "realm": realm,
        "default_league": default_league,
        "leagues": leagues,
        "gemini_configured": prov.gemini_configured,
        "gemini_default_model": prov.gemini_default_model,
        "openai_configured": prov.openai_configured,
        "openai_default_model": prov.openai_default_model,
        "openai_base_url_set": prov.openai_base_url_set,
        "default_provider": prov.default_provider,
        "auth_required": bool(_expected_access_key()),
        "google_client_id": _google_client_id(),
        "tool_counts": {"core": len(core_tools), "full": len(full_tools)},
    }


@app.post("/api/auth/verify")
async def verify_auth(req: AuthVerifyRequest) -> dict[str, Any]:
    expected = _expected_access_key()
    if not expected or _is_valid_access_key(req.access_key.strip(), expected):
        return {"ok": True}
    raise HTTPException(status_code=401, detail="存取密碼錯誤，請重新輸入。")


@app.post("/api/chat")
async def chat_endpoint(req: ChatRequest) -> dict[str, Any]:
    session_id = (req.session_id or "").strip() or uuid.uuid4().hex
    if not req.message.strip() and not (req.image_data and req.image_data.strip()):
        raise HTTPException(status_code=400, detail="請輸入問題或上傳裝備圖片。")
    try:
        return await agent_bridge.chat(
            session_id=session_id,
            message=req.message.strip(),
            image_data=req.image_data,
            provider=req.provider,
            model=req.model,
            profile=req.profile,
            realm=req.realm,
            league=req.league,
            api_key=req.api_key,
            base_url=req.base_url,
        )
    except (agent_bridge.MissingApiKeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"呼叫模型或工具時發生錯誤：{type(exc).__name__}: {str(exc)[:400]}",
        ) from exc


@app.post("/api/tools/item-parse")
async def tools_item_parse(req: ItemParseRequest) -> dict[str, Any]:
    try:
        return await agent_bridge.parse_item_vision(
            image_data=req.image_data,
            item_text=req.item_text,
            provider=req.provider,
            model=req.model,
            api_key=req.api_key,
            base_url=req.base_url,
        )
    except (agent_bridge.MissingApiKeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"解析裝備失敗：{type(exc).__name__}: {str(exc)[:400]}",
        ) from exc


@app.post("/api/tools/item-price")
async def tools_item_price(req: ItemPriceRequest) -> dict[str, Any]:
    try:
        return await agent_bridge.direct_item_price_check(
            item=req.item,
            selected_mods=req.selected_mods,
            tolerance=req.tolerance,
            league=req.league,
            provider=req.provider,
            model=req.model,
            api_key=req.api_key,
            base_url=req.base_url,
        )
    except (agent_bridge.MissingApiKeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"查詢市集價格失敗：{type(exc).__name__}: {str(exc)[:400]}",
        ) from exc


@app.post("/api/tools/panel-price")
async def tools_panel_price(req: PanelPriceRequest) -> dict[str, Any]:
    try:
        return await agent_bridge.analyze_panel_vision(
            image_data=req.image_data,
            mode=req.mode,
            league=req.league,
            provider=req.provider,
            model=req.model,
            api_key=req.api_key,
            base_url=req.base_url,
        )
    except (agent_bridge.MissingApiKeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"解析面板失敗：{type(exc).__name__}: {str(exc)[:400]}",
        ) from exc


@app.post("/api/chat/reset")
async def reset_endpoint(req: ResetRequest) -> dict[str, Any]:
    agent_bridge.reset_session(req.session_id.strip())
    return {"ok": True}


@app.post("/api/tools/knowledge")
async def tools_knowledge(req: KnowledgeRequest) -> dict[str, Any]:
    return await agent_bridge.direct_knowledge_search(req.query, limit=req.limit)


@app.post("/api/tools/regex")
async def tools_regex(req: RegexRequest) -> dict[str, Any]:
    return await agent_bridge.direct_waystone_regex(
        archetypes=req.archetypes,
        avoid_keywords=req.avoid_keywords,
        want_keywords=req.want_keywords,
    )


@app.post("/api/tools/pob-audit")
async def tools_pob_audit(req: PobAuditRequest) -> dict[str, Any]:
    return await agent_bridge.direct_pob_audit(
        req.source,
        slot=req.slot,
        session_id=req.session_id,
    )


@app.post("/api/tools/pob-import")
async def tools_pob_import(req: PobImportRequest) -> dict[str, Any]:
    return await agent_bridge.direct_pob_import(
        req.source,
        slot=req.slot,
        session_id=req.session_id,
    )


@app.post("/api/tools/pob-export")
async def tools_pob_export(req: PobExportRequest) -> dict[str, Any]:
    return await agent_bridge.direct_pob_export(
        slot=req.slot,
        fmt=req.fmt,
        session_id=req.session_id,
        source=req.source,
        filename=req.filename,
    )


@app.post("/api/tools/pob-share")
async def tools_pob_share(req: PobShareRequest) -> dict[str, Any]:
    return await agent_bridge.direct_pob_share(
        site=req.site,
        slot=req.slot,
        session_id=req.session_id,
        source=req.source,
        code=req.code,
    )


@app.post("/api/tools/base")
async def tools_base(req: BaseInspectRequest) -> dict[str, Any]:
    return await agent_bridge.direct_inspect_base(req.name, ilvl=req.ilvl)


@app.post("/api/tools/craft-plan")
async def tools_craft_plan(req: CraftPlanRequest) -> dict[str, Any]:
    return await agent_bridge.direct_craft_plan(
        base=req.base,
        target=req.target,
        ilvl=req.ilvl,
        buy_exalted=req.buy_exalted,
        league=req.league,
        offline_prices=req.offline_prices,
    )


@app.get("/api/update-status")
async def update_status(force: bool = False) -> dict[str, Any]:
    return await agent_bridge.check_poe2brain_update(force=force)
