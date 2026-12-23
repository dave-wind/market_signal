"""Small fixed research queries. No user-controlled endpoints or model execution."""

from datetime import date, datetime, timedelta, timezone
import json
import re

from . import feishu_push as push, ratings, sector_news
from .resource_store import committed_resource, ResourceUnavailable

HELP = [
    '可以连续提问，例如“现在夜盘哪个行业最强？”再问“为什么？”。每次请实际提及 Dave。发“换个话题”开始新对话。',
    '直接在群里选择 @dave 提问，通常每 10 秒检查，连续提问时每 3 秒检查。只发 @dave 可以再看这个菜单。',
    '评级矩阵 · 近 10 天行业评级、最近 5 个交易日的个股评级、苹果和特斯拉近两周评级变化。表格可翻页，最近日期在前。需要大图时加“发图片”。',
    '板块下钻 · 可以问“板块前三”“通信服务代表股”“哪些板块出现反转信号”或“代表股验证”。',
    '超时补录 · 有原包的整批研判会自动补录，跨日静默。发“补录进度”或“查看补录 2026-12-22”可查，旧场次可发“补录 昨天 收盘”。',
    '涨跌曲线 · 苹果和特斯拉近 20 个交易日走势。按同一组已核验的收盘价比较。',
    '市场与行情 · 最近大盘怎么样？美股什么时候开盘？NVDA 现在多少钱？',
    '个股与风险 · 苹果和特斯拉谁更强？英伟达的财报和估值？TSLA 短线趋势、评级历史、反证条件？',
    '行业与事件 · 哪些板块强？半导体新闻、AI 算力、电力能源、机器人、加密资产、农业天气。',
    '经济与验证 · 这周经济日历、利率和 VIX、模拟组合净值、大盘看得准吗、行业实验、下次推送。',
    '可以用中文名或美股代码。一次最多问三个问题，用问号或分号隔开。指定旧版可问“苹果 #15631”。研究评级不是上涨概率。',
]


def card(title, lines, keyword='美股研判'):
    title = push.text(keyword or '美股研判') + '｜' + push.text(title)
    return {
        'msg_type': 'interactive',
        'card': {
            'header': {'template': 'blue', 'title': {'tag': 'plain_text', 'content': title}},
            'elements': [
                {'tag': 'div', 'text': {'tag': 'plain_text', 'content': push.text(line)[:420]}}
                for line in lines
                if line
            ],
        },
    }


def rating_card(book, target, keyword='美股研判', *, review=False):
    c = next(c for c in book.cards if c.id == target)
    market = target == ratings.MARKET
    symbol = 'SPY.US' if market else target
    prices = (book.evidence.get('prices') or {}).get(symbol) or {}
    outlook = (['明显看跌 SPY', '偏向看跌 SPY', '暂时看不清 SPY 的涨跌方向', '偏向看涨 SPY', '明显看涨 SPY']
               if market else ['明显倾向跑输 SPY', '可能跑输 SPY', '暂时看不出和 SPY 谁更强', '可能跑赢 SPY', '明显倾向跑赢 SPY'])
    lines = [f'未来 {book.horizon} 个交易日，{outlook[c.grade-1]}（{c.grade}/5）。'
             if c.grade else '资料不足，暂时无法判断方向。']
    if prices.get('close') is not None:
        lines.append(
            f'{book.source_session} 常规收盘 {prices["close"]} 美元 · 近20日 {push.pct(prices.get("return_20d"))}'
        )
    if c.reasons:
        lines.append('为什么这么看' if c.grade else '还缺什么')
        lines.extend(c.reasons)
    lines.append('什么情况会改变判断 · ' + c.falsifier)
    lines.append(
        f'评级 #{book.revision_id} · {book.published_at.astimezone(push.BJ):%Y-%m-%d %H:%M} 北京时间 · 仅供研究'
    )
    return card(('个股新闻复评' if review else 'Dave 研判') + f' · {c.name} {symbol}', lines, keyword)


def menu(hint=''):
    return card('Dave 能做什么', [hint, *HELP])


