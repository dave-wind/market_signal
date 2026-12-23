"""Ratings matrix rendered from exactly the same daily selections as /history."""

from datetime import date, timedelta
from functools import lru_cache
from io import BytesIO
import json
import math
from pathlib import Path
import re

from . import ratings, rating_history
from .feishu_app import AppError
from .market_context import NY

COLORS = {
    1: ('#a8452f', '#ffffff'),
    2: ('#f6dcd3', '#7c3524'),
    3: ('#e9ebe9', '#4c4b49'),
    4: ('#d3e8dc', '#145c47'),
    5: ('#1f8a5f', '#ffffff'),
    'missing': ('#f4f6f5', '#acb6b1'),
    'unrated': ('#fff1d7', '#91570f'),
}
GROUPS = {'market': '市场', 'sector': '行业板块', 'crypto': '加密主题', 'stock': '个股'}
CJK = (
    '/System/Library/Fonts/Hiragino Sans GB.ttc',
    'C:/Windows/Fonts/msyh.ttc',
    '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
)
NUMBER = r'(\d{1,3}|六十|三十|二十|十四|十五|十|七|五|三|两|二|一)'
SPAN = re.compile(NUMBER + r'\s*(?:个)?(交易日|天|日|周|星期|月)')
HAN = {
    '一': 1,
    '两': 2,
    '二': 2,
    '三': 3,
    '五': 5,
    '七': 7,
    '十': 10,
    '十四': 14,
    '十五': 15,
    '二十': 20,
    '三十': 30,
    '六十': 60,
}
DATE = re.compile(r'(20\d\d)[年/-](\d{1,2})[月/-](\d{1,2})日?')


def requested(query):
    if re.search('新闻|资讯|消息|财报|估值|经济日历|短线|价格走势|股价走势', query):
        return False
    stripped = DATE.sub('', query)
    return bool(
        re.search(
            '矩阵|热力图|评级图|历史评级|评级历史|评级变化|评级走势|评级趋势|评级表|评级分布|板块排行|行业排行|评分变化',
            query,
        )
        or re.search('行业|板块|评级|评分|档位', stripped)
        and (
            SPAN.search(stripped)
            or re.search('本周|上周|这周|对比|排行|强弱|哪.*强|图表|历史', stripped)
            or len(DATE.findall(query)) == 2
        )
        or re.search('走势|画图|图表|趋势图', stripped)
        and SPAN.search(stripped)
    )


def window(query, today):
    dates = [date(*map(int, d)) for d in DATE.findall(query)]
    stripped = DATE.sub('', query)
    end = dates[-1] if dates else today
    if len(dates) > 2 or end > today or end < date(2000, 1, 1):
        raise ValueError('日期超出已归档范围')
    span = SPAN.search(stripped)
    trading = False
    if len(dates) == 2:
        start = dates[0]
    elif '上周' in stripped:
        end = today - timedelta(days=today.weekday() + 1)
        start = end - timedelta(days=6)
    elif '本周' in stripped or '这周' in stripped:
        start = end - timedelta(days=end.weekday())
    elif span:
        n = int(span[1]) if span[1].isdigit() else HAN[span[1]]
        trading = span[2] == '交易日'
        n *= dict(周=7, 星期=7, 月=30).get(span[2], 1)
        if not 1 <= n <= 60:
            raise ValueError('请选择 1 至 60 日')
        if trading:
            cal = ratings.calendar()
            end = cal.date_to_session(end, direction='previous').date()
            start = cal.session_offset(end, 1 - n).date()
        else:
            start = end - timedelta(days=n - 1)
    else:
        start = end - timedelta(days=9)
    if not 1 <= (end - start).days + 1 <= 180:
        raise ValueError('日期范围无效')
    if not trading and (end - start).days >= 60:
        raise ValueError('一次最多展示 60 日')
    return start, end, trading


def select(query, symbols, now):
    start, end, trading = window(query, now.astimezone(NY).date())
    view = rating_history.history(days=(end - start).days + 1, end=end)
    missing = []
    if symbols:
        available = {s.symbol: s for s in view.series}
        chosen = [ratings.MARKET if s == 'SPY.US' else s for s in symbols]
        rows = [available[s] for s in chosen if s in available]
        missing = [s for s in chosen if s not in available]
    else:
        groups = set()
        for pattern, category in [
            ('大盘|美股市场', 'market'),
            ('行业|板块', 'sector'),
            ('个股|关注股|股票', 'stock'),
            ('加密|比特币|以太坊', 'crypto'),
        ]:
            if re.search(pattern, query):
                groups.add(category)
        if 'crypto' in groups and '行业' not in query:
            groups.discard('sector')
        if re.search('全部标的|所有标的|全市场矩阵', query):
            groups.clear()
        rows = [s for s in view.series if not groups or s.category in groups]
    if not rows:
        return [], [], missing
    columns = [i for i, p in enumerate(rows[0].points) if not trading or p.trading_day]
    return rows, columns, missing


