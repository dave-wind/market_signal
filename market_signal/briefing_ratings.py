"""Point-in-time rating changes for scheduled briefings. Never run a rating job here."""

import logging
from datetime import UTC, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime

from . import ratings, watchlist
from .evidence_contract import Contract
from .market_context import NY
from .resource_store import ResourceUnavailable
from .sector_news import LABELS

BJ = ZoneInfo('Asia/Shanghai')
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


class Edition(Contract):
    revision: int
    available_at: AwareDatetime
    slot: str
    grades: dict[str, ratings.Grade | None]


class Panel(Contract):
    model_version: str
    baseline: str
    rows: list[Change]
    gaps: list[str]
    # None preserves the exact renderer of already issued cards. [] is a new card
    # for which there is no suitable history.
    trend: list[Edition] | None = None
    # Independent of the chart's seven-publication horizon. None for legacy snapshots.
    scheduled_ready: bool | None = None
    discovery: dict | None = None


def _last_delivery(period, cutoff):
    """Compare with what the group actually received, including its original membership."""
    if period not in PERIODS[1:]:
        return None
    from . import sector_digest, sector_schedule

    earlier = PERIODS[:PERIODS.index(period)]
    for sent_at, revision, earlier_period in sector_schedule.sent_briefings(earlier, cutoff):
        rid, report = sector_digest.read(revision)
        snap = report.snapshot
        panel = snap.rating_changes
        if (
            snap.cutoff <= sent_at
            and snap.cutoff.astimezone(NY).date() == cutoff.astimezone(NY).date()
            and snap.period == earlier_period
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
    limit = cutoff.astimezone(UTC).replace(tzinfo=None)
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
            s: Mark(grade=g, revision=rid, available_at=at.replace(tzinfo=UTC))
            for s, g, rid, at in cur.fetchall()
        }


def edition_ready(period, now):
    """Do not occupy the only worker while a scheduled rating is being prepared."""
    from .research_jobs import database

    limit = now.astimezone(UTC).replace(tzinfo=None)
    with database() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT 1 FROM msr_v1_rating_publication p JOIN msr_v1_rating_card c '
            'ON c.resource_revision=p.resource_revision AND c.symbol=%s '
            'WHERE p.eligible=1 AND p.model_version=%s AND p.research_date=%s AND p.slot=%s '
            'AND p.available_at<=%s AND p.indexed_at<=%s LIMIT 1',
            (ratings.MARKET, ratings.VERSION, now.astimezone(NY).date(), period, limit, limit),
        )
        return cur.fetchone() is not None


def history(cutoff, model, symbols):
    """The last seven market-wide publications, including intraday re-evaluations."""
    from .research_jobs import database

    limit = cutoff.astimezone(UTC).replace(tzinfo=None)
    sql = """SELECT b.resource_revision,b.available_at,b.slot,c.symbol,c.grade
           FROM (SELECT p.resource_revision,p.available_at,p.slot
                 FROM msr_v1_rating_publication p JOIN msr_v1_rating_card m
                   ON m.resource_revision=p.resource_revision AND m.symbol=%s
                 WHERE p.model_version=%s AND p.eligible=1 AND p.available_at<=%s AND p.indexed_at<=%s
                 ORDER BY p.available_at DESC,p.resource_revision DESC LIMIT 7) b
           JOIN msr_v1_rating_card c ON c.resource_revision=b.resource_revision
           ORDER BY b.available_at,b.resource_revision,c.symbol"""
    editions = {}
    with database() as conn, conn.cursor() as cur:
        cur.execute(sql, (ratings.MARKET, model, limit, limit))
        for rid, at, slot, symbol, grade in cur.fetchall():
            if rid not in editions:
                editions[rid] = Edition(
                    revision=rid, available_at=at.replace(tzinfo=UTC), slot=slot, grades={}
                )
            if symbol in symbols:
                editions[rid].grades[symbol] = grade
    return list(editions.values())


def with_trend(panel, cutoff):
    if panel.trend is not None or not panel.rows:
        return panel
    try:
        editions = history(cutoff, panel.model_version, {r.symbol for r in panel.rows})
    except (ResourceUnavailable, ValueError, OSError):
        log.warning('Briefing trend unavailable')
        return panel.model_copy(update={'trend': [], 'gaps': [*panel.gaps, '历史评级暂不可用']})
    return panel.model_copy(update={'trend': editions})