def normalize_dates(query, now):
    """A Chinese calendar date must not be parsed as a duration such as 12 months."""
    def replace(match):
        y,m,d=match.groups()
        local=now.astimezone(push.BJ).date()
        try:
            day=date(int(y or local.year),int(m),int(d))
            if not y and (day-local).days>180:day=day.replace(year=local.year-1)
            if not y and (local-day).days>180:day=day.replace(year=local.year+1)
            return day.isoformat()
        except ValueError:
            return match[0]
    return re.sub(r'(?:(20\d\d)年)?(\d{1,2})月(\d{1,2})[号日]?',replace,query)


def _bj(stamp):
    value = datetime.fromisoformat(stamp) if isinstance(stamp, str) else stamp
    return value.astimezone(push.BJ).strftime('%Y-%m-%d %H:%M')


def _calendar(query, now):
    from . import research_service

    today = now.astimezone(push.BJ).date()
    start = today - timedelta(days=today.weekday())
    if '下周' in query:
        start += timedelta(days=7)
    elif '上周' in query:
        start -= timedelta(days=7)
    end = start + timedelta(days=7)
    if '今天' in query or '今日' in query or '明天' in query:
        start = today + timedelta(days=int('明天' in query))
        end = start + timedelta(days=1)
    # Fetch a fixed calendar only. Convert both day boundaries to Beijing time.
    view = research_service.calendar(start - timedelta(days=1), 2)
    lines = []
    for day in view['days']:
        for event in day['events']:
            stamp = datetime.fromisoformat(event['timestamp']).astimezone(push.BJ)
            if not start <= stamp.date() < end or event.get('importance', 0) < 2:
                continue
            value = event.get('actual')
            note = f'公布 {value}' if value is not None else ('待公布' if stamp > now else '实际值缺失')
            if event.get('estimate') is not None:
                note += ' · 预期 ' + str(event['estimate'])
            lines.append((stamp, event['importance'], f'{stamp:%m-%d %H:%M} · {event["title"]} · {note}'))
    if not lines:
        return card('Dave 经济日历', [f'{start} 起的查询区间暂无已收录的重要发布。'])
    top = sorted(lines, key=lambda x: (x[0] < now, -x[1], abs((x[0] - now).total_seconds())))[:8]
    return card(
        'Dave 经济日历',
        [
            f'北京时间 · 优先展示即将发布的重要事件 · {len(top)}/{len(lines)} 项',
            *[x[2] for x in sorted(top)],
        ],
    )


def _clock(now):
    times = sector_news.upcoming(now)
    trading_day = next(datetime.fromisoformat(x['at']).date() for x in times if x['period'] != 'weekly')
    cal = ratings.calendar()
    line = f'交易日 {trading_day} · 开盘 {_bj(cal.session_open(trading_day))} · 收盘 {_bj(cal.session_close(trading_day))}'
    return card(
        'Dave 交易与简报时间',
        [
            '以下均为北京时间，计划随交易所休市与提前收盘调整。',
            line,
            *[f'{x["label"]} · {_bj(x["at"])}' for x in times[:5]],
        ],
    )


def _macro():
    from .macro_assessment import KEY, MacroAssessment

    rid, _, data = committed_resource(KEY, MacroAssessment)
    fc = data.get('financial_conditions') or {}
    conditions = data['conditions']
    lines = [conditions.get(k) for k in ('ism_orders', 'inflation', 'policy')]
    lines.extend(
        f'{m["name"]} {m["value"]}{m["unit"]} · {fc.get("session_date")}'
        for m in fc.get('metrics', [])
        if m['symbol'] in ('US..VIX', 'BD.US10Y', 'BD.US2Y')
    )
    lines.append(f'宏观 #{rid} · 资料时点 {_bj(data["as_of"])} 北京时间')
    return card('Dave 宏观', lines)


