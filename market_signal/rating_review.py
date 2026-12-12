"""Daily market backfills and point-in-time checks of ratings actually saved in MySQL."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from statistics import mean
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, NonNegativeFloat, PositiveFloat, model_validator

from .market_context import NY
from .ratings import Edition, MARKET, calendar, is_production_version
from .research_db import connect_from_env, _serialize
from .resource_store import ResourceUnavailable, latest_resource, read_resource
from .validation_models import ClosingCapture


CAPTURE_KEY = "rating-daily:capture:"
DAY_KEY = "rating-daily:session:"
REVIEW_KEY = "rating-daily:last-review"
REVIEW_VERSION = "rating-daily-review/1.0"


class DailyBar(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    timestamp: AwareDatetime
    trade_session: Literal["Intraday"]
    open: PositiveFloat
    high: PositiveFloat
    low: PositiveFloat
    close: PositiveFloat
    volume: int = Field(ge=0)
    turnover: NonNegativeFloat

    @model_validator(mode="after")
    def consistent_prices(self):
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close) or self.low > self.high:
            raise ValueError("Inconsistent daily OHLC")
        return self


class DailyCapture(BaseModel):
    version: Literal[1]
    source: Literal["Longbridge MCP history_candlesticks_by_date"]
    period: Literal["day"]
    session: Literal["regular"]
    adjustment: Literal["forward"]
    currency: Literal["USD"]
    start: date
    end: date
    fetched_at: AwareDatetime
    bars: dict[str, list[DailyBar]]
    errors: list[dict]

    @model_validator(mode="after")
    def valid_sessions(self):
        cal = calendar()
        if self.start > self.end or self.errors or not self.bars:
            raise ValueError("Invalid or failed daily capture")
        expected = set(cal.sessions_in_range(self.start, self.end).date)
        if not expected or cal.session_close(self.end) > self.fetched_at:
            raise ValueError("Daily capture must end at a completed trading session")
        for symbol, rows in self.bars.items():
            if not symbol.endswith(".US"):
                raise ValueError("US symbols required")
            days = [r.timestamp.astimezone(NY).date() for r in rows]
            if len(days) != len(set(days)) or set(days) != expected or days != sorted(days):
                raise ValueError("Daily capture has missing, duplicate, or unexpected sessions")
        return self


class SessionData(BaseModel):
    session: date
    closed_at: AwareDatetime
    fetched_at: AwareDatetime
    capture_sha256: str
    bars: dict[str, DailyBar]


class FrozenRating(BaseModel):
    revision_id: int
    resource_key: str
    first_seen_at: AwareDatetime
    sha256: str
    same_key_revisions: int
    edition: Edition


class DayPerformance(BaseModel):
    date: date
    session: Literal["full", "half", "closed", "awaiting_close"]
    symbols: int
    saved_slots: list[str]
    daily_returns_pct: dict[str, float]


class OutcomeDay(BaseModel):
    date: date
    elapsed_sessions: int
    absolute_return_pct: float
    benchmark_return_pct: float
    result_pct: float


class CardReview(BaseModel):
    id: str
    name: str
    scope: Literal["market", "sector", "stock"]
    grade: int
    status: Literal["awaiting_entry", "awaiting_outcome", "in_progress", "matured"]
    entry_date: date
    due_date: date
    path: list[OutcomeDay]


class EditionReview(BaseModel):
    revision_id: int
    resource_key: str
    rating_sha256: str
    first_seen_at: AwareDatetime
    published_at: AwareDatetime
    slot: str
    model_version: str
    same_key_revisions: int
    cards: list[CardReview]
    grade_groups: list[dict]


class DailyReview(BaseModel):
    model_version: Literal["rating-daily-review/1.0"] = REVIEW_VERSION
    generated_at: AwareDatetime
    start: date
    end: date
    data_through: date
    capture_sha256: str
    symbols: int
    sessions: int
    first_same_slot_revision: Literal[True] = True
    entry_basis: str = "发布且保存后第一个常规收盘价，持有 20 个交易日"
    days: list[DayPerformance]
    editions: list[EditionReview]


def capture_digest(capture):
    return sha256(_serialize(capture.model_dump(mode="json")).encode()).hexdigest()


def import_daily(capture):
    """Validate the whole capture before writing immutable sessions and its source revision."""
    if capture.fetched_at > datetime.now(timezone.utc):
        raise ValueError("Capture fetch time is in the future")
    digest = capture_digest(capture)
    raw = capture.model_dump(mode="json")
    read_resource(CAPTURE_KEY+digest, lambda: raw, DailyCapture, None)
    days = list(calendar().sessions_in_range(capture.start, capture.end).date)
    by_date = {symbol:{bar.timestamp.astimezone(NY).date():bar for bar in rows} for symbol, rows in capture.bars.items()}
    for day in days:
        payload = SessionData(session=day, closed_at=calendar().session_close(day).to_pydatetime(),
                              fetched_at=capture.fetched_at, capture_sha256=digest,
                              bars={s:rows[day] for s,rows in by_date.items()}).model_dump(mode="json")
        read_resource(DAY_KEY+str(day)+":"+digest, lambda p=payload:p, SessionData, None,
                      source_as_of=lambda p:datetime.fromisoformat(p["closed_at"]))
    return {"capture_sha256":digest, "sessions":len(days), "symbols":len(capture.bars),
            "bars":sum(len(v) for v in capture.bars.values()), "data_through":str(capture.end)}


def frozen_ratings(start, end, *, earnings_symbol=None):
    """Keep the first revision of each daily edition. Trial model versions stay outside this cohort."""
    with connect_from_env() as conn, conn.cursor() as cur:
        sql = ("SELECT id,resource_key,first_seen_at_utc,payload_sha256,payload_json "
               "FROM msr_v1_resource r WHERE resource_key LIKE %s")
        args = ["rating/%"]
        if earnings_symbol:
            # Only original editions containing this issuer can establish an old EPS estimate.
            sql += (" AND first_seen_at_utc >= %s AND JSON_CONTAINS_PATH(payload_json,'one',%s)"
                    " AND NOT EXISTS (SELECT 1 FROM msr_v1_resource p WHERE p.resource_key=r.resource_key AND p.id<r.id)")
            args.extend((datetime.combine(start,datetime.min.time(),NY).astimezone(timezone.utc).replace(tzinfo=None),
                         '$.evidence.earnings.'+json.dumps(earnings_symbol)))
        cur.execute(sql+" ORDER BY id", tuple(args))
        found = {}
        counts = defaultdict(int)
        for rid, key, seen, digest, payload in cur.fetchall():
            counts[key] += 1
            if key in found:
                continue
            if sha256(payload.encode()).hexdigest() != digest:
                raise ResourceUnavailable("评级存档校验失败")
            edition = Edition.model_validate_json(payload)
            if not is_production_version(edition.model_version):
                continue
            day = edition.published_at.astimezone(NY).date()
            if start <= day <= end:
                found[key] = FrozenRating(revision_id=rid,resource_key=key,
                    first_seen_at=seen.replace(tzinfo=timezone.utc),sha256=digest,same_key_revisions=1,edition=edition)
        for key, row in found.items():
            row.same_key_revisions = counts[key]
        return list(found.values())


def first_entry(published_at, first_seen_at):
    available = max(published_at, first_seen_at)
    cal = calendar()
    session = cal.date_to_session(available.astimezone(NY).date(),direction="next")
    if cal.session_close(session) <= available:
        session = cal.next_session(session)
    return session.date()


def evaluate_editions(capture, records):
    """Evaluate one consistent price vintage. Intermediate observations remain explicitly in progress."""
    cal = calendar()
    prices = closing_prices(capture)
    benchmark = prices.get("SPY.US",{})
    blocked_edges = {s:set(days) for s,days in getattr(capture,"blocked_edges",{}).items()}
    reviews = []
    for saved in records:
        book = saved.edition
        entry = first_entry(book.published_at, saved.first_seen_at)
        due = cal.session_offset(entry, book.horizon).date()
        cards = []
        groups = defaultdict(list)
        for card in book.cards:
            if card.grade is None:
                continue
            ticker = "SPY.US" if card.id == MARKET else card.id
            series = prices.get(ticker,{})
            unsafe = blocked_edges.get(ticker,set()) | blocked_edges.get("SPY.US",set())
            path = []
            if entry in series and entry in benchmark:
                days = cal.sessions_in_range(entry,min(capture.end,due)).date if entry <= capture.end else []
                from .price_windows import change, verified_days
                for index, day in enumerate(verified_days(series,benchmark,days,blocked_edges=unsafe)):
                    absolute = change(series,entry,day)
                    base = change(benchmark,entry,day)
                    target = absolute if card.scope=="market" else absolute-base
                    path.append(OutcomeDay(date=day,elapsed_sessions=index,
                        absolute_return_pct=round(absolute,4),benchmark_return_pct=round(base,4),result_pct=round(target,4)))
            elapsed = path[-1].elapsed_sessions if path else 0
            status = ("matured" if path and path[-1].date==due else "in_progress" if elapsed
                      else "awaiting_outcome" if path else "awaiting_entry")
            cards.append(CardReview(id=card.id,name=card.name,scope=card.scope,grade=card.grade,status=status,
                                    entry_date=entry,due_date=due,path=path))
            if elapsed:
                groups[(card.scope,card.grade)].append(path[-1].result_pct)
        reviews.append(EditionReview(revision_id=saved.revision_id,resource_key=saved.resource_key,
            rating_sha256=saved.sha256,first_seen_at=saved.first_seen_at,published_at=book.published_at,
            slot=book.slot,model_version=book.model_version,same_key_revisions=saved.same_key_revisions,cards=cards,
            grade_groups=[{"scope":scope,"grade":grade,"n":len(vals),"mean_result_pct":round(mean(vals),4)}
                          for (scope,grade),vals in sorted(groups.items())]))
    return reviews


def build_review(capture, records, start, end):
    cal = calendar()
    all_prices = closing_prices(capture)
    slots = defaultdict(set)
    for row in records:
        slots[row.edition.published_at.astimezone(NY).date()].add(row.edition.slot)
    days=[]
    current = start
    while current<=end:
        count=0
        changes={}
        if cal.is_session(current):
            finished = cal.session_close(current) <= capture.fetched_at and current <= capture.end
            close = cal.session_close(current).tz_convert(NY).hour
            kind = ("half" if close==13 else "full") if finished else "awaiting_close"
            previous = cal.previous_session(current).date()
            for symbol, prices in all_prices.items():
                if current in prices:
                    count+=1
                    if previous in prices:
                        changes[symbol]=round(100*(prices[current]/prices[previous]-1),4)
        else:
            kind="closed"
        days.append(DayPerformance(date=current,session=kind,symbols=count,saved_slots=sorted(slots[current]),
                                   daily_returns_pct=changes))
        current+=timedelta(days=1)
    return DailyReview(generated_at=datetime.now(timezone.utc),start=start,end=end,data_through=capture.end,
                       capture_sha256=capture_digest(capture),symbols=len(all_prices),
                       sessions=sum(bool(d.symbols) for d in days),days=days,
                       editions=evaluate_editions(capture,records))


def save_review(capture, start, end):
    records = frozen_ratings(start,end)
    report = build_review(capture,records,start,end).model_dump(mode="json")
    from .resource_store import save_report
    saved = save_report(REVIEW_KEY,report,DailyReview)
    return saved


def closing_prices(capture):
    if isinstance(capture,ClosingCapture):return capture.closes
    return {symbol:{bar.timestamp.astimezone(NY).date():float(bar.close) for bar in rows}
            for symbol,rows in capture.bars.items()}


def latest_review():
    return latest_resource(REVIEW_KEY,DailyReview)
