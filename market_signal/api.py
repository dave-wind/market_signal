from __future__ import annotations

from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AwareDatetime, Field

from .backtest import backtest
from .engine import VERSION, analyze
from .research_controller import router
from .resource_store import ResourceUnavailable
from .context_provider import ProviderError
from .macro_collector import lifespan
from .models import AnalyzeRequest, BacktestRequest, Bundle, StrictModel
from .research_service import analysis_bundle as current_bundle
from .workflow import mcp_plan, normalize_mcp, screen
from .sentiment import normalize_us_symbol

app = FastAPI(title="Market Signal Research API", version="0.1.0", lifespan=lifespan,
              description="Read-only market regime, dynamic universe screening and single-symbol analysis. Scores are not probabilities.")

PACKAGE_DIR = Path(__file__).resolve().parent
app.mount("/assets", StaticFiles(directory=PACKAGE_DIR / "static"), name="research_assets")
app.include_router(router)


@app.exception_handler(ResourceUnavailable)
@app.exception_handler(ProviderError)
async def research_unavailable(request, exc):
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.get("/", include_in_schema=False)
@app.get("/macro", include_in_schema=False)
@app.get("/context", include_in_schema=False)
def old_dashboard():
    return RedirectResponse("/market", status_code=308)


@app.get("/signals", include_in_schema=False)
def old_signals(symbol: str | None = None):
    if symbol:
        try:
            return RedirectResponse("/stocks/" + normalize_us_symbol(symbol), status_code=308)
        except ValueError:
            pass
    return RedirectResponse("/stocks", status_code=308)


@app.get("/market", response_class=FileResponse, include_in_schema=False)
@app.get("/crypto", response_class=FileResponse, include_in_schema=False)
@app.get("/stocks", response_class=FileResponse, include_in_schema=False)
@app.get("/stocks/{symbol}", response_class=FileResponse, include_in_schema=False)
@app.get("/calendar", response_class=FileResponse, include_in_schema=False)
@app.get("/review", response_class=FileResponse, include_in_schema=False)
@app.get("/history", response_class=FileResponse, include_in_schema=False)
def dashboard():
    return FileResponse(PACKAGE_DIR / "static" / "app.html", media_type="text/html",
                        headers={"Cache-Control": "no-store"})


class AnalyzePayload(StrictModel):
    bundle: Bundle
    request: AnalyzeRequest


class ScreenRequest(StrictModel):
    symbols: list[str] = Field(default_factory=list, max_length=100)
    strategy: Literal["trend", "rebound"] = "trend"
    profile: Literal["technical", "quality"] = "quality"
    as_of: AwareDatetime | None = None
    limit: int = Field(default=10, ge=1, le=100)


class ScreenPayload(StrictModel):
    bundle: Bundle
    request: ScreenRequest


def checked(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(status_code=503, detail="Data provider unavailable; check the local snapshot or SDK configuration.") from exc


@app.get("/health")
def health():
    return {"status": "ok", "read_only": True, "model_version": VERSION}


@app.get("/v1/mcp-plan")
def plan(mode: Literal["market", "screen", "analyze"] = "screen", symbol: str | None = None,
         max_candidates: int = 40, profile: Literal["technical", "quality"] = "quality"):
    if not 1 <= max_candidates <= 100:
        raise HTTPException(422, "max_candidates must be between 1 and 100")
    return checked(mcp_plan, mode, symbol, max_candidates, profile)


@app.get("/v1/market")
def market(as_of: AwareDatetime | None = None):
    bundle = checked(current_bundle)
    result = checked(analyze, bundle, AnalyzeRequest(symbol="QQQ", as_of=as_of))
    return {"schema_version": "1.0", "as_of": result["as_of"], "mode": result["mode"],
            "market": result["market"], "data_quality": result["data_quality"],
            "decision": result["decision"], "research_status": result["research_status"],
            "actionable_now": result["actionable_now"], "model_version": VERSION}


@app.post("/v1/analyze")
def analyze_symbol(request: AnalyzeRequest):
    return checked(analyze, checked(current_bundle, request.symbol), request)


@app.get("/v1/analyze/{symbol}")
def analyze_get(symbol: str, strategy: Literal["trend", "rebound"] = "trend",
                profile: Literal["technical", "quality"] = "technical", as_of: AwareDatetime | None = None,
                view: Literal["full", "summary"] = "full"):
    request = checked(AnalyzeRequest, symbol=symbol, strategy=strategy, profile=profile, as_of=as_of)
    result = checked(analyze, checked(current_bundle, symbol), request)
    return result["explanation"] if view == "summary" else result


@app.post("/v1/analyze-payload")
def analyze_payload(payload: AnalyzePayload):
    return checked(analyze, payload.bundle, payload.request)


@app.post("/v1/screen")
def scan(request: ScreenRequest):
    # The MCP-driven path supplies its discovered universe via import-mcp.
    # No fixed ticker list is used as an implicit stock universe.
    bundle = checked(current_bundle)
    return checked(screen, bundle, request.symbols, request.strategy, request.profile, request.as_of, request.limit)


@app.post("/v1/screen-payload")
def scan_payload(payload: ScreenPayload):
    r = payload.request
    return checked(screen, payload.bundle, r.symbols, r.strategy, r.profile, r.as_of, r.limit)


@app.post("/v1/normalize-mcp")
def normalize(payload: dict):
    return checked(normalize_mcp, payload).model_dump(mode="json")


@app.post("/v1/backtest")
def historical(request: BacktestRequest):
    return checked(backtest, checked(current_bundle, request.symbol), request)