def _symbols(query, book):
    aliases = {
        '英伟达': 'NVDA.US',
        '英维达': 'NVDA.US',
        '老黄': 'NVDA.US',
        '苹果': 'AAPL.US',
        '特斯拉': 'TSLA.US',
        '微软': 'MSFT.US',
        '美光': 'MU.US',
        '亚马逊': 'AMZN.US',
        '谷歌': 'GOOGL.US',
        '台积电': 'TSM.US',
        '英特尔': 'INTC.US',
        '博通': 'AVGO.US',
        '标普': 'SPY.US',
        '纳指ETF': 'QQQ.US',
    }
    aliases.update({c.name: c.id for c in book.cards if c.scope == 'stock' and c.name})
    found = [(query.index(k), v) for k, v in aliases.items() if k in query]
    ignore = {
        'AI',
        'ETF',
        'VIX',
        'CPI',
        'PCE',
        'PMI',
        'ISM',
        'EPS',
        'FOMC',
        'USD',
        'PE',
        'PB',
        'BTC',
        'ETH',
        'VS',
        'DAVE',
        'GDP',
        'A',
        'US',
    }
    for m in re.finditer(
        r'(?<![A-Z0-9.])(?:US\.)?([A-Z]{1,5}(?:\.[A-Z])?)(?:\.US)?(?![A-Z0-9.])', query.upper()
    ):
        sym = m[1] + '.US'
        if m[1] in ignore or (
            m[0] == m[1]
            and m[1]
            in {
                'WHAT',
                'SHOW',
                'ME',
                'HOW',
                'IS',
                'THE',
                'STOCK',
                'PRICE',
                'AND',
                'OR',
                'NEWS',
                'TODAY',
                'JSON',
                'PNG',
                'ABOUT',
            }
        ):
            continue
        found.append((m.start(), sym))
    return list(dict.fromkeys(sym for _, sym in sorted(found)))


def _news(query, symbols):
    from . import event_research

    if symbols:
        report = event_research.latest()
        events = [
            e
            for e in report['events']
            if set(e['subjects']).intersection(symbols) and not e.get('archival_only')
        ]
        lines = [
            f'{_bj(e["available_at"])} · {e["title"]}'
            for e in sorted(events, key=lambda x: x['available_at'], reverse=True)[:5]
        ]
        return card(
            'Dave 公司事件',
            [
                *(lines or ['最近的事件研究中没有匹配到公司事件。']),
                f'北京时间 · 按资料可用时点排列 · 研究截至 {report["through"]}',
            ],
        )
    cfg = sector_news.settings()
    rid, _, raw = committed_resource(sector_news.FEED, sector_news.Feed)
    feed = sector_news.Feed.model_validate(raw)
    topics = {
        t.id
        for t in cfg.topics
        if t.name in query
        or t.name[:2].lower() in query.lower()
        or any(k in query for k in ('芯片', '半导体') if t.id == 'chips')
        or any(k in query for k in ('电力', '能源') if t.id == 'power')
    }
    articles = [
        a
        for a in feed.articles
        if (not topics or topics.intersection(a.topics))
        and feed.scanned_at - timedelta(hours=24) <= a.published_at <= feed.scanned_at
    ][:5]
    lines = [
        f'{a.published_at.astimezone(push.BJ):%m-%d %H:%M} · {a.source} · {a.title}' for a in articles
    ]
    lines = lines or ['上次扫描前 24 小时内未匹配到标题。']
    lines.append(f'标题线索，未经独立核实 · 扫描 #{rid} · {_bj(feed.scanned_at)} 北京时间')
    return card('Dave 新闻', lines)


def _quotes(symbols):
    from .research_service import latest_quotes

    sessions = dict(regular='常规', pre_market='盘前', post_market='盘后', overnight='夜盘')
    lines = []
    for q in latest_quotes(symbols).quotes:
        if q.last_price is None or q.as_of is None:
            lines.append(q.symbol + ' · 暂无可用报价')
            continue
        age = ' · 较早行情' if q.freshness != 'fresh' else ''
        lines.append(
            f'{q.symbol} · {q.last_price} {q.currency} · {push.pct(q.change_pct)} · '
            f'{_bj(q.as_of)} {sessions.get(q.session, "时段未知")}{age}'
        )
    return card('Dave 最新成交', [*lines, '长桥只读报价 · 北京时间 · 休市期间保留上次成交时间'])


