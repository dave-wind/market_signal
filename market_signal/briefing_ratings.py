"""Point-in-time rating changes for scheduled briefings. Never run a rating job here."""

from datetime import timedelta, timezone
import logging
from typing import Literal

from pydantic import AwareDatetime

from . import ratings, watchlist
from .evidence_contract import Contract
from .market_context import NY
from .resource_store import ResourceUnavailable
from .sector_news import LABELS

PERIODS = ('pre', 'mid', 'late', 'close')
log = logging.getLogger('market_signal.briefing')


class Mark(Contract):
    revision: int
    grade: ratings.Grade | None
    available_at: AwareDatetime


class Change(Contract):
    symbol: str
    name: str
    group: Literal['sector', 'stock']
    current: Mark | None
    previous: Mark | None

    @property
    def delta(self):
        if (
            not self.current
            or not self.previous
            or self.current.grade is None
            or self.previous.grade is None
        ):
            return None
        return self.current.grade - self.previous.grade


class Panel(Contract):
    model_version: str
    baseline: str
    rows: list[Change]
    gaps: list[str]


def _last_delivery(period, cutoff):
    """Compare with what the group actually received, including its original membership."""
    if period == 'pre':
        return None
    from . import sector_digest, sector_schedule, feishu_push

    for job in sector_schedule.recent():
        if (
            job.status != 'succeeded'
            or job.task.period not in PERIODS
            or PERIODS.index(job.task.period) >= PERIODS.index(period)
            or job.task.day != cutoff.astimezone(NY).date()
            or not job.finished_at
            or job.finished_at > cutoff
        ):
            continue
        receipt = feishu_push.receipt(job.result_revision)
        if not receipt or receipt.status != 'sent' or receipt.at > cutoff:
            continue
        rid, report = sector_digest.read(job.result_revision)
        snap = report.snapshot
        panel = snap.rating_changes
        if (
            snap.cutoff <= cutoff
            and snap.period == job.task.period
            and panel
            and panel.model_version == ratings.VERSION
            and panel.rows
        ):
            return f'{LABELS[snap.period]} #{rid}', {r.symbol: r.current for r in panel.rows}
    return None


def _marks(symbols, cutoff, close_day=None):
    """Use the per-publication index, not the daily pointer that can move after cutoff."""
    from .research_jobs import database

    if not symbols:
        return {}
    limit = cutoff.astimezone(timezone.utc).replace(tzinfo=None)
    keys = ','.join(['%s'] * len(symbols))
    where = " AND p.research_date=%s AND p.slot='close'" if close_day else ''
    sql = f"""SELECT symbol,grade,resource_revision,available_at FROM (
              SELECT c.symbol,c.grade,p.resource_revision,p.available_at,
                     ROW_NUMBER() OVER (PARTITION BY c.symbol ORDER BY p.available_at DESC,p.resource_revision DESC) AS pos
              FROM msr_v1_rating_publication p JOIN msr_v1_rating_card c ON c.resource_revision=p.resource_revision
              WHERE p.eligible=1 AND p.model_version=%s AND p.available_at<=%s AND p.indexed_at<=%s
                AND c.symbol IN ({keys}) {where}) ranked WHERE pos=1"""
    args = (ratings.VERSION, limit, limit, *symbols)
    with database() as conn, conn.cursor() as cur:
        cur.execute(sql, args + (close_day,) if close_day else args)
        return {
            s: Mark(grade=g, revision=rid, available_at=at.replace(tzinfo=timezone.utc))
            for s, g, rid, at in cur.fetchall()
        }


def freeze(period, cutoff, industries):
    if period not in PERIODS:
        return None
    gaps = []
    universe = [('sector', k, v['name']) for k, v in industries.items()]
    try:
        universe.extend(('stock', x.symbol, x.name) for x in watchlist.list_followed())
    except ResourceUnavailable:
        gaps.append('关注名单暂不可用')
    symbols = sorted({s for _, s, _ in universe})
    try:
        current = _marks(symbols, cutoff)
        prior = _last_delivery(period, cutoff)
        if prior:
            label, previous = prior
        else:
            yesterday = cutoff.astimezone(NY).date() - timedelta(days=1)
            day = ratings.calendar().date_to_session(yesterday, direction='previous').date()
            label = f'{day} 正式收盘版'
            previous = _marks(symbols, cutoff, day)
    except (ResourceUnavailable, LookupError, ValueError, OSError) as exc:
        log.warning('Scheduled rating comparison unavailable (%s)', type(exc).__name__)
        return Panel(
            model_version=ratings.VERSION, baseline='', rows=[], gaps=[*gaps, '评级索引暂不可用']
        )
    rows = [
        Change(symbol=s, name=name, group=kind, current=current.get(s), previous=previous.get(s))
        for kind, s, name in universe
    ]
    return Panel(model_version=ratings.VERSION, baseline=label, rows=rows, gaps=gaps)