def pages(rows, columns):
    # Use balanced panels so a 16-day request does not end with a lone date.
    n = math.ceil(len(columns) / 15)
    for j in range(n):
        cols = columns[j * len(columns) // n : (j + 1) * len(columns) // n]
        for i in range(0, len(rows), 24):
            yield rows[i : i + 24], cols


@lru_cache(maxsize=40)
def _font(size, bold=False, latin=False):
    from PIL import ImageFont

    if latin:
        arial = Path('/System/Library/Fonts/Supplemental/Arial' + (' Bold' if bold else '') + '.ttf')
        if arial.exists():
            return ImageFont.truetype(str(arial), size * 2)
    for name in CJK:
        if Path(name).is_file():
            index = 2 if bold and 'Hiragino' in name else 0
            return ImageFont.truetype(name, size * 2, index=index)
    raise OSError('No supported CJK font')


def render(rows, columns):
    """Draw a two-times-resolution PNG in memory, using the dashboard's five rating colors."""
    from PIL import Image, ImageDraw

    groups = sum(i == 0 or row.category != rows[i - 1].category for i, row in enumerate(rows))
    w = max(720, 194 + len(columns) * 55)
    h = 176 + groups * 35 + len(rows) * 54 + 59
    image = Image.new('RGB', (w * 2, h * 2), 'white')
    d = ImageDraw.Draw(image)
    green = '#20543e'
    ink = '#192c24'
    muted = '#62766b'

    def rect(x, y, right, bottom, color, radius=0):
        d.rounded_rectangle(
            tuple(round(c * 2) for c in (x, y, right, bottom)), radius=radius * 2, fill=color
        )

    def text(x, y, value, size=16, color=ink, *, bold=False, anchor='lm', latin=False, fit=None):
        font = _font(size, bold, latin)
        while fit and size > 10 and font.getlength(value) > fit * 2:
            size -= 1
            font = _font(size, bold, latin)
        d.text((round(2 * x), round(2 * y)), value, font=font, fill=color, anchor=anchor)

    def rule(y, left=25):
        rect(left, y, w - 25, y + 0.6, '#dfe8e3')

    dates = [rows[0].points[i].date for i in columns]
    rect(25, 23, 69, 67, green, 10)
    text(47, 45, 'M', 28, 'white', bold=True, anchor='mm', latin=True)
    text(83, 44, '每日评级矩阵', 26, green, bold=True)
    text(
        w - 25,
        33,
        f'{dates[0]:%Y.%m.%d}  –  {dates[-1]:%Y.%m.%d}',
        18,
        ink,
        bold=True,
        anchor='rm',
        latin=True,
    )
    text(w - 25, 59, f'纽约日期   /   {len(rows)} 个标的   /   {len(dates)} 日', 14, muted, anchor='rm')
    labels = ('1  强烈看淡', '2  看淡', '3  中性', '4  看好', '5  强烈看好')
    chip = (w - 50 - 4 * 8) / 5
    for idx, label in enumerate(labels):
        x = 25 + (chip + 8) * idx
        bg, fg = COLORS[idx + 1]
        rect(x, 86, x + chip, 120, bg, 6)
        text(x + chip / 2, 103, label, 16, fg, bold=True, anchor='mm')
    start = 165
    cell = (w - start - 24) / len(columns)
    text(26, 151, '研究标的', 15, muted, bold=True)
    for j, i in enumerate(columns):
        pt = rows[0].points[i]
        text(
            start + (j + 0.5) * cell,
            151,
            pt.date.strftime('%m-%d'),
            15,
            muted if pt.trading_day else '#97a69e',
            bold=True,
            anchor='mm',
            latin=True,
        )
    rule(172)
    y = 176
    group = None
    for row in rows:
        if row.category != group:
            group = row.category
            rect(26, y + 11, 30, y + 26, green, 2)
            text(38, y + 18, GROUPS[group], 15, green, bold=True)
            y += 35
        text(26, y + 15, row.name, 17, ink, bold=True, fit=start - 36)
        text(26, y + 37, 'SPY.US' if row.symbol == ratings.MARKET else row.symbol, 14, muted, latin=True)
        for j, i in enumerate(columns):
            p = row.points[i]
            state = p.grade if p.status == 'rated' and p.grade else p.status
            bg, fg = COLORS[state]
            label = str(p.grade) if p.grade else '?' if state == 'unrated' else '—'
            x = start + j * cell
            rect(x + 2, y + 3, x + cell - 2, y + 50, bg, 6)
            text(x + cell / 2, y + 26, label, 21, fg, bold=True, anchor='mm', latin=True)
        y += 54
    rule(y + 10)
    text(25, y + 33, '—  无记录      ?  资料不足      ·      每日最后可见版', 14, muted)
    text(w - 25, y + 33, '市场看方向，其他标的相对 SPY', 14, green, anchor='rm')
    out = BytesIO()
    image.save(out, format='PNG')
    return out.getvalue()


def _summary(rows, columns):
    latest = []
    for row in rows:
        visible = [row.points[i] for i in columns if row.points[i].status != 'missing']
        if visible:
            latest.append((row, visible[-1]))
    if not latest:
        return '所选日期没有已归档评级。'
    day = max(p.date for _, p in latest)
    snapshot = [(r, p) for r, p in latest if p.date == day]
    if len(rows) <= 5:
        return '各自最近记录 · ' + '，'.join(
            f'{r.name} {p.grade if p.grade else "?"} 档（{p.date:%m-%d}，#{p.revision_id}）'
            for r, p in latest
        )
    up = sum(1 for _, p in snapshot if p.grade and p.grade >= 4)
    down = sum(1 for _, p in snapshot if p.grade and p.grade <= 2)
    return f'{day:%m-%d} 有记录 {len(snapshot)}/{len(rows)} 项，4–5 档 {up} 项，1–2 档 {down} 项。'


# Keep the existing JSON 1.0 envelope for both webhook cards and in-chat replies.
def wants_image(query):
    if re.search('不要图|不发图|不用图|不要大图|不需要图|别发图|JSON|原生', query, re.I):
        return False
    return bool(
        re.search(
            '(?:发|用|要|转成|导出|生成|看)(?:一张)?图片|图片版|图片格式|大图|原图|高清图|截图|PNG',
            query,
            re.I,
        )
    )


def _cell(point, colored):
    if point.status == 'missing':
        return '—'
    return grade_cell(None if point.status == 'unrated' else point.grade, colored)


def grade_cell(grade, colored=True):
    if grade is None:
        return '?'
    value = str(grade)
    if not colored or grade == 3:
        return value
    color = {1: 'red', 2: 'orange', 4: 'turquoise', 5: 'green'}[grade]
    return [{'text': value, 'color': color}]


def _ticker(row):
    return 'SPY' if row.symbol == ratings.MARKET else row.symbol.removesuffix('.US')


def _table(rows, columns, colored):
    # Long histories read down the page, avoiding 60 date columns on a phone.
    vertical = len(columns) > 14 or (len(rows) <= 3 and len(columns) > 5)
    indices = list(reversed(columns))
    dates = [rows[0].points[i].date for i in indices]
    if vertical:
        headers = [_ticker(row) for row in rows]
        values = [(day.isoformat(), [row.points[i] for row in rows]) for day, i in zip(dates, indices)]
    else:
        headers = [day.strftime('%m-%d') for day in dates]
        values = [(f'{_ticker(row)} · {row.name}', [row.points[i] for i in indices]) for row in rows]
    keys = [f'd{i}' for i in range(len(headers))]
    fields = [
        dict(
            name='row',
            display_name='纽约日期' if vertical else '研究标的',
            data_type='text',
            width='112px' if vertical else '152px',
        )
    ]
    fields.extend(
        dict(
            name=k,
            display_name=h,
            data_type='options' if colored else 'text',
            width='80px',
            horizontal_align='center',
        )
        for k, h in zip(keys, headers)
    )
    records = [
        dict(row=name, **{key: _cell(pt, colored) for key, pt in zip(keys, points)})
        for name, points in values
    ]
    return dict(
        tag='table',
        page_size=min(len(records), 5),
        row_height='low',
        freeze_first_column=True,
        columns=fields,
        rows=records,
    )


def native_table(rows, columns):
    table = _table(rows, columns, True)
    if len(json.dumps(table, ensure_ascii=False, separators=(',', ':')).encode()) > 15500:
        table = _table(rows, columns, False)
    return table


def native_line(days, paths):
    points = [
        {'日期': day.strftime('%m-%d'), '标的': symbol.removesuffix('.US'), '涨跌%': round(value, 4)}
        for symbol, values in paths.items()
        for day, value in zip(days, values)
    ]
    spec = dict(
        type='line',
        data={'values': points},
        xField='日期',
        yField='涨跌%',
        seriesField='标的',
        legends=dict(visible=True, orient='bottom'),
        point=dict(visible=False),
        color=['#127655', '#b64430', '#3059ae', '#a16207', '#85469d'],
    )
    return dict(tag='chart', chart_spec=spec, aspect_ratio='2:1', height='180px', preview=True)


def matrix_elements(query, symbols, now, app):
    """Native table by default. PNG uploads require an explicit request."""

    def line(content):
        return {'tag': 'div', 'text': {'tag': 'plain_text', 'content': content}}

    try:
        rows, columns, missing = select(query, symbols, now)
    except (ValueError, OverflowError):
        return [line('请指定有效的纽约日期范围，最多 60 天或 60 个交易日。')]
    if not rows or not columns:
        return [line('所选范围没有已归档的评级，未用其他版本填补。')]
    elements = []
    begin = rows[0].points[columns[0]].date
    end = rows[0].points[columns[-1]].date
    if wants_image(query) and app:
        try:
            for section, indices in pages(rows, columns):
                key = app.upload_matrix(render(section, indices))
                elements.append(
                    dict(
                        tag='img',
                        img_key=key,
                        alt=dict(tag='plain_text', content='每日评级矩阵'),
                        mode='fit_horizontal',
                        preview=True,
                    )
                )
        except (AppError, OSError, ImportError):
            elements.clear()
    if not elements:
        elements.append(
            line(f'{begin} 至 {end} · 纽约日期倒序 · 1 强烈看淡至 5 强烈看好 · — 无记录 · ? 资料不足')
        )
        elements.append(native_table(rows, columns))
    elements.append(line(_summary(rows, columns)))
    if missing:
        elements.append(line('该区间无记录 · ' + '、'.join(missing)))
    versions = {r.points[i].model_version for r in rows for i in columns if r.points[i].model_version}
    if len(versions) > 1:
        elements.append(line('此范围跨多个评级模型版本，按当时原版显示。'))
    return elements


def prices_requested(query):
    if re.search('评级|矩阵|评分|档位|短线|新闻|财报|日历', query):
        return False
    return bool(re.search('走势|曲线|折线图|涨跌图|价格图|股价图|收益图|涨幅对比|涨跌对比', query))


def price_paths(board, symbols, start, end):
    """Use a common verified base. Do not bridge disputed edges or invent missing closes."""
    days = [day for day in board.sessions if start <= day <= end]
    paths = {}
    missing = []
    if len(days) < 2:
        return days, paths, symbols
    for symbol in symbols:
        check = board.checks.get(symbol)
        if (
            not check
            or any(d not in check.pairs or d in check.blocked_days or d in check.missing for d in days)
            or set(days[1:]).intersection(check.blocked_edges)
        ):
            missing.append(symbol)
            continue
        base = check.pairs[days[0]][1]
        paths[symbol] = [100 * (check.pairs[d][1] / base - 1) for d in days]
    return days, paths, missing


def render_paths(days, paths):
    from PIL import Image, ImageDraw

    colors = ['#127655', '#b64430', '#3059ae', '#a16207', '#85469d']
    w, h = 1500, 920
    im = Image.new('RGB', (w, h), 'white')
    draw = ImageDraw.Draw(im)
    title = '#20543e'
    muted = '#5d7068'

    def label(x, y, txt, size, color=muted, bold=False, anchor='lm'):
        draw.text((x, y), txt, font=_font(size, bold), fill=color, anchor=anchor)

    label(52, 68, '区间累计涨跌幅', 27, title, True)
    label(1448, 68, f'{days[0]:%Y.%m.%d}  —  {days[-1]:%Y.%m.%d}', 18, muted, True, 'rm')
    left, right, top, bottom = 155, 1430, 249, 754
    totals = [n for line in paths.values() for n in line]
    lower, upper = min(totals), max(totals)
    margin = max(0.1, (upper - lower) * 0.12)
    rough = (upper - lower + 2 * margin) / 5
    magnitude = 10 ** math.floor(math.log10(rough))
    step = min(s * magnitude for s in (1, 2, 2.5, 5, 10) if s * magnitude >= rough)
    lower = math.floor((lower - margin) / step) * step
    upper = math.ceil((upper + margin) / step) * step

    def point(i, v):
        return round(left + (right - left) * i / (len(days) - 1)), round(
            bottom - (bottom - top) * (v - lower) / (upper - lower)
        )

    for i in range(round((upper - lower) / step) + 1):
        v = lower + step * i
        _, y = point(0, v)
        draw.line((left, y, right, y), fill='#e2e9e5', width=2)
        label(left - 20, y, f'{v:g}%' if abs(v) > 1e-8 else '0%', 14, muted, False, 'rm')
    _, zero = point(0, 0)
    draw.line((left, zero, right, zero), fill='#9cb1a6', width=3)
    count = min(6, len(days))
    for step in range(count):
        index = round(step * (len(days) - 1) / (count - 1))
        x, _ = point(index, 0)
        label(x, bottom + 45, days[index].strftime('%m-%d'), 14, muted, False, 'mm')
    for idx, (sym, values) in enumerate(paths.items()):
        color = colors[idx]
        x = 50 + idx * (1400 / len(paths))
        draw.rounded_rectangle((x, 130, x + 22, 154), radius=6, fill=color)
        label(x + 34, 142, sym, 16, color, True)
        label(x + 34, 191, f'{values[-1]:+.2f}%', 18, color, True)
        pts = [point(i, v) for i, v in enumerate(values)]
        draw.line(pts, fill=color, width=7, joint='curve')
        x, y = pts[-1]
        draw.ellipse((x - 11, y - 11, x + 11, y + 11), fill=color, outline='white', width=3)
    label(52, 868, '前复权常规收盘  ·  首日收盘为 0%  ·  纽约交易日', 16, muted)
    label(1448, 868, f'共 {len(days)} 个收盘点', 16, title, True, 'rm')
    out = BytesIO()
    im.save(out, format='PNG')
    return out.getvalue()


def price_elements(query, symbols, now, app):
    from .price_quality import read_board, Board

    def line(text):
        return {'tag': 'div', 'text': {'tag': 'plain_text', 'content': text}}

    rid, _, raw = read_board()
    board = Board.model_validate(raw)
    if not symbols:
        if re.search('市场|大盘|标普|美股', query):
            symbols = ['SPY.US']
        else:
            return [line('请指定标的，例如“苹果和特斯拉最近 20 个交易日走势”。')]
    requested_symbols = set(symbols)
    if len(symbols) == 1 and symbols[0] != 'SPY.US':
        symbols = [*symbols, 'SPY.US']
    if (
        not SPAN.search(DATE.sub('', query))
        and not DATE.search(query)
        and not re.search('本周|上周|这周', query)
    ):
        query += ' 20个交易日'
    try:
        start, end, _ = window(query, now.astimezone(NY).date())
    except (ValueError, OverflowError):
        return [line('请选择有效的日期范围，最多 60 日或 60 个交易日。')]
    days, paths, missing = price_paths(board, symbols, start, min(end, board.through))
    if not requested_symbols.intersection(paths):
        return [line('指定区间没有足够的连续核验收盘价，未跨越缺口计算。')]
    out = []
    if wants_image(query) and app:
        try:
            key = app.upload_matrix(render_paths(days, paths))
            out.append(
                {
                    'tag': 'img',
                    'img_key': key,
                    'alt': {'tag': 'plain_text', 'content': '区间累计涨跌幅'},
                    'mode': 'fit_horizontal',
                    'preview': True,
                }
            )
        except (AppError, OSError, ImportError):
            pass
    if not out:
        out.append(line('累计涨跌幅（%） · 首个收盘为 0%'))
        out.append(native_line(days, paths))
    out.append(line('  ·  '.join(f'{k} {v[-1]:+.2f}%' for k, v in paths.items())))
    out.append(line(f'已核验 {days[0]} 至 {days[-1]}，{len(days)} 个前复权收盘点 · 价格版本 #{rid}。'))
    if missing:
        out.append(line('缺少完整可比行情，已排除 ' + '、'.join(missing)))
    if start < board.sessions[0]:
        out.append(line('请求起点早于本版覆盖，仅取可见区间。'))
    return out