def _fundamentals(book, symbol):
    f = book.evidence.get('fundamentals', {}).get(symbol) or {}
    lines = []
    report = (f.get('financial_report') or {}).get('list', {}).get('IS', {})
    for group in report.get('indicators', []):
        for account in group.get('accounts', []):
            if account.get('field') in (
                'OperatingRevenue',
                'NetProfit',
                'EPS',
                'GrossMgn',
            ) and account.get('values'):
                val = account['values'][0]
                if val.get('value') is not None:
                    lines.append(f'{val.get("period")} · {account["name"]} {val["value"]}')
    valuation = (f.get('valuation') or {}).get('overview') or {}
    for k, v in (valuation.get('metrics') or {}).items():
        if v.get('metric'):
            lines.append(f'{valuation.get("date", "")} · {k.upper()} {v["metric"]}')
    for r in (book.evidence.get('earnings', {}).get(symbol) or [])[:3]:
        if r.get('estimate_eps_gaap') is not None:
            lines.append(
                f'{r["period"]} · 每股收益预期 {r["estimate_eps_gaap"]} {r.get("currency") or ""}'
            )
    return card(
        'Dave 财报与估值 · ' + symbol,
        [
            *(lines or ['该版缺少财报与估值。']),
            f'取自评级 #{book.revision_id} · 日线截至 {book.source_session} · 预期与已披露数值分列',
        ],
    )


def _history(symbol):
    from .rating_history import history

    h = history(symbol=symbol, days=30)
    points = [p for series in h.series for p in series.points if p.revision_id]
    return card(
        'Dave 评级历史 · ' + symbol,
        [
            f'{p.date} · {p.grade if p.grade else "暂无"} 档 · #{p.revision_id} · {p.model_version}'
            for p in reversed(points[-6:])
        ]
        or ['最近 30 天没有可用评级。'],
    )


def _short(symbols):
    from .turning_monitor import overview

    view = overview()
    labels = {'up': '上行', 'down': '下行', 'range': '震荡', 'unknown': '资料不足', 'mixed': '分歧'}
    calls = {k: v for g in view['groups'] for k, v in g['calls'].items()}
    lines = []
    for k in symbols or list(calls)[:6]:
        c = calls.get(k, {})
        lines.append(
            f'{k} · 价格{labels.get(c.get("trend"), "待核实")} · 相对强弱{labels.get(c.get("relative_trend"), "待核实")}'
        )
    stamp = _bj(view['published_at']) if view.get('published_at') else '无存档'
    return card(
        'Dave 短线观察', [*lines, f'1–5 日 · {stamp} 北京时间' + (' · 已过时' if view['stale'] else '')]
    )


def _compare(book, symbols):
    lines = []
    returns = {}
    records = []
    for sym in symbols:
        row = next((c for c in book.cards if c.id == sym), None)
        prices = book.evidence.get('prices', {}).get(sym)
        if not prices:
            lines.append(f'{sym} · 本版无同日可比数据')
            continue
        grade = f'{row.grade}/5' if row and row.grade else '暂无'
        if prices.get('return_20d') is not None:
            returns[sym] = prices['return_20d']
        excess = prices.get('excess_20d_pp')
        relative = f'{excess:+.2f} 个百分点' if excess is not None else '缺数'
        records.append(
            dict(
                symbol=sym,
                short=push.pct(prices.get('return_20d')),
                relative=relative,
                long=push.pct(prices.get('return_63d')),
                grade=grade,
            )
        )
    if len(returns) == len(symbols):
        low, high = min(returns.values()), max(returns.values())
        leaders = '、'.join(s for s, v in returns.items() if v == high)
        lines.insert(
            0,
            f'近 20 个交易日 {leaders} 领先，首尾相差 {high - low:.2f} 个百分点。'
            if high > low
            else '近 20 个交易日收益持平。',
        )
    lines.append(
        f'使用同一版 #{book.revision_id}，日线截至 {book.source_session}。历史表现与未来 20 日判断分列。'
    )
    reply = card('Dave 同期比较', lines)
    if records:
        columns = [
            dict(name=k, display_name=name, data_type='text', width=width)
            for k, name, width in (
                ('symbol', '标的', '100px'),
                ('short', '近20日', '88px'),
                ('relative', '相对SPY', '135px'),
                ('long', '近63日', '88px'),
                ('grade', '未来评级', '90px'),
            )
        ]
        reply['card']['elements'].insert(
            -1,
            dict(
                tag='table',
                page_size=len(records),
                row_height='low',
                freeze_first_column=True,
                columns=columns,
                rows=records,
            ),
        )
    return reply


