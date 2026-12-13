from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase, skipUnless
from unittest.mock import patch, MagicMock
from PIL import Image

from market_signal import feishu_app, feishu_matrix as matrix, feishu_research as research

NOW = datetime(2026, 12, 13, 16, 30, tzinfo=timezone.utc)
TODAY = NOW.date()


def row(symbol, category='stock'):
    points = [
        NS(
            date=TODAY - timedelta(days=6 - i),
            trading_day=i < 5,
            grade=grade,
            status='rated' if grade else ('missing' if i == 5 else 'unrated'),
            revision_id=i + 1 if i != 5 else None,
            model_version='A' if i < 5 else 'B',
        )
        for i, grade in enumerate([1, 2, 3, 4, 5, None, None])
    ]
    return NS(symbol=symbol, category=category, name='观察标的', points=points)


class MatrixTests(TestCase):
    def test_window_uses_new_york_dates_with_real_weekends(self):
        self.assertEqual(matrix.window('近两周评级', TODAY), (date(2026, 11, 30), TODAY, False))
        self.assertEqual(
            matrix.window('近5个交易日', TODAY), (date(2026, 12, 7), date(2026, 12, 11), True)
        )
        self.assertEqual(
            matrix.window('2026-12-02 至 2026-12-10', TODAY),
            (date(2026, 12, 2), date(2026, 12, 10), False),
        )
        self.assertEqual(matrix.window('上周', TODAY), (date(2026, 11, 30), date(2026, 12, 6), False))
        for query in ('200天', '明年2027-1-1', '2026-12-08到2026-12-05', '近0天'):
            with self.subTest(query=query), self.assertRaises(ValueError):
                matrix.window(query, TODAY)

    def test_category_selection_common_calendar_and_no_substitutes(self):
        data = NS(
            series=[
                row('US_MARKET', 'market'),
                row('XLF.US', 'sector'),
                row('BTC.US', 'crypto'),
                row('KO.US'),
            ]
        )
        with patch.object(matrix.rating_history, 'history', return_value=data):
            selected, columns, missing = matrix.select('近7天全部行业评级', [], NOW)
            self.assertEqual([s.symbol for s in selected], ['XLF.US'])
            self.assertEqual(len(columns), 7)
            selected, columns, _ = matrix.select('加密板块评级', [], NOW)
            self.assertEqual([s.symbol for s in selected], ['BTC.US'])
            selected, columns, missing = matrix.select('近5个交易日', ['SPY.US', 'KO.US', 'ZZZ.US'], NOW)
            self.assertEqual([s.symbol for s in selected], ['US_MARKET', 'KO.US'])
            self.assertEqual(missing, ['ZZZ.US'])
            self.assertEqual(columns, list(range(5)))

    def test_pages_preserve_all_rows_and_columns(self):
        for span in (1, 10, 16, 30, 31, 60):
            pages = list(matrix.pages(list(range(26)), list(range(span))))
            self.assertEqual(sum(len(rs) * len(cs) for rs, cs in pages), 26 * span)
            self.assertEqual(len({(r, c) for rs, cs in pages for r in rs for c in cs}), 26 * span)
            self.assertTrue(all(0 < len(cs) <= 15 and 0 < len(rs) <= 24 for rs, cs in pages))

    @skipUnless(any(Path(p).is_file() for p in matrix.CJK), 'Requires a CJK font')
    def test_matrix_renders_web_palette_without_changing_unrated_or_missing(self):
        image = Image.open(BytesIO(matrix.render([row('KO.US')], list(range(7)))))
        self.assertEqual(image.format, 'PNG')
        colors = {color for _, color in image.getcolors(1000000)}
        for bg, _ in matrix.COLORS.values():
            self.assertIn(tuple(bytes.fromhex(bg[1:])), colors)
        paths = matrix.render_paths([TODAY - timedelta(days=1), TODAY], {'KO.US': [0, 0]})
        self.assertEqual(Image.open(BytesIO(paths)).size, (1500, 920))

    def test_chart_uses_adjusted_prices_and_rejects_broken_edges(self):
        days = [TODAY - timedelta(days=i) for i in (2, 1, 0)]
        a = NS(
            pairs=dict(zip(days, [(100, 50), (50, 50), (55, 55)])),
            blocked_days=[],
            blocked_edges=[],
            missing=[],
        )
        b = NS(pairs=a.pairs, blocked_days=[], blocked_edges=[days[1]], missing=[])
        board = NS(sessions=days, checks={'A.US': a, 'B.US': b})
        _, paths, missing = matrix.price_paths(board, ['A.US', 'B.US', 'Z.US'], days[0], days[-1])
        self.assertEqual(missing, ['B.US', 'Z.US'])
        self.assertEqual(paths['A.US'][:2], [0.0, 0.0])
        self.assertAlmostEqual(paths['A.US'][-1], 10)

    def test_table_labels_and_direction_match_historical_points(self):
        rows = [row(f'S{i}.US') for i in range(11)]
        table = matrix.native_table(rows, list(range(7)))
        self.assertEqual(table['page_size'], 5)
        self.assertTrue(table['freeze_first_column'])
        self.assertEqual(
            [c['display_name'] for c in table['columns'][1:]], [f'12-{i:02}' for i in range(13, 6, -1)]
        )
        data = table['rows'][0]
        self.assertEqual([data['d0'], data['d1'], data['d4']], ['?', '—', '3'])
        self.assertEqual(data['d2'][0]['text'], '5')
        self.assertEqual(data['d6'][0]['color'], 'red')
        self.assertEqual(len(table['rows']), 11)

    def test_long_matrix_keeps_every_date_and_fits_the_budget(self):
        rows = [row(f'S{i}.US') for i in range(20)]
        for series in rows:
            series.points = [
                NS(date=TODAY - timedelta(days=i), grade=5, status='rated') for i in reversed(range(60))
            ]
        table = matrix.native_table(rows, list(range(60)))
        self.assertEqual(len(table['rows']), 60)
        self.assertEqual(table['rows'][0]['row'], str(TODAY))
        self.assertEqual(len(table['columns']), 21)
        self.assertEqual(table['rows'][-1]['d19'], '5')
        self.assertLess(len(json.dumps(table, ensure_ascii=False, separators=(',', ':')).encode()), 19500)

    def test_native_line_preserves_series_and_signed_returns(self):
        chart = matrix.native_line(
            [TODAY - timedelta(days=1), TODAY], {'SPY.US': [0, 1.25], 'KO.US': [0, -2.5]}
        )
        self.assertEqual(chart['tag'], 'chart')
        spec = chart['chart_spec']
        self.assertEqual(spec['type'], 'line')
        self.assertEqual(
            [(v[spec['seriesField']], v[spec['yField']]) for v in spec['data']['values']],
            [('SPY', 0), ('SPY', 1.25), ('KO', 0), ('KO', -2.5)],
        )

    def test_compound_answers_keep_native_elements_and_avoid_uploads(self):
        bot = MagicMock()
        with (
            patch.object(matrix, 'select', return_value=([row('KO.US')], list(range(7)), [])),
            patch.object(matrix.ratings, 'saved_rating', return_value=NS(cards=[])),
            patch.object(
                matrix, 'price_elements', return_value=[matrix.native_line([TODAY], {'KO.US': [0]})]
            ),
        ):
            reply = research.answer('KO 近7天评级；KO走势', app=bot)
            tags = [e['tag'] for e in reply['card']['elements']]
            self.assertEqual(tags.count('table'), 1)
            self.assertEqual(tags.count('chart'), 1)
            self.assertNotIn('img', tags)
            self.assertEqual(
                next(e for e in reply['card']['elements'] if e['tag'] == 'table')['rows'][0]['row'],
                str(TODAY),
            )
            research.answer('不要图片，KO评级矩阵', app=bot)
            bot.upload_matrix.assert_not_called()

    def test_png_is_opt_in_and_failed_upload_uses_native_table(self):
        bot = MagicMock()
        bot.upload_matrix.return_value = 'img_fixture'
        with (
            patch.object(matrix, 'select', return_value=([row('KO.US')], list(range(7)), [])),
            patch.object(matrix, 'render', return_value=b'chart'),
            patch.object(matrix.ratings, 'saved_rating', return_value=NS(cards=[])),
        ):
            reply = research.answer('KO 近7天评级发图片；帮助', app=bot)
            elements = reply['card']['elements']
            self.assertEqual([v['tag'] for v in elements].count('img'), 1)
            bot.upload_matrix.assert_called_once_with(b'chart')
            bot.upload_matrix.side_effect = feishu_app.AppError('app_rate_limit')
            reply = research.answer('KO 评级历史发图片', app=bot)
            self.assertIn('table', [e['tag'] for e in reply['card']['elements']])
            self.assertNotIn('img_key', str(reply))

    def test_oversized_multi_question_keeps_summaries_in_one_card(self):
        block = research.card('图表', ['同日摘要'])
        block['card']['elements'].append({'tag': 'chart', 'chart_spec': {'data': 'x' * 12000}})
        with patch.object(research, '_one', return_value=block):
            result = research.answer('甲；乙；丙')
        self.assertEqual(str(result).count('同日摘要'), 3)
        self.assertEqual(str(result).count('图表较长'), 2)
        self.assertLess(len(json.dumps(result, ensure_ascii=False).encode()), 19500)
