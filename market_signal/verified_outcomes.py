"""Pure price eligibility and a read-only adapter for immutable daily validation inputs."""
from datetime import timezone
from functools import lru_cache

from . import ratings, price_quality, research_jobs as jobs
from .price_windows import complete_return
from .resource_store import committed_resource, ResourceNotFound, ResourceUnavailable
from .validation_models import ClosingSeries

VERSION = 'verified-outcomes/1.0'


def verify_window(closes, board, symbols, days):
    """Only the edges inside the requested exchange-calendar window matter."""
    for symbol in dict.fromkeys(symbols):
        series = closes.get(symbol, {})
        check = board.checks.get(symbol) if board else None
        if check is None:
            return 'missing_quality', symbol, None
        for day in days:
            if day in check.blocked_days or day in check.rejected:
                return 'disputed_close', symbol, day
            if day not in series:
                return 'missing_price', symbol, day
            if day not in check.pairs or day not in board.sessions:
                return 'missing_quality', symbol, day
        blocked = price_quality.disputed_edges(series, board, check)
        for day in days[1:]:
            if day in blocked:
                return 'disputed_edge', symbol, day
    return None


def measured(symbol, days, closes, board):
    ticker = 'SPY.US' if symbol == ratings.MARKET else symbol
    benchmark = 'SPY.US'
    gap = verify_window(closes, board, [ticker, benchmark], days)
    if gap:
        status, missing, day = gap
        return dict(status=status, affected_symbol=missing, affected_day=str(day) if day else None,
                    result_pct=None)
    pair = complete_return(closes[ticker], closes[benchmark], days)
    if pair is None:
        return dict(status='missing_price', result_pct=None)
    absolute, base = pair
    return dict(status='observed', absolute_pct=round(absolute, 4), benchmark_pct=round(base, 4),
                result_pct=round(absolute if symbol == ratings.MARKET else absolute-base, 4))


class Prices:
    """No refetch or latest-price fallback. Cache decoded inputs only within one request."""

    def __init__(self, revision, report):
        self.revision = revision
        self.report = report
        self.closes = {}
        self.board = None
        self.pins = {}
        self.load = lru_cache(maxsize=64)(self._load)
        self.archive = lru_cache(maxsize=8)(self._archive)
        if report.price_quality_revision:
            try:
                _, _, raw = price_quality.read_board(report.data_through, report.price_quality_revision)
            except (LookupError, ResourceNotFound):
                return
            board = price_quality.Board.model_validate(raw)
            if board.through != report.data_through or board.generated_at > report.generated_at:
                raise ResourceUnavailable('验证报告与收盘核验时点不匹配')
            self.board = board

    def _load(self, symbol):
        rid = self.report.source_price_revisions.get(symbol)
        if not rid:
            return
        with jobs.database() as conn, conn.cursor() as cur:
            cur.execute('SELECT resource_key,payload_sha256,first_seen_at_utc FROM msr_v1_resource WHERE id=%s', (rid,))
            row = cur.fetchone()
        if not row:
            return
        key, sha, seen = row
        if not key.startswith('validation-closes:v1:'+symbol+':') or seen.replace(tzinfo=timezone.utc)>self.report.generated_at:
            raise ResourceUnavailable('价格标的或入库时点与验证报告不符')
        item = ClosingSeries.model_validate(committed_resource(key, ClosingSeries, rid)[2])
        if (item.symbol != symbol or item.end != self.report.data_through or item.fetched_at > self.report.generated_at
                or key != f'validation-closes:v1:{symbol}:{item.start}:{item.end}'):
            raise ResourceUnavailable('价格序列与冻结报告不符')
        self.pins[symbol] = dict(revision=rid, sha256=sha)
        self.closes[symbol] = item.closes

    def _archive(self, due):
        """Read a date-specific frozen report as known at the original report time."""
        from .validation_models import ValidationBoard
        plan = self.report.plan
        suffix = '/'+plan.settings.protocol_version+'/'+plan.model_version+'/'+str(due)
        with jobs.database() as conn, conn.cursor() as cur:
            cur.execute("SELECT id,resource_key FROM msr_v1_resource WHERE resource_key LIKE %s "
                        "AND first_seen_at_utc<=%s ORDER BY id DESC LIMIT 1",
                        ('research-validation/%'+suffix, self.report.generated_at.astimezone(timezone.utc).replace(tzinfo=None)))
            row = cur.fetchone()
        if not row:
            return None
        rid, key = row
        saved = ValidationBoard.model_validate(committed_resource(key,ValidationBoard,rid)[2])
        if saved.plan != plan or saved.data_through != due or saved.generated_at>self.report.generated_at:
            return None
        return Prices(rid, saved)

    def for_dates(self, entry, due):
        if (self.board and self.board.sessions and entry < self.board.sessions[0]
                and due < self.report.data_through):
            # Batch old windows into 40-session ranges. A 20-session outcome plus
            # 39 later sessions fits in the 64-session frozen quality panel.
            cal=ratings.calendar()
            end=self.report.data_through
            distance=int(cal.sessions_distance(due,end))-1
            if distance>=40:
                anchor=cal.session_offset(end,-40*(distance//40)).date()
                saved=self.archive(anchor)
                if saved and saved.board and entry in saved.board.sessions and due in saved.board.sessions:
                    return saved
            return self.archive(due) or self
        return self

    def window(self, symbol, entry, due):
        cal = ratings.calendar()
        if entry > due or not cal.is_session(entry) or not cal.is_session(due):
            raise ValueError('收益窗口必须为有效交易日')
        days = list(cal.sessions_in_range(entry, due).date)
        refs = dict(validation_revision=self.revision, quality_revision=self.report.price_quality_revision,
                    version=VERSION, entry=str(entry), due=str(due))
        if due > self.report.data_through:
            return dict(**refs, status='pending', result_pct=None)
        reader = self.for_dates(entry, due)
        if reader is not self:
            return reader.window(symbol, entry, due)
        symbols = sorted({'SPY.US', 'SPY.US' if symbol == ratings.MARKET else symbol})
        for name in symbols:
            self.load(name)
        refs['prices'] = {k:self.pins.get(k) for k in symbols}
        return {**refs, **measured(symbol, days, self.closes, self.board)}