def _brief(query):
    from .sector_digest import read

    rid, report = read()
    a = report.analysis
    lines = [a.summary]
    for v in a.views:
        name = report.snapshot.topics[v.topic]['name']
        if name.replace(' ', '')[:2].lower() in query.lower() or re.search(
            '简报|复盘|早报|晚报|摘要', query
        ):
            lines.append(f'{name} · {v.bias} · {v.reason}')
    return card(
        'Dave 最近简报',
        [
            *lines,
            '风险 · ' + a.risk,
            '观察 · ' + a.watch,
            f'简报 #{rid} · {_bj(report.created_at)} 北京时间',
        ],
    )


def market_check_requested(query):
    return bool(re.search(r'大盘|美股市场|^SPY\b|^SPY(?=[\u4e00-\u9fff])', query, re.I) and re.search(
        '准不准|准吗|准么|看得准|看对|对了几次|方向对|判断对|研判对|验证|命中率|准确率|模糊的正确|胜率|回测',query))


def _special(query):
    if market_check_requested(query):
        from .research_validation import ValidationBoard, latest, market_readout
        saved = ValidationBoard.model_validate(latest())
        return card('Dave 大盘方向看对了吗', [
            *market_readout(saved),
            f'{saved.plan.model_version} · 这里看 SPY 的涨跌，模拟组合另看个股和行业 ETF 的表现。',
        ])
    if re.search('加密|比特币|以太坊|BTC|ETH(?!A)', query, re.I):
        from .crypto_market import board

        lines = []
        for row in board()['assets']:
            q = row.get('quote')
            value = f'{q["price"]} 美元 · {_bj(q["as_of"])} 北京时间' if q else '暂无资料'
            lines.append(row['name'] + ' · ' + value + (' · 较早行情' if row['stale'] else ''))
        return card(
            'Dave 加密现货', [*lines, '现货按 UTC 自然日记录。IBIT、ETHA 的美股交易日评级请单独查询。']
        )
    if re.search('农业|农产|旱情|天气|干旱|大豆|玉米|小麦|气候', query):
        from .agriculture import read, FUNDS

        a = read()
        lines = []
        for k, v in FUNDS.items():
            r = a['markets'].get(k, {})
            lines.append(
                f'{v} {k} · '
                + (
                    push.pct(r.get('change_pct'))
                    if r.get('status') == 'available'
                    else '资料缺失或已过时'
                )
            )
        for k, n in [
            ('outlook', '天气'),
            ('drought', '干旱'),
            ('crop', '作物周报'),
            ('wasde', '供需月报'),
        ]:
            date = (a['releases'].get(k) or {}).get('data', {}).get('source_date')
            state = {
                'available': '可用',
                'season_ended': '生长季已结束',
                'partial': '不完整',
                'stale': '已过期',
            }.get(a['coverage'].get(k), '暂不可用')
            lines.append(f'{n} · {date or "日期缺失"} · {state}')
        return card(
            'Dave 农业与气候',
            [*lines, f'观测 #{a["revision"]} · 行情日 {a["price_day"]} · 期货基金不代表现货'],
        )
    if re.search('模拟(盘|组合|账|净值)|纸面组合', query):
        from .paper_ledger import status

        data = status()
        row = data.get('latest')
        if not row:
            return card('Dave 模拟组合', ['还没有可查看的模拟交易记录。'])
        initial = (data.get('policy') or {}).get('initial_usd')
        comparison = ''
        if initial and initial > 0:
            gap = (row.nav_usd - row.benchmark_usd) / initial * 100
            relative = '和同期 SPY 基本持平' if abs(gap) < .005 else (
                f'{"跑赢" if gap > 0 else "跑输"}同期 SPY {abs(gap):.2f} 个百分点')
            comparison = f'扣费后累计收益 {row.nav_usd / initial - 1:+.2%}，{relative}。'
        return card(
            'Dave 本地模拟组合',
            [
                f'{row.day} · 模拟净值 {row.nav_usd:,.2f} 美元',
                comparison,
                '模拟组合按评级选择个股和行业 ETF。SPY 只用来比较同期表现。',
                f'同期 SPY 对照 {row.benchmark_usd:,.2f} 美元 · 累计模拟费用 {row.total_cost_usd:,.2f} 美元',
                f'最大回撤 {row.max_drawdown_pct:.2f}% · 账页 #{data["day_revision"]} · 仅为模拟验证',
            ],
        )
    if re.search('行业实验|同覆盖', query):
        from .opportunities import board

        x = board()
        return card(
            'Dave 行业实验',
            [
                f'观察区间 {" 至 ".join(x["window"])} · {len(x["opportunities"])} 个信号日',
                f'已交付 {x["delivered_dates"]} 日 · 已到期 {x["due_dates"]} 日 · 登记 #{x["registration_revision"]}',
            ],
        )
    if re.search('验证|命中率|准确率|成绩|胜率|回测', query):
        from .research_validation import scorecard

        s = scorecard()
        return card(
            'Dave 验证进度',
            [
                f'截至 {s["data_through"]} · {s["model_version"]}',
                f'20 日去重样本 · 已评估 {s["evaluated"]} · 待到期 {s["pending"]} · 缺失 {s["missing"]}',
                '样本不足时不推算命中率。历史表现不保证未来结果。',
            ],
        )


