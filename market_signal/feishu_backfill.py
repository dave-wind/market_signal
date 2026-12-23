"""Explicit Dave commands only. Never send chat text or a live quote to the replay model."""

import re
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256

from pydantic import AwareDatetime

from . import feishu_push as push
from . import rating_backfill as backfill
from . import research_jobs as jobs
from .evidence_contract import Contract
from .feishu_research import card
from .resource_store import committed_resource, read_resource

NOTICE = 'rating-backfill-notice/1.0/'
PERIODS = {'盘前': 'pre', '按需': 'query', '开盘': 'query', '收盘': 'close'}
STATES = {
    'available': '可补录',
    'missing': '无超时冻结包',
    'published': '已有正式版',
    'pending': '原研判尚未结束',
    'running': '补录中',
    'queued': '已排队',
    'retry_wait': '等待重试',
    'failed': '补录失败',
    'succeeded': '已补录',
}
HELP = [
    '例：补录 12月22日 收盘、补录 昨天、查看补录 2026-12-22。',
    '按纽约交易日查找超时资料。昨天按北京时间取日历日期。不指定场次时处理当日全部可补录的整批研判。',
    '仅供事后研究，不计入正式评级、验证或模拟组合。',
]
DATE = r'(?:昨天|前天|今天|最近|(?:20\d{2}[-年/])?\d{1,2}[-月/]\d{1,2}[日号]?|\d{1,2}[日号])'
COMMAND = re.compile(
    rf'(?:请|帮我|请帮我)?(?P<before>{DATE})?(?P<slot1>盘前|收盘|按需|开盘)?'
    rf'(?P<op>查看补录|查询补录|补录进度|补录结果|补录|补研)(?P<after>{DATE})?'
    r'(?P<slot2>盘前|收盘|按需|开盘)?(?:研判|评级)?(?P<check>结果|进度|状态)?[。！!]?'
)


class Notice(Contract):
    requested_at: AwareDatetime
    job_ids: list[str]


def parse(text, now):
    """Parse only an entire, unambiguous command. Bare requests open help."""
    q = re.sub(r'\s+', '', text)
    q = re.sub('补录一下', '补录', q)
    q = re.sub('的(?=盘前|收盘|按需|开盘|研判|评级|补录)', '', q)
    q = q.replace('查看补录结果', '查看补录').replace('查看补录进度', '查看补录')
    match = COMMAND.fullmatch(q)
    if not match or (match['before'] and match['after']) or (match['slot1'] and match['slot2']):
        raise ValueError('请单独发送一条补录命令，并写明日期。')
    spec = match['before'] or match['after']
    slot = PERIODS.get(match['slot1'] or match['slot2'])
    start = match['op'] in ('补录', '补研') and not match['check']
    if not spec:
        if start:
            raise ValueError('补录需要日期，例如“补录 昨天 收盘”。')
        return None, slot, False
    if spec == '最近':
        return None, slot, start
    today = now.astimezone(push.BJ).date()
    if spec in ('昨天', '今天', '前天'):
        day = today - timedelta(days={'昨天': 1, '今天': 0, '前天': 2}[spec])
    else:
        parts = [int(v) for v in re.findall(r'\d+', spec)]
        try:
            if len(parts) == 3:
                day = date(*parts)
            elif len(parts) == 2:
                day = date(today.year, *parts)
                if (day - today).days > 180:
                    day = day.replace(year=today.year - 1)
            else:
                day = today.replace(day=parts[0])

        except ValueError:
            raise ValueError('日期无效。') from None
    if day > today:
        raise ValueError('不能补录未来日期。')
    return day, slot, start


