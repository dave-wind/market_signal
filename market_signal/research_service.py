"""Build page views from validated, committed MySQL observations."""
from datetime import datetime, time, timedelta, timezone
import json
from hashlib import sha256
import os
from pymysql import MySQLError

from . import economic_calendar, macro_series, research_models as model, sectors, sentiment, study
from .market_context import NY, ROOT, _price, build_market_context, create_provider, load_settings
from .context_provider import ProviderError
from .resource_store import ResourceUnavailable, read_resource
from .research_db import connect_from_env
from .models import Bundle
from . import providers
from .signal_validation import validation_summary


def _stamp(value):
    return datetime.fromisoformat(value)


def _live_deadline(data):
    """Never carry a saved trading signal past the exchange boundary or source expiry."""
    captured = _stamp(data["as_of"])
    local = captured.astimezone(NY)
    boundaries = (time(4), time(9, 30), time(13), time(13, 15), time(16), time(16, 15))
    cutoff = next((datetime.combine(local.date(), t, NY) for t in boundaries if t > local.time()),
                  datetime.combine(local.date() + timedelta(days=1), time.min, NY))
    settings = load_settings()
    limits = [cutoff]
    points = [q.get(s) for q in data.get("quotes", [])
              for s in ("regular", "pre_market", "post_market", "overnight")]
    detail = data.get("data", {})
    points.extend((detail.get("live_quote"), detail.get("vix")))
    if data.get("session") in ("regular", "pre_market"):
        points.extend(m for t in data["themes"] for m in t["members"])
        points.append(data["benchmark"])
    for point in points:
        if point and (point.get("freshness") == "fresh" or point.get("status") == "available") and point.get("as_of"):
            limits.append(_stamp(point["as_of"]) + timedelta(seconds=settings.quote_max_age_seconds))
    for point in [data.get("sentiment"), *data.get("supplementary", [])]:
        if point and point.get("freshness") == "fresh" and point.get("as_of"):
            age = {"cnn_fear_greed": settings.external_sources.cnn_max_age_seconds,
                   "fgscore_cnn_fear_greed": settings.external_sources.cnn_max_age_seconds,
                   "gold_spot_usd": settings.external_sources.gold_max_age_seconds}.get(
                       point.get("id"), settings.temperature_max_age_seconds)
            limits.append(_stamp(point["as_of"]) + timedelta(seconds=age))
    return min(limits)


def market_context():
    settings = load_settings()
    return read_resource("market-context:v2", lambda: build_market_context(settings, create_provider(settings)),
                         model.MarketContext, settings.cache_seconds, valid_until=_live_deadline)


def latest_quotes(symbols):
    """Bounded display quotes fetched on demand, outside the immutable research evidence store."""
    settings = load_settings()
    symbols = list(dict.fromkeys(sentiment.normalize_us_symbol(s) for s in symbols))
    if not 1 <= len(symbols) <= 40:
        raise ValueError("每次报价查询须为 1–40 个美股代码")
    issue = None
    try:
        rows = study.context_provider().quotes(symbols)
    except ProviderError:
        rows, issue = [], "行情服务暂不可用，请稍后刷新"
    now = datetime.now(timezone.utc)
    found = {row["symbol"]:row for row in rows}
    quotes = []
    for symbol in symbols:
        source = found.get(symbol) or {}
        candidates = []
        for session in ("regular","pre_market","post_market","overnight"):
            point = _price(source if session=="regular" else source.get(session), now, settings.quote_max_age_seconds)
            if point and point["last_price"] is not None:
                candidates.append((session,point))
        session, point = max(candidates, key=lambda item: _stamp(item[1]["as_of"]) if item[1]["as_of"]
                             else datetime.min.replace(tzinfo=timezone.utc), default=(None,{}))
        quotes.append(model.LatestQuote(symbol=symbol,session=session,**point,trade_status=source.get("trade_status"),
                      issue=issue or ("暂无可用报价" if not candidates else None)))
    return model.LatestQuotes(fetched_at=now, max_age_seconds=settings.quote_max_age_seconds,quotes=quotes)


def analysis_bundle(symbol=None):
    """Load the same versioned input bundle for the market, screen and backtest controllers."""
    driver = os.getenv("MARKET_SIGNAL_PROVIDER", "snapshot")
    if driver == "snapshot":
        path = providers.snapshot_path().resolve()
        stat = path.stat()
        revision = sha256(f"{path}:{stat.st_mtime_ns}:{stat.st_size}".encode()).hexdigest()
        key, ttl = "bundle:file:" + revision, None
        def load():
            bundle = providers.load_bundle(path)
            updated = path.stat()
            if (stat.st_mtime_ns, stat.st_size) != (updated.st_mtime_ns, updated.st_size):
                raise ResourceUnavailable("快照正在更新，请重试。")
            return bundle.model_dump(mode="json")
    else:
        key, ttl = f"bundle:{driver}:{symbol or 'market'}", load_settings().cache_seconds
        def load():
            return providers.current_bundle(symbol).model_dump(mode="json")
    data = read_resource(key, load, Bundle, ttl)
    return Bundle.model_validate(data)