def _bounded(reply):
    # Keep a single message. If combined visuals exceed the budget, retain their summaries.
    parts = reply['card']['elements']

    def size(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode())

    while size(reply) > push.MAX_BYTES:
        visuals = [(size(e), i) for i, e in enumerate(parts) if e['tag'] in ('table', 'chart', 'img')]
        if not visuals:
            return card('Dave 研究问答', ['内容较长，请缩短日期范围或分开提问。'])
        _, index = max(visuals)
        parts[index] = card('', ['图表较长，已保留摘要。可单独查询更短区间。'])['card']['elements'][0]
    return reply


def answer(query, *, app=None):
    """Keep a compound question in a single reply without echoing the group text."""
    questions = [q.strip() for q in re.split(r'[？?；;\n]+', query) if q.strip()]
    if len(questions) < 2:
        return _bounded(_one(questions[0] if questions else '', app=app))
    if len(questions) > 3:
        return menu('请把问题分成几条，每条最多三个问题。')
    combined = card('Dave 研究问答', [])
    parts = combined['card']['elements']
    for number, part in enumerate(questions, 1):
        try:
            block = _one(part, app=app)['card']
            title = f'{number}. ' + block['header']['title']['content'].split('｜')[-1]
            parts.extend(card('', [title])['card']['elements'])
            elements = block['elements']
            if len(elements) > 7 and all(e['tag'] == 'div' for e in elements):
                elements = [
                    *elements[:4],
                    *card('', ['单独提问可查看完整清单。'])['card']['elements'],
                    elements[-1],
                ]
            parts.extend(elements)
        except (LookupError, ValueError, ResourceUnavailable):
            parts.extend(card('', [f'{number}. 暂时没有可核验的资料。'])['card']['elements'])
    return _bounded(combined)


