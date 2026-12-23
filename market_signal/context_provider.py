"""Read-only market data. Quote API transport is selected solely by the server."""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


class ProviderError(RuntimeError):
    """Safe to display without exposing CLI diagnostics or credentials."""


def _timestamp(value) -> str | None:
    try:
        text = str(value)
        if re.fullmatch(r"\d{10}|\d{13}", text):
            seconds = int(text) / (1000 if len(text) == 13 else 1)
            result = datetime.fromtimestamp(seconds, timezone.utc)
        else:
            result = datetime.fromisoformat(text)
        return result.isoformat() if result.tzinfo is not None else None
    except (ValueError, OSError, OverflowError):
        return None


def _number(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _session(row: dict) -> dict:
    last, previous = _number(row.get("last_done")), _number(row.get("prev_close"))
    return {
        "last_price": last if last and last > 0 else None,
        "prev_close": previous if previous and previous > 0 else None,
        "as_of": _timestamp(row.get("timestamp")),
    }


def _url(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        return value if parts.scheme in {"http", "https"} and parts.hostname else None
    except ValueError:
        return None


def _rows(value) -> list[dict]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ProviderError("invalid_longbridge_response")
    return value


@dataclass
class DailySample:
    closes: dict[date, float] = field(default_factory=dict)
    rejected: dict[date, str] = field(default_factory=dict)
    duplicates: int = 0
    undated: int = 0


def daily_basis_matches(row, symbol, adjustment):
    aliases = {"forward":{"forward","forwardadjust","1"}, "none":{"none","noadjust","0"}}
    return (row.get("symbol", symbol) == symbol and
            all(str(row[k]).lower() in aliases[adjustment] for k in ("adjust","adjustment","adjust_type") if k in row) and
            all(str(row[k]).lower() in ("intraday","regular","0") for k in ("session","trade_session") if k in row))


def clean_daily_rows(rows, symbol, start, end, adjustment):
    """Validate only fields present in the feed. Quarantine a disputed day in either row order."""
    sample = DailySample()
    signatures = {}
    eastern = ZoneInfo("America/New_York")
    for row in _rows(rows):
        label = row.get("time", row.get("timestamp"))
        stamp = _timestamp(label)
        try:
            day = datetime.fromisoformat(stamp).astimezone(eastern).date() if stamp else date.fromisoformat(label)
        except (TypeError, ValueError):
            sample.undated += 1
            continue
        if not start <= day <= end or day in sample.rejected:
            continue
        fields = {k: _number(row[k]) for k in ("open","high","low","close","volume","turnover") if k in row}
        close = fields.get("close")
        reason = None
        if not daily_basis_matches(row, symbol, adjustment):
            reason = "daily_basis_mismatch"
        elif not close or any(v is None or (v < 0 if k in ("volume","turnover") else v <= 0) for k,v in fields.items()):
            reason = "invalid_daily_price"
        elif (any(fields.get("high", v) < v or fields.get("low", v) > v
                  for k,v in fields.items() if k in ("open","high","low","close"))):
            reason = "invalid_daily_range"
        elif day in signatures:
            if signatures[day] == fields:
                sample.duplicates += 1
            else:
                reason = "conflicting_daily_closes"
        if reason:
            sample.rejected[day] = reason
            sample.closes.pop(day, None)
        else:
            sample.closes[day] = close
            signatures[day] = fields
    return sample


class LongbridgeProvider:
    def __init__(self, executable: str = "longbridge", timeout: float = 8):
        self.executable = executable
        self.timeout = timeout

    def sector_constituents(self, symbol: str):
        """Read a bounded public ETF disclosure, never a user's portfolio."""
        if not re.fullmatch(r"XL[A-Z]+\.US", symbol):
            raise ProviderError("invalid_sector_etf")
        return self._read(["constituent", symbol, "--limit", "10", "--format", "json"])

    def _read(self, args: list[str], *, request: dict | None = None, plain: bool = False):
        from .analysis_control import vendor_environment
        from .longbridge_gateway import transport
        if transport()=='sdk_hmac':
            raise ProviderError('terminal_disabled_in_sdk_mode')
        try:
            process = subprocess.run(
                [self.executable, *args],
                input=json.dumps(request) + "\n" if request else "",
                capture_output=True,
                env=vendor_environment(),
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except FileNotFoundError as exc:
            raise ProviderError("longbridge_cli_missing") from exc
        except subprocess.TimeoutExpired as exc:
            raise ProviderError("longbridge_timeout") from exc
        except OSError as exc:
            raise ProviderError("longbridge_cli_unavailable") from exc
        if process.returncode:
            reason=process.stderr.lower()
            if "auth login" in reason or "not authenticated" in reason:
                raise ProviderError("longbridge_login_required")
            if 'rate limit' in reason or 'too many requests' in reason:
                raise ProviderError('longbridge_rate_limit')
            if 'permission' in reason or 'not entitled' in reason:
                raise ProviderError('longbridge_permission')
            raise ProviderError("longbridge_request_failed")
        if plain:
            if len(process.stdout)>6_000_000:
                raise ProviderError("filing_text_size_limit")
            return process.stdout
        try:
            value = json.loads(process.stdout)
        except ValueError as exc:
            raise ProviderError("invalid_longbridge_response") from exc
        if request is None:
            return value
        if isinstance(value,dict) and value.get('error'):
            message=str(value['error']).lower()
            if '301604' in message or 'no quote access' in message or 'permission' in message:
                raise ProviderError('longbridge_permission')
        if not isinstance(value, dict) or value.get("id") != request["id"] or "result" not in value:
            raise ProviderError("longbridge_request_failed")
        return value["result"]

    def _quote_rpc(self, method: str, params: dict):
        # The CLI's presentation-oriented "quote --format json" drops the
        # regular-session timestamp. The raw SDK response preserves it.
        request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        from .longbridge_gateway import dispatch
        return dispatch(method,params,lambda:self._read(["serve"],request=request))

    def disclosed_shareholders(self, symbol: str) -> list[dict]:
        """Public security-level disclosure, including individuals appearing in the source."""
        from . import longbridge_public as public
        if public.enabled():return public.shareholders(symbol)
        data = self._read(["shareholder", symbol, "--sort", "owned", "--count", "12", "--format", "json"])
        return _rows(data.get("shareholder_list") if isinstance(data, dict) else None)[:12]

    def issuer_filings(self, symbol: str) -> list[dict]:
        from . import longbridge_public as public
        if public.enabled():return public.filings(symbol)
        return _rows(self._read(["filing", symbol, "--count", "12", "--format", "json"]))[:12]

    def filing_text(self, symbol: str, filing_id: str):
        from . import longbridge_public as public
        # The issuer source is already tried and URL-checked by filing_research.passages.
        if public.enabled():raise ProviderError('secondary_filing_copy_unavailable')
        if not re.fullmatch(r'[0-9]{1,24}', filing_id):
            raise ValueError('Invalid filing identity')
        return self._read(["filing", "detail", symbol, filing_id, "--format", "json"], plain=True)

    def quotes(self, symbols: list[str]) -> list[dict]:
        rows = self._quote_rpc("quote.quote", {"symbols": symbols})
        if not isinstance(rows, list):
            raise ProviderError("invalid_longbridge_response")
        result = []
        for row in rows:
            if not isinstance(row, dict) or row.get("symbol") not in symbols:
                continue
            quote = {"symbol": row["symbol"], "trade_status": row.get("trade_status"), **_session(row)}
            for key in ("pre_market", "post_market", "overnight"):
                extended = row.get(key + "_quote")
                observation = _session(extended) if isinstance(extended, dict) else None
                # The upstream can send a zero-filled struct for an empty session.
                quote[key] = observation if observation and observation["last_price"] else None
            result.append(quote)
        return result

    def security_metadata(self, symbol: str) -> dict:
        """Resolve identity first. The USMain board can contain both stocks and ETFs."""
        from . import longbridge_public as public
        try:
            rows = _rows(self._quote_rpc("quote.static_info", {"symbols": [symbol]}))
            source = "Longbridge quote.static_info"
        except ProviderError:
            if public.enabled():raise
            rows = _rows(self._read(["static",symbol,"--format","json"]))
            source = "Longbridge static CLI"
        row = next((item for item in rows if item.get("symbol") == symbol), None)
        if not row:
            raise LookupError(symbol)
        names = [row.get(k) for k in ("name_cn", "name_en","name") if row.get(k)]
        if not names:
            raise ProviderError("missing_security_identity")
        meta = {"symbol": symbol, "name": names[0], "name_en": row.get("name_en"),
                "exchange": row.get("exchange"), "board": row.get("board"),
                "currency": row.get("currency"), "source": source,
                "kind": "unverified", "classification_source": None}
        if any("ETF" in name.upper() for name in names):
            meta.update(kind="etf_unverified", classification_source="Longbridge security name")
            return meta
        if meta["board"] not in (None,"USMain"):
            return meta
        try:
            profile = public.company(symbol) if public.enabled() else self._read(["company", symbol, "--format", "json"])
        except ProviderError:
            return meta
        if not isinstance(profile, dict) or (profile.get("region"), profile.get("ticker")) != ("US", symbol[:-3]):
            return meta
        path = urlsplit(profile.get("icon") or "").path
        if path.startswith("/ticker/ETF/US/"):
            meta.update(kind="etf_unverified", classification_source="Longbridge company ETF category")
        elif (path.startswith("/ticker/ST/US/") and profile.get("company_name") and
              profile.get("market") and profile.get("profile") and profile.get("employees") not in (None, "", "0", 0)):
            meta.update(kind="stock", classification_source="Longbridge company stock category and operating profile")
        meta.update(business_profile=profile.get('profile'),sector=profile.get('sector'),category=profile.get('category'))
        return meta

    def temperature(self, market: str = "US") -> dict:
        if market not in ("US", "CN"):
            raise ProviderError("unsupported_temperature_market")
        row = self._quote_rpc("quote.market_temperature", {"market": market})
        if not isinstance(row, dict) or "temperature" not in row:
            raise ProviderError("invalid_longbridge_response")
        value = _number(row["temperature"])
        snapshot = {"value": value if value is not None and 0 <= value <= 100 else None,
                    "as_of": _timestamp(row.get("timestamp"))}
        for field in ("valuation", "sentiment"):
            component = _number(row.get(field))
            if component is not None and 0 <= component <= 100:
                snapshot[field] = component
        return snapshot

    def temperature_history(self, start: date, end: date) -> list[dict]:
        from .longbridge_gateway import transport
        if transport()=='sdk_hmac':
            rows=_rows(self._quote_rpc('quote.history_market_temperature',dict(market='US',start=str(start),end=str(end))))
        else:
            rows = _rows(self._read(["market-temp", "US", "--history", "--start", start.isoformat(),
                                     "--end", end.isoformat(), "--format", "json"]))
        history = []
        eastern = ZoneInfo("America/New_York")
        for row in rows:
            raw_time = row.get("time") or row.get('timestamp') or row.get('date')
            period = _timestamp(raw_time)
            if period:
                day = datetime.fromisoformat(period).astimezone(eastern).date()
            else:
                try:
                    day = date.fromisoformat(raw_time)
                except (ValueError, TypeError):
                    continue
            value = _number(row.get("temperature"))
            if start <= day <= end and value is not None and 0 <= value <= 100:
                # A daily period label does not establish the publication time.
                history.append({"date": day.isoformat(), "value": value,
                                "as_of": None, "period_timestamp": period})
        return sorted(history, key=lambda point: point["date"])

    def macro_page(self, start: date, end: date) -> dict:
        from . import longbridge_public as public
        if public.enabled():return public.calendar('macrodata',start,end)
        page_size = 100
        result = self._read(["finance-calendar", "macrodata", "--market", "US",
                             "--start", start.isoformat(), "--end", end.isoformat(),
                             "--star", "2", "--star", "3", "--count", str(page_size),
                             "--lang", "zh-CN", "--format", "json"])
        if not isinstance(result, dict) or not isinstance(result.get("list"), list):
            raise ProviderError("invalid_longbridge_response")
        # Above 100 the CLI pages internally without pacing. At 100 it can return
        # a full last group and no cursor. Overlap that date; the calendar deduplicates by event ID.
        groups = [g for g in result["list"] if isinstance(g, dict) and isinstance(g.get("infos"), list)]
        if not result.get("next_date") and sum(len(g["infos"]) for g in groups) >= page_size:
            last = max((date.fromisoformat(g["date"]) for g in groups if g.get("date")), default=start)
            if last < end:
                result["next_date"] = last.isoformat()
        return result

    def trading_days(self, start: date, end: date) -> dict:
        calendar = {"trading_days": set(), "half_trading_days": set()}
        cursor = start
        # Longbridge rejects long ranges with error 301600 (too many query days).
        while cursor <= end:
            stop = min(cursor + timedelta(days=30), end)
            from .longbridge_gateway import transport
            if transport()=='sdk_hmac':
                result=self._quote_rpc('quote.trading_days',dict(market='US',start=str(cursor),end=str(stop)))
            else:
                result = self._read(["trading", "days", "US", "--start", cursor.isoformat(),
                                     "--end", stop.isoformat(), "--format", "json"])
            for key, days in calendar.items():
                if not isinstance(result, dict) or not isinstance(result.get(key), list):
                    raise ProviderError("invalid_longbridge_response")
                try:
                    chunk = (date.fromisoformat(day) for day in result[key])
                    days.update(day.isoformat() for day in chunk if cursor <= day <= stop)
                except (ValueError, TypeError) as exc:
                    raise ProviderError("invalid_longbridge_response") from exc
            cursor = stop + timedelta(days=1)
        return {key: sorted(days) for key, days in calendar.items()}

    def daily_close_sample(self, symbol: str, start: date, end: date, adjustment: str, *, required=()) -> DailySample:
        """Regular-session US closes, keyed by the source bar's New York date."""
        if (adjustment not in ("none", "forward") or end < start or
                not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]*\.US", symbol)):
            raise ValueError("Invalid daily close request")
        from .longbridge_gateway import transport
        if transport()=='sdk_hmac':
            rows=_rows(self._quote_rpc('quote.history_candlesticks_by_date',dict(symbol=symbol,start=str(start),
                             end=str(end),period='day',session='intraday',adjust=adjustment)))
        else:
            rows = _rows(self._read(["kline", "history", symbol, "--start", start.isoformat(),
                                     "--end", end.isoformat(), "--period", "day", "--session", "intraday",
                                     "--adjust", adjustment, "--format", "json"]))
        sample = clean_daily_rows(rows, symbol, start, end, adjustment)
        if set(required) - sample.closes.keys():
            # One bounded read of raw API candles can recover a date-range endpoint hole.
            # Re-run the same cleaner on both feeds: overlap disagreements stay quarantined.
            try:
                recent = _rows(self._quote_rpc('quote.candlesticks', {
                    'symbol': symbol, 'period': 'day', 'count': min(1000, max(100, (datetime.now(timezone.utc).date()-start).days)),
                    'adjust': adjustment, 'session': 'intraday'}))
                sample = clean_daily_rows([*rows, *recent], symbol, start, end, adjustment)
            except ProviderError:
                pass
        return sample

    def daily_closes(self, symbol: str, start: date, end: date, adjustment: str) -> dict[date, float]:
        sample = self.daily_close_sample(symbol, start, end, adjustment)
        if sample.undated:
            raise ProviderError("invalid_daily_bar_date")
        if "conflicting_daily_closes" in sample.rejected.values():
            raise ProviderError("conflicting_daily_closes")
        return sample.closes

    def action_calendar(self, kind, symbols, start, end):
        """A bounded, ticker-filtered calendar. Never treat a truncated feed as exhaustive."""
        if kind not in ("split","dividend") or not 1 <= len(symbols) <= 10:
            raise ValueError("Invalid corporate action request")
        args = ["finance-calendar", kind, "--market", "US", "--start", start.isoformat(),
                "--end", end.isoformat(), "--count", "100", "--lang", "en", "--format", "json"]
        for symbol in symbols:
            args.extend(["--symbol", symbol])
        from . import longbridge_public as public
        direct=public.enabled()
        raw = public.calendar(kind,start,end,symbols) if direct else self._read(args)
        if not isinstance(raw, dict):
            raise ProviderError("invalid_action_calendar")
        groups = _rows(raw.get("list"))
        events = []
        count = 0
        for group in groups:
            try:
                day = date.fromisoformat(group["date"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ProviderError("invalid_action_calendar") from exc
            rows = _rows(group.get("infos"))
            count += len(rows)
            if start <= day <= end:
                for row in rows:
                    if row.get("symbol") in symbols and row.get("type") == kind:
                        events.append((day, row))
        cursor = raw.get("next_date")
        complete = (direct or count < 100) and (not cursor or str(cursor) > end.isoformat())
        return events, complete

    def quarter_hour_history(self, symbol, end):
        """Read completed OHLCV windows, including overnight, with exchange session labels."""
        from .event_store import digest
        from .turning_points import Bar, INTERVAL
        if (not re.fullmatch(r'[A-Z0-9][A-Z0-9.-]*\.US', symbol) or end.utcoffset() is None
                or end > datetime.now(timezone.utc) or end.minute % 15 or end.second or end.microsecond):
            raise ValueError('无效的 15 分钟行情窗口')
        cursor = (end-timedelta(minutes=1)).astimezone(ZoneInfo('America/New_York'))
        body = {'symbol':symbol, 'period':15, 'adjust_type':0, 'query_type':1, 'trade_session':100,
                'offset_request':{'direction':0, 'date':cursor.strftime('%Y%m%d'), 'minute':cursor.strftime('%H%M'), 'count':960}}
        raw = self._quote_rpc('api.post', {'path':'/quote/history-candlesticks','body':body})
        if not isinstance(raw,dict) or raw.get('symbol') != symbol or raw.get('_truncated'):
            raise ProviderError('invalid_quarter_hour_response')
        rows = _rows(raw.get('candlesticks'))
        if len(rows) > 960:
            raise ProviderError('invalid_quarter_hour_count')
        phases = {0:'regular',1:'pre',2:'post',3:'overnight'}
        bars = {}
        for row in rows:
            stamp = _timestamp(row.get('timestamp'))
            start = datetime.fromisoformat(stamp).astimezone(timezone.utc) if stamp else None
            if start is None or start.minute % 15 or start.second or start.microsecond or start+INTERVAL > end:
                raise ProviderError('invalid_quarter_hour_timestamp')
            phase = phases.get(row.get('trade_session'))
            o,h,l,c,v = [_number(row.get(k)) for k in ('open','high','low','close','volume')]
            if phase is None or None in (o,h,l,c,v) or not 0 < l <= min(o,c) <= max(o,c) <= h or v < 0 or not v.is_integer():
                raise ProviderError('invalid_quarter_hour_bar')
            bar = Bar(start=start, phase=phase, open=o, close=c, volume=int(v))
            if start in bars and bars[start] != bar:
                raise ProviderError('conflicting_quarter_hour_bars')
            bars[start] = bar
        return bars, digest(rows)

    def minute_bars(self, symbol: str, day: date):
        """Bounded, cursor-checked all-session pages using the CLI's existing login."""
        from .event_store import digest
        from .minute_models import MinuteBar, MinuteSeries
        from datetime import time
        if not re.fullmatch(r'[A-Z0-9][A-Z0-9.-]*\.US', symbol):
            raise ValueError('Invalid minute price symbol')
        ny=ZoneInfo('America/New_York')
        beginning=datetime.combine(day,time(),ny).astimezone(timezone.utc)
        ending=datetime.combine(day+timedelta(days=1),time(),ny).astimezone(timezone.utc)
        if beginning>datetime.now(timezone.utc):raise ValueError('Cannot collect a future calendar date')
        cursor=min(ending-timedelta(minutes=1),datetime.now(timezone.utc).replace(second=0,microsecond=0))
        rows=[];pages=[];limited=True
        for _ in range(3):
            local=cursor.astimezone(ny)
            body={'symbol':symbol,'period':1,'adjust_type':0,'query_type':1,'trade_session':100,
                'offset_request':{'direction':0,'date':local.strftime('%Y%m%d'),'minute':local.strftime('%H%M'),'count':1000}}
            # This endpoint is a read-only quote query. The typed CLI offset wrapper
            # omits its clock/session arguments; the official HTTP query preserves them.
            raw=self._quote_rpc('api.post',{'path':'/quote/history-candlesticks','body':body})
            if not isinstance(raw,dict) or raw.get('symbol')!=symbol or raw.get('_truncated'):
                raise ProviderError('invalid_minute_page_identity')
            page=_rows(raw.get('candlesticks'))
            if len(page)>1000:raise ProviderError('unexpected_minute_response_size')
            normalized=[]
            for item in page:
                stamp=_timestamp(item.get('timestamp'))
                opened=datetime.fromisoformat(stamp).astimezone(timezone.utc) if stamp else None
                if opened is None or opened.second or opened.microsecond or opened>cursor:
                    raise ProviderError('invalid_minute_cursor')
                normalized.append({**item,'time':stamp,'volume':item.get('volume',0),
                    'session':{0:'Intraday',1:'Pre',2:'Post',3:'Overnight'}.get(item.get('trade_session',0))})
            pages.append({'requested_until':cursor.isoformat(),'rows':len(page),'sha256':digest(page)})
            rows.extend(item for item in normalized if beginning<=datetime.fromisoformat(item['time'])<ending)
            if not normalized or min(datetime.fromisoformat(item['time']) for item in normalized)<=beginning:
                limited=False;break
            cursor=min(datetime.fromisoformat(item['time']) for item in normalized)-timedelta(minutes=1)
        fetched_at = datetime.now(timezone.utc)
        sessions = {'Intraday': 'regular', 'Pre': 'pre', 'Post': 'post', 'Overnight': 'overnight'}
        bars, rejected, unfinished, invalid = {}, set(), 0, 0
        for row in rows:
            stamp = _timestamp(row.get('time'))
            opened = datetime.fromisoformat(stamp).astimezone(timezone.utc) if stamp else None
            close, session, volume = _number(row.get('close')), sessions.get(row.get('session')), _number(row.get('volume'))
            if opened is None or opened.second or opened.microsecond:
                raise ProviderError('invalid_minute_bar')
            if opened.astimezone(ZoneInfo('America/New_York')).date() != day:
                raise ProviderError('unexpected_minute_date')
            if opened + timedelta(minutes=1) > fetched_at:
                unfinished += 1
                continue
            if close is None or close <= 0 or session is None or volume is None or volume < 0 or not volume.is_integer():
                invalid += 1
                rejected.add(opened)
                bars.pop(opened, None)
                continue
            if opened in rejected:
                continue
            bar = MinuteBar(opened_at=opened, close=close, session=session, volume=int(volume))
            if opened in bars and bars[opened] != bar:
                raise ProviderError('conflicting_minute_bars')
            bars[opened] = bar
        return MinuteSeries(symbol=symbol, day=day, fetched_at=fetched_at, source_rows=sum(p['rows'] for p in pages),
            source_sha256=digest(pages), source_pages=pages,pagination_limited=limited,
            unconfirmed_bars=unfinished, invalid_bars=invalid, bars=[bars[t] for t in sorted(bars)])

    def policy_news(self) -> list[dict]:
        return self.search_news("美联储加息")

    def search_news(self, query: str) -> list[dict]:
        from . import longbridge_public as public
        if public.enabled():return public.search(query)
        return _rows(self._read(["news", "search", query, "--count", "20", "--lang", "zh-CN", "--format", "json"]))

    def macro_history(self, code, start, end):
        from . import longbridge_public as public
        if public.enabled():return public.macro_history(code,start,end)
        if not re.fullmatch(r"[0-9]{8}",code):
            raise ValueError("Invalid macro indicator code")
        raw=self._read(["macrodata",code,"--start",start.isoformat(),"--end",end.isoformat(),
                        "--limit","100","--format","json"])
        if not isinstance(raw,dict) or not isinstance(raw.get("data"),list) or raw.get("count",0)>len(raw["data"]):
            raise ProviderError("incomplete_macro_history")
        return {**raw,"data":[{**row,"release_at":_timestamp(row.get("release_at"))} for row in raw["data"]]}

    def quarterly_consensus(self, symbol):
        from . import longbridge_public as public
        if public.enabled():return public.consensus(symbol)
        return self._read(["consensus", symbol, "--format", "json"])

    def industry_name(self, symbol):
        from . import longbridge_public as public
        if public.enabled():return public.industry_name(symbol)
        raw = self._read(["institution-rating", symbol, "--industry-rank", "--count", "1",
                          "--lang", "zh-CN", "--format", "json"])
        return raw.get("industry_name") if isinstance(raw, dict) else None

    def earnings_consensus(self, symbol):
        raw = self.quarterly_consensus(symbol)
        if not isinstance(raw, dict) or raw.get("current_period") != "qf":
            return []
        quarters = []
        for item in raw.get("list", []):
            eps = next((d for d in item.get("details", []) if d.get("key") == "eps"), None)
            if eps and item.get("period_text"):
                quarters.append({"period":item["period_text"],"currency":raw.get("currency"),
                                 "estimate_eps_gaap":eps.get("estimate") or None,
                                 "actual_eps_gaap":eps.get("actual") if eps.get("is_released") else None})
        return quarters[:3]

    def company_financials(self,symbol):
        from . import longbridge_public as public
        if public.enabled():return public.financials(symbol)
        return self._read(['financial-report',symbol,'--kind','ALL','--report','qf','--format','json'])

    def valuation(self,symbol):
        from . import longbridge_public as public
        if public.enabled():return public.valuation(symbol)
        return self._read(['valuation',symbol,'--format','json'])

    def news_detail(self,identity):
        if not str(identity).isdigit():raise ProviderError('invalid_news_id')
        from . import longbridge_public as public
        row=public.news_detail(identity) if public.enabled() else self._read(['news','detail',str(identity),'--lang','zh-CN','--format','json'])
        if not isinstance(row,dict) or str(row.get('id'))!=str(identity):raise ProviderError('invalid_news_detail')
        for field in ('published_at','updated_at'):
            if field in row:row[field]=_timestamp(row[field])
        return {key:row.get(key) for key in ('id','title','body','description','url','published_at','updated_at','source','source_url','tickers','content_via') if row.get(key) is not None}

    def news(self, symbol: str, count: int = 10) -> list[dict]:
        if not re.fullmatch(r"\.?[A-Z0-9][A-Z0-9.-]*\.US", symbol) or not 1 <= count <= 50:
            raise ProviderError("invalid_news_request")
        from . import longbridge_public as public
        rows = public.news(symbol,count) if public.enabled() else _rows(self._read(["news", symbol, "--lang", "zh-CN", "--count", str(count),
                                 "--format", "json"]))
        return [
            {"title": row["title"], "published_at": _timestamp(row.get("published_at")),
             "url": _url(row.get("url")),
             **({"body":row.get("body") or row.get("content")} if isinstance(row.get("body") or row.get("content"),str) else {}),
             **({"id":str(row["id"])} if row.get("id") is not None else {}),
             **({"updated_at":_timestamp(row["updated_at"])} if row.get("updated_at") else {}),
             "source": row["source"] if isinstance(row.get("source"), str) and row["source"].strip()
             else "长桥资讯"}
            for row in rows[:count] if isinstance(row.get("title"), str) and row["title"].strip()
        ]