def _calendar_deadline(data):
    captured = _stamp(data["as_of"])
    deadlines = [captured + timedelta(seconds=30)] if data.get("status") == "partial" else []
    for day in data["days"]:
        for event in day["events"]:
            at = _stamp(event["timestamp"])
            if at > captured:
                deadlines.append(at)
            elif event.get("actual") is None and captured - at <= timedelta(minutes=15):
                deadlines.append(captured + timedelta(seconds=30))
    return min(deadlines, default=None)


def calendar(start=None, weeks=None):
    settings = economic_calendar.calendar_settings()
    day = start or datetime.now(NY).date()
    if not 1901 <= day.year <= 2098:
        raise ValueError("日期超出日历支持范围")
    monday = day - timedelta(days=day.weekday())
    count = weeks if weeks is not None else settings["default_weeks"]
    if count not in (1, 2):
        raise ValueError("日历支持一周或两周")
    data = read_resource(f"calendar:v1:{monday}:{count}",
                         lambda: economic_calendar.build_calendar(study.context_provider(), monday, count, settings=settings),
                         model.EconomicCalendar, settings["cache_seconds"], valid_until=_calendar_deadline)
    from .calendar_analysis import enrich
    return enrich(data)


def macro():
    return read_resource("macro-series:v1", macro_series.get_macro_series, model.MacroData, 60)


def themes():
    return read_resource("sectors:v1", lambda: sectors.get_sectors(refresh=True), model.Sectors,
                         load_settings().cache_seconds, valid_until=_live_deadline)


def stock_reading(symbol, context=None):
    symbol = sentiment.normalize_us_symbol(symbol)
    return read_resource("stock:v1:" + symbol,
                         lambda: sentiment.query_stock_sentiment(symbol, context=context or market_context()),
                         model.StockSignal, load_settings().cache_seconds, valid_until=_live_deadline,
                         source_as_of=lambda row: _quote_time(row["data"].get("live_quote")))


def security_identity(symbol, provider):
    def fetch():
        return {**provider.security_metadata(symbol),"checked_at":datetime.now(timezone.utc).isoformat()}
    return read_resource("security-identity:v2:"+symbol,fetch,model.SecurityIdentity,86400,
        valid_until=lambda d:datetime.fromisoformat(d["checked_at"])+timedelta(
            seconds=86400 if d.get("kind")=="stock" else 300))


def _quote_time(quote):
    stamp = (quote or {}).get("as_of")
    return _stamp(stamp) if stamp else None


def methods():
    return read_resource("research-methods:v1", study.research_methods, model.ResearchMethods, 300)


def archived(key, path, schema):
    def load():
        return json.loads((ROOT / path).read_text(encoding="utf-8"))
    return read_resource(key, load, schema, None)


def pdf_reports():
    try:
        with connect_from_env() as conn, conn.cursor() as cur:
            cur.execute("SELECT payload_json FROM msr_v1_report WHERE file_sha256 IS NOT NULL "
                        "ORDER BY as_of_utc DESC, report_key")
            return {"version": 1, "reports": [json.loads(row[0]) for row in cur.fetchall()]}
    except (MySQLError, ValueError, OSError) as exc:
        raise ResourceUnavailable("研究报告数据库不可用。") from exc


def worker_status():
    def heartbeat():
        try:
            report = json.loads((ROOT / "work" / "observation_status.json").read_text(encoding="utf-8"))
            return {**report, "heartbeat_fresh": False}
        except (OSError, KeyError, ValueError):
            return {"state": "unknown", "heartbeat_fresh": False}
    result = read_resource("worker-heartbeat:v1", heartbeat, model.WorkerStatus, 15)
    stamp = result.get("updated_at")
    return {**result, "heartbeat_fresh": bool(stamp and 0 <= (datetime.now(timezone.utc) - _stamp(stamp)).total_seconds() < 180)}


def brief(symbol):
    symbol = sentiment.normalize_us_symbol(symbol)
    # Read slow-moving data first; price confirmation should use the newest available observations.
    schedule, series, board = calendar(), macro(), themes()
    context = market_context()
    stock = stock_reading(symbol, context)
    result = study.research_brief(stock, context, schedule, series)
    if symbol != context.get("news_symbol"):
        def fetch_news():
            rows, status = study.symbol_news(symbol)
            return {"news": rows, "status": status}
        news = read_resource("news:v1:" + symbol, fetch_news, model.SymbolNews, 60)
        result.update(news=news["news"], news_status=news["status"])
    try:
        with connect_from_env() as connection:
            validation = validation_summary(connection, stock)
    except (OSError, MySQLError):
        validation = validation_summary(None, stock)
    result["validation"] = validation.model_dump(mode="json")
    now = datetime.now(timezone.utc).isoformat()
    result.update(sectors=board, sample_theme_ids=[t["id"] for t in board["themes"]
                  if any(m["symbol"] == symbol for m in t["members"])],
                  methods_url="/v1/research/methods", assembled_at=now,
                  storage={"backend": "mysql", "read_at": now})
    return result