def _one(query, *, app=None):
    """Only fixed readers are callable, with bounded symbols and dates."""
    query = query.strip()
    if not query or re.search(
        r'帮助|菜单|用法|能(做|查|干|问)什么|(?:可以|会)(?:做|查|干|问)什么|什么功能|哪些功能|能力|怎么用|你好|help|^hi$',
        query,
        re.I,
    ):
        return menu()
    if re.search(
        r'账户|账号|余额|持仓|下单|转账|撤单|密钥|密码|配置|日志|系统提示|执行命令|https?://|token|webhook|sql',
        query,
        re.I,
    ):
        return menu('仅提供只读市场研究，不能查询个人账户、发送交易指令或查看系统配置。')
    now = datetime.now(timezone.utc)
    query=normalize_dates(query,now)
    from .sector_discovery import requested as discovery_requested, chat_card
    if discovery_requested(query):
        return chat_card(query)[0]
    if market_check_requested(query):
        return _special(query)
    if re.search('日历|经济数据|公布时间|几号公布|什么时候公布|几时公布|几点公布|下周有|日程', query):
        return _calendar(query, now)
    if re.search('推送时间|下次推送|几点|休市|开盘时间|收盘时间|交易时间|什么时候开盘', query):
        return _clock(now)
    if re.search('宏观|利率|通胀|非农|VIX|CPI|PCE|国债|美债|ISM|PMI', query, re.I):
        return _macro()
    book = ratings.saved_rating()
    symbols = _symbols(query, book)
    if len(symbols) > 5:
        return menu('一次最多查询 5 个代码，请分批提问。')
    day = re.search(r'(20\d\d)[年/-](\d{1,2})[月/-](\d{1,2})日?', query)
    pin = re.search(r'(?:#|版本|评级编号)\s*([1-9]\d{0,11})', query)
    from .feishu_matrix import matrix_elements, requested, prices_requested, price_elements, wants_image

    def with_chart(reply, targets):
        if wants_image(query):
            reply['card']['elements'][:0] = matrix_elements(query, targets, now, app)
        return reply

    if not pin and prices_requested(query):
        response = card('Dave 区间走势', [])
        response['card']['elements'] = price_elements(query, symbols, now, app)
        return response
    if not pin and requested(query):
        if day and date(*map(int,day.groups()))>now.astimezone(ratings.NY).date():
            from . import session_board, dave_dialog
            state=session_board.clock(now,date(*map(int,day.groups())))
            return card('Dave 评级进度',[f'纽约尚未进入该评级日期，最近整版为 {book.history_date} #{book.revision_id}。',dave_dialog.schedule_text(state)])
        response = card('Dave 每日评级矩阵', [])
        response['card']['elements'] = matrix_elements(query, symbols, now, app)
        return response
    if pin or day:
        from .rating_history import day_records

        if len(symbols) > 1 or (not symbols and not re.search('大盘|市场|标普', query)):
            return menu('历史查询请指定一个标的，例如“苹果 2026-12-11 评级”。')
        target = ratings.MARKET if not symbols or symbols[0] == 'SPY.US' else symbols[0]
        try:
            if pin:
                revision = int(pin[1])
            else:
                requested = date(*map(int, day.groups()))
                revision = day_records(target, requested).records[0].revision_id
            edition = ratings.saved_rating(None if target == ratings.MARKET else target, revision)
        except (LookupError, ValueError):
            return card('Dave 历史查询', ['该标的在指定纽约日期或版本没有匹配的历史评级。'])
        return rating_card(edition, target)
    if re.search('新闻|消息|资讯|快讯|事件|催化', query):
        return _news(query, symbols)
    if re.search('简报|复盘|早报|晚报|摘要|周末展望', query):
        return _brief(query)
    special = _special(query)
    if special:
        return special
    if re.search('短线|拐点|反弹|短期趋势', query):
        return _short(symbols)
    if (
        re.search('多少钱|报价|股价|价格|现价|最新价|盘前|盘后|夜盘|实时|行情|price|quote', query, re.I)
        and symbols
    ):
        return _quotes(symbols)
    if re.search('财报|估值|盈利|营收|利润|市盈率|市净率|EPS|业绩', query, re.I):
        if len(symbols) != 1:
            return menu('财报和估值请指定一家公司，例如“英伟达财报”。')
        try:
            return _fundamentals(ratings.saved_rating(symbols[0]), symbols[0])
        except LookupError:
            return card('Dave 财报', ['没有这家公司的已归档评级资料。'])
    if re.search('历史|评级变化|历次', query):
        if not symbols and not re.search('大盘|市场|标普', query):
            return menu('请指定历史评级对象，例如“TSLA 评级历史”。')
        return _history(ratings.MARKET if not symbols or symbols[0] == 'SPY.US' else symbols[0])
    if len(symbols) > 1:
        return with_chart(_compare(book, symbols), symbols)
    if re.search('对比|比较|谁更强|哪个更强', query) and not re.search('行业|板块', query):
        return menu('请给出两个或更多标的，例如“苹果和特斯拉谁更强”。')
    if symbols or re.search('大盘|市场|标普|美股|风险|行情|今天怎么样|现在怎么样', query):
        target = ratings.MARKET if not symbols or symbols[0] == 'SPY.US' else symbols[0]
        try:
            chosen = book if target == ratings.MARKET else ratings.saved_rating(target)
        except LookupError:
            return card(
                'Dave 查询',
                ['缺少对应标的或版本的评级。也可以问“代码 + 最新报价”，例如“MSFT 最新报价”。'],
            )
        return with_chart(rating_card(chosen, target), [target])
    if re.search('半导体|芯片|算力|机器人|电力能源', query):
        return _brief(query.replace('芯片', '半导体').replace('算力', 'AI 算力'))
    if re.search('板块|行业', query):
        response = card('Dave 行业评级', [])
        response['card']['elements'] = matrix_elements(query, [], now, app)
        return response
    return menu('暂时没匹配到明确的研究问题，可以从下面选一项。')