def summary(day, rows, keyword):
    lines = ['按纽约交易日 · 事后补研，不进正式评级、成绩单或模拟组合。']
    results = []
    for row in rows:
        job = row.get('job')
        state = job.status if job else row['state']
        desc = row['label'] + ' · ' + STATES[state]
        if state == 'succeeded':
            report = row.get('report') or backfill.result(job)
            results.append((row['label'], report))
            a = report.audit
            desc += f' #{job.result_revision} · 原包 #{report.task.source_revision} · 冻结 {report.frozen_at.astimezone(push.BJ):%m/%d %H:%M} · 补录 {report.generated_at.astimezone(push.BJ):%m/%d %H:%M} 北京'
            desc += f' · 日线至 {a.through}，复算 {a.checked} 个代码 × {a.sessions} 日'
            check = row.get('verification') or backfill.verification(report)
            if check['status'] == 'review':
                desc += ' · 最新核验有变化或缺口，请在网页核对'
            if check['status'] == 'unavailable':
                desc += ' · 后续日线比对暂缺'
            original_review = check.get('original_review', a.review)
            if original_review:
                desc += ' · 待核对 ' + ', '.join(original_review)
            if check['status'] == 'matched':
                desc += ' · 与同日日线核验一致'
            if a.gaps:
                desc += ' · ' + '、'.join(a.gaps)
        elif state == 'failed':
            desc += ' · ' + (job.error_message or '可再次发送补录命令')
        elif state == 'running':
            desc += f' · {job.progress}%'
        lines.append(desc)
    if any(x.get('job') and x['job'].status in jobs.ACTIVE for x in rows):
        lines.append(f'查看补录 {day} 可查进度。')
    if results:
        if len(results) > 1:
            first, last = results[0], results[-1]
            prior = {c.id: c.grade for c in first[1].cards}
            delta = [
                f'{c.name} {prior[c.id]}→{c.grade}'
                for c in last[1].cards
                if c.grade and prior.get(c.id) and c.grade != prior[c.id]
            ]
            lines.insert(
                1, f'{first[0]}至{last[0]} · ' + ('、'.join(delta[:8]) if delta else '可比标的无升降')
            )
        lines.append(
            '20 个交易日 · 大盘看 SPY 方向，其他标的相对 SPY。1 强烈看淡至 5 强烈看好，— 缺失，? 资料不足。'
        )
    payload = card(f'Dave 历史补录 · {day}', lines, keyword)
    if results:
        from .feishu_matrix import grade_cell

        # Use the same widths as the verified native matrix. Narrower cells were rejected by Feishu.
        columns = [{'name': 'symbol', 'display_name': '研究标的', 'data_type': 'text', 'width': '152px'}]
        data = {}
        for i, (label, report) in enumerate(results):
            field = f'p{i}'
            columns.append(
                {'name': field, 'display_name': label, 'data_type': 'options', 'width': '80px'}
            )
            for c in report.cards:
                row = data.setdefault(
                    c.id,
                    dict(symbol=push.text(c.name)[:10], **{f'p{j}': '—' for j in range(len(results))}),
                )
                row[field] = grade_cell(c.grade)
        order = sorted(data, key=lambda s: (s != jobs.ratings.MARKET, s))
        payload['card']['elements'].append(
            {
                'tag': 'table',
                'row_height': 'low',
                'freeze_first_column': True,
                'page_size': min(5, len(data)),
                'columns': columns,
                'rows': [data[s] for s in order],
            }
        )
    return payload


def handle(text, bot, now):
    """The caller has already authenticated the real mention, chat, sender, age and receipt."""
    if not re.search('补录|补研', text):
        return None
    try:
        day, period, start = parse(text, now)
        data = backfill.board(day)
        rows = [x for x in data['items'] if not period or x['period'] == period]
        if start:
            for row in rows:
                if row['state'] in ('available', 'failed'):
                    row['job'] = backfill.enqueue(data['day'], row['period'], retry=True)
        payload = summary(data['day'], rows, bot.keyword)
        if start and any(x['job'] and x['job'].status in jobs.ACTIVE for x in rows):
            ids = [x['job'].id for x in rows if x['job']]
            notice = Notice(requested_at=datetime.now(UTC), job_ids=ids)
            key = NOTICE + bot.app.identity() + '/' + sha256(''.join(ids).encode()).hexdigest()
            read_resource(key, lambda: notice.model_dump(mode='json'), Notice, None)
            payload['card']['elements'].extend(
                card('', ['任务结束后会在本群发送一份补录汇总。'])['card']['elements']
            )
        return payload
    except ValueError as exc:
        return card('Dave 历史补录', [str(exc)[:100], *HELP], bot.keyword)


def flush(bot):
    """Resumable group-only notifications. Web requests alone never produce messages."""
    prefix = NOTICE + bot.app.identity() + '/'
    with jobs.database() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT id,resource_key FROM msr_v1_resource WHERE resource_key LIKE %s '
            'AND first_seen_at_utc>=UTC_TIMESTAMP()-INTERVAL 1 DAY ORDER BY id DESC LIMIT 32',
            (prefix + '%',),
        )
        notices = cur.fetchall()
    for rid, k in notices:
        receipt = push.receipt(rid)
        if receipt and receipt.status != 'retry_wait':
            continue
        notice = Notice.model_validate(committed_resource(k, Notice, rid)[2])
        batch = [jobs.get_job(j) for j in notice.job_ids]
        if not batch or not all(
            isinstance(j.task, backfill.Task) and j.status in jobs.TERMINAL for j in batch
        ):
            continue
        day = batch[0].task.day
        rows = [{'label': backfill.SLOTS[j.task.period], 'job': j} for j in batch]
        payload = summary(day, rows, bot.keyword)
        deadline = notice.requested_at + timedelta(days=1)
        push.deliver_once(rid, bot, payload, lambda now, until=deadline: now >= until)