def _change(row):
    if not row.current:
        return '无记录'
    if row.current.grade is None:
        return '资料不足'
    if row.delta is None:
        return '无对照'
    if row.delta > 0:
        return [{'text': f'↑ 升{row.delta}档', 'color': 'green'}]
    if row.delta < 0:
        return [{'text': f'↓ 降{-row.delta}档', 'color': 'red'}]
    return '沿用' if row.previous.revision == row.current.revision else '持平'


def _grade(mark):
    if not mark:
        return '—'
    return str(mark.grade) if mark.grade else '?'


def sections(snapshot):
    """Yield one compact native table per group. All inputs are immutable at render time."""
    from .feishu_push import text, pct

    panel = snapshot.rating_changes
    if snapshot.period not in PERIODS or panel is None:
        return []

    def label(content):
        return dict(tag='div', text=dict(tag='lark_md', content=content))

    if not panel.rows:
        return [label('**评级变化**　暂无可核验记录。')]
    cutoff = snapshot.cutoff.astimezone(NY)
    result = [
        label(f'**20 日评级变化**　对照 {text(panel.baseline)}'),
        dict(
            tag='note',
            elements=[
                dict(
                    tag='plain_text',
                    content=f'纽约 {cutoff:%m/%d %H:%M} 前可见 · {panel.model_version} · 沿用为同一版本，持平为新版本同档',
                )
            ],
        ),
    ]
    for group, title in [('sector', '行业板块'), ('stock', '关注股')]:
        rows = [r for r in panel.rows if r.group == group]
        if not rows:
            if not panel.gaps:
                result.append(label(f'**{title}**　暂无标的'))
            continue
        rows.sort(key=lambda r: (-abs(r.delta or 0), r.delta is None, r.symbol))
        up = sum((r.delta or 0) > 0 for r in rows)
        down = sum((r.delta or 0) < 0 for r in rows)
        covered = sum(r.delta is not None for r in rows)
        lead = '　'.join(
            f'{text(r.symbol.removesuffix(".US"))} {_grade(r.previous)}→{_grade(r.current)}'
            for r in rows[:3]
            if r.delta
        )
        if up + down:
            summary = f'上调 {up} · 下调 {down}'
        elif not covered:
            summary = '暂无可比评级'
        elif all(_change(r) == '沿用' for r in rows):
            summary = '暂无新评级，沿用前版'
        else:
            summary = '可比标的无升降'
        result.append(
            label(f'**{title}**　{summary} · 可比 {covered}/{len(rows)}' + ('\n' + lead if lead else ''))
        )
        columns = [
            ('symbol', '研究标的', 'text', '152px'),
            ('grade', '前 → 现', 'text', '84px'),
            ('move', '变化', 'options', '98px'),
            ('at', '更新 · 纽约', 'text', '120px'),
            ('ref', '评级版本', 'text', '90px'),
        ]
        if group == 'sector':
            columns.append(('pct', 'ETF 涨跌', 'text', '96px'))
        data = []
        for r in rows:
            mark = r.current
            line = dict(
                symbol=f'{text(r.symbol.removesuffix(".US"))} · {text(r.name)[:12]}',
                grade=f'{_grade(r.previous)} → {_grade(mark)}',
                move=_change(r),
                at=mark.available_at.astimezone(NY).strftime('%m/%d %H:%M') if mark else '—',
                ref=f'#{mark.revision}' if mark else '—',
            )
            if group == 'sector':
                line['pct'] = pct(snapshot.industries[r.symbol].get('pct'))
            data.append(line)
        result.append(
            dict(
                tag='table',
                row_height='low',
                page_size=min(len(data), 5),
                freeze_first_column=True,
                columns=[dict(name=k, display_name=n, data_type=t, width=w) for k, n, t, w in columns],
                rows=data,
            )
        )
    if panel.gaps:
        result.append(label('评级缺口　' + ' · '.join(panel.gaps)))
    return result