def freeze(period, cutoff, industries):
    if period not in PERIODS:
        return None
    gaps = []
    universe = [('sector', k, v['name']) for k, v in industries.items()]
    try:
        seen = set(industries)
        for x in watchlist.list_followed():
            if x.symbol not in seen:
                universe.append(('stock', x.symbol, x.name))
                seen.add(x.symbol)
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
    panel = with_trend(Panel(model_version=ratings.VERSION, baseline=label, rows=rows, gaps=gaps), cutoff)
    if period in ('pre', 'close'):
        try:
            panel.scheduled_ready = edition_ready(period, cutoff)
        except (ResourceUnavailable, ValueError, OSError):
            panel.gaps.append('同场评级状态暂时无法核对')
    if period in ('pre','mid'):
        # Optional display-only addition. The whole panel is excluded from model input.
        try:
            from .sector_discovery import brief_focus
            panel.discovery = brief_focus(period, cutoff)
        except Exception as exc:
            log.warning('Sector focus unavailable (%s)', type(exc).__name__)
    return panel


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
    """Render from the snapshot only. Keep the original layout for archived delivery hashes."""
    from .feishu_push import pct, text

    panel = snapshot.rating_changes
    if snapshot.period not in PERIODS or panel is None:
        return []

    def label(content):
        return {'tag': 'div', 'text': {'tag': 'lark_md', 'content': content}}

    if not panel.rows:
        return [label('**评级变化**　暂无可核验记录。')]
    if panel.trend is not None:
        return trend_sections(snapshot)
    cutoff = snapshot.cutoff.astimezone(NY)
    result = [
        label(f'**20 日评级变化**　对照 {text(panel.baseline)}'),
        {
            'tag': 'note',
            'elements': [
                {
                    'tag': 'plain_text',
                    'content': f'纽约 {cutoff:%m/%d %H:%M} 前可见 · {panel.model_version} · 沿用为同一版本，持平为新版本同档',
                }
            ],
        },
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
            line = {
                'symbol': f'{text(r.symbol.removesuffix(".US"))} · {text(r.name)[:12]}',
                'grade': f'{_grade(r.previous)} → {_grade(mark)}',
                'move': _change(r),
                'at': mark.available_at.astimezone(NY).strftime('%m/%d %H:%M') if mark else '—',
                'ref': f'#{mark.revision}' if mark else '—',
            }
            if group == 'sector':
                line['pct'] = pct(snapshot.industries[r.symbol].get('pct'))
            data.append(line)
        result.append(
            {
                'tag': 'table',
                'row_height': 'low',
                'page_size': min(len(data), 5),
                'freeze_first_column': True,
                'columns': [
                    {'name': k, 'display_name': n, 'data_type': t, 'width': w} for k, n, t, w in columns
                ],
                'rows': data,
            }
        )
    if panel.gaps:
        result.append(label('评级缺口　' + ' · '.join(panel.gaps)))
    return result


def _trend_chart(rows, editions):
    """Use discrete grades, never interpolate through unknown or missing publications."""
    if len(editions) < 2:
        return None
    candidates = []
    for r in rows:
        if not r.current or r.current.revision != editions[-1].revision:
            continue
        series = tuple(ed.grades.get(r.symbol) for ed in editions)
        if None in series or len(set(series)) < 2 or series[-1] != r.current.grade:
            continue
        last = max(i for i in range(1, len(series)) if series[i] != series[i - 1])
        candidates.append((abs(r.delta or 0), last, max(series) - min(series), r.symbol, r.name, series))
    # Two distinctive paths are readable even when the entire group has the same latest rating.
    selected = []
    for candidate in sorted(candidates, reverse=True):
        if selected:
            if candidate[-1] == selected[0][-1]:
                continue
            if not candidate[0] and sum(x != y for x, y in zip(candidate[-1], selected[0][-1])) < 2:
                continue
        selected.append(candidate)
        if len(selected) == 2:
            break
    if not selected:
        return None
    labels = [ed.available_at.astimezone(BJ).strftime('%m/%d\n%H:%M') for ed in editions]
    if len(set(labels)) != len(labels):
        labels = [f'#{ed.revision}' for ed in editions]
    values = []
    from .feishu_push import text

    for _, _, _, symbol, name, series in selected:
        legend = f'{text(name)[:7]} {text(symbol.removesuffix(".US"))}'
        values.extend(
            {'发布': label, '标的': legend, '档位': grade} for label, grade in zip(labels, series)
        )
    spec = {
        'type': 'line',
        'xField': '发布',
        'yField': '档位',
        'seriesField': '标的',
        'data': {'values': values},
        'color': ['#3066CC', '#CA651F'],
        'legends': {'visible': True, 'orient': 'bottom'},
        'axes': [
            {'orient': 'left', 'min': 1, 'max': 5, 'zero': False, 'nice': False, 'tick': {'tickStep': 1}},
            {'orient': 'bottom', 'label': {'autoRotate': False, 'autoHide': True}},
        ],
        'line': {'style': {'curveType': 'stepAfter', 'lineWidth': 2.5}},
        'point': {'visible': True, 'style': {'size': 5}},
    }
    return {'tag': 'chart', 'chart_spec': spec, 'aspect_ratio': '2:1', 'height': '174px', 'preview': True}


def trend_sections(snapshot):
    from .feishu_push import text

    panel = snapshot.rating_changes
    result = []

    def label(value):
        result.append({'tag': 'div', 'text': {'tag': 'lark_md', 'content': value}})

    def note(value):
        result.append({'tag': 'note', 'elements': [{'tag': 'plain_text', 'content': value}]})

    def ticker(r):
        return text(r.symbol.removesuffix('.US'))

    if panel.discovery and snapshot.period in ('pre','mid'):
        item=panel.discovery
        label('**'+('盘前重点' if snapshot.period=='pre' else '盘中新变化')+'　'+text(item['title'])+'**\n'
              +text(item['detail'])+'\n'+text(item['watch']))
        result.append({'tag':'hr'})

    editions = [e for e in panel.trend if e.available_at <= snapshot.cutoff]
    latest = editions[-1] if editions else None
    day = snapshot.cutoff.astimezone(NY).date()
    ready = panel.scheduled_ready if panel.scheduled_ready is not None else any(
        e.slot == snapshot.period and e.available_at.astimezone(NY).date() == day for e in editions
    )
    waiting = snapshot.period in ('pre', 'close') and not ready
    if waiting and (panel.scheduled_ready is False or not {'历史评级暂不可用','同场评级状态暂时无法核对'}.intersection(panel.gaps)):
        label(
            '**'
            + ('收盘' if snapshot.period == 'close' else '盘前')
            + '评级暂未入库**　以下为截止时已发布的评级'
        )
    up = sum((r.delta or 0) > 0 for r in panel.rows)
    down = sum((r.delta or 0) < 0 for r in panel.rows)
    if up or down:
        label(f'**20 日评级　↑ {up} 项上调　↓ {down} 项下调**')
    elif not any(r.delta is not None for r in panel.rows):
        label('**20 日评级**　暂无可比记录')
    elif all(_change(r) == '沿用' for r in panel.rows):
        label('**20 日评级未更新**　沿用上一版')
    else:
        label('**20 日评级**　可比标的无升降')
    source = f'对照 {text(panel.baseline)}'
    if latest:
        source += f' · #{latest.revision} 北京 {latest.available_at.astimezone(BJ):%m/%d %H:%M}'
    note(source)
    for group, title in [('sector', '行业板块'), ('stock', '关注股')]:
        rows = [r for r in panel.rows if r.group == group]
        if not rows:
            note(title + '暂无记录')
            continue
        rows.sort(key=lambda r: (-abs(r.delta or 0), r.symbol))
        moves = [r for r in rows if r.delta]
        stamps = []
        for r in moves[:5]:
            stamps.append(
                f'{"↑" if r.delta > 0 else "↓"} {text(r.name)[:7]} {r.previous.grade}→{r.current.grade}'
            )
        if not stamps:
            stamps.append('无升降' if any(r.delta is not None for r in rows) else '缺少对照')
        if len(moves) > 5:
            stamps.append(f'另有 {len(moves) - 5} 项调整')
        if group == 'stock':
            result.append({'tag': 'hr'})
        label(f'**{title}**　' + '　'.join(stamps))
        chart = _trend_chart(moves or rows, editions)
        if chart:
            result.append(chart)
        # Keep all current grades visible without repeating per-row timestamps.
        levels = []
        for grade in range(5, 0, -1):
            names = [ticker(r) for r in rows if r.current and r.current.grade == grade]
            if names:
                levels.append(
                    f'{grade}档  ' + ' · '.join(names[:16]) + (' 等' if len(names) > 16 else '')
                )
        if levels:
            label('\n'.join(levels))
        for status in ('资料不足', '无记录', '无对照'):
            items = [ticker(r) for r in rows if _change(r) == status]
            if items:
                note(status + '　' + '、'.join(items[:10]))
        exceptions = [
            f'{ticker(r)} #{r.current.revision}'
            for r in rows
            if r.current and latest and r.current.revision != latest.revision
        ]
        if exceptions:
            note('单独版本　' + '、'.join(exceptions[:8]))
        if len(rows) > 16:
            note(f'{title}共 {len(rows)} 项，完整清单见简报快照。')
    if editions:
        note(f'采样近 {len(editions)} 次评级发布（北京） · 1 强烈看淡，5 强烈看好')
    if panel.gaps:
        note('评级缺口　' + ' · '.join(panel.gaps))
    result.append({'tag': 'hr'})
    return result
