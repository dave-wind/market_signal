from unittest import TestCase
from unittest.mock import patch
from types import SimpleNamespace as NS
from datetime import date
from market_signal import dave_dialog as d, feishu_research as research, feishu_matrix as matrix
from test_beijing_sessions import local

APP = NS(identity=lambda: 'one')
NOW = local('2026-12-14T09:18')


class DaveDialogTests(TestCase):
    def setUp(self):
        d.CACHE.clear()
        self.addCleanup(d.CACHE.clear)

    def test_long_thread_is_bounded_survives_followups_and_expires_on_inactivity(self):
        with patch.object(d, 'monotonic', return_value=1000):
            t = d.conversation(APP, 'sender', '市场')
            for i in range(25):
                t.remember(
                    f'第{i}轮跟踪苹果' + '追问' * 180,
                    'a' * 180,
                    summary='一直关注苹果，质疑估值。',
                    symbols=['AAPL.US'],
                    phase='overnight',
                    subject='苹果',
                )
            self.assertGreater(len(t.recent), 3)
            self.assertLessEqual(sum(len(a) + len(b) for a, b in t.recent), d.MAX_HISTORY)
            self.assertIn('苹果', t.context()['summary'])
            self.assertIn('第24轮', t.recent[-1][0])
            self.assertNotIn('第0轮', str(t.recent))
            self.assertIsNot(d.conversation(APP, 'someone', '它呢'), t)
            self.assertIsNot(d.conversation(NS(identity=lambda: 'two'), 'sender', '它呢'), t)
            self.assertIsNot(d.conversation(APP, None, '它呢'), t)
        with patch.object(d, 'monotonic', return_value=4599):
            self.assertIs(d.conversation(APP, 'sender', '为什么'), t)
        with patch.object(d, 'monotonic', return_value=4600):
            self.assertIsNot(d.conversation(APP, 'sender', '为什么'), t)
        self.assertEqual(d.conversation(APP, 'sender', '换个话题').recent, [])

    def test_date_and_session_grammar_does_not_confuse_day_and_duration(self):
        for s in ('今天12月14号哪个行业最好', '12月14日', '2026-12-14', '今天'):
            self.assertEqual(d.requested_day(s, NOW), NOW.date())
        self.assertEqual(d.requested_day('近两周行业比较', NOW), None)
        fixed = research.normalize_dates('12月14号板块评级', NOW)
        self.assertEqual(matrix.window(fixed, NOW.date())[1], NOW.date())
        self.assertEqual(d.requested_day('今天', local('2026-12-15T02:00')), date(2026, 12, 14))
        self.assertEqual(d.requested_day('今天盘前', local('2026-12-15T02:00')), date(2026, 12, 15))
        self.assertEqual(d.requested_day('今晚', local('2026-12-15T02:00')), date(2026, 12, 15))
        self.assertEqual(
            d.requested_day('今天12月15号现在盘中', local('2026-12-15T02:00')), date(2026, 12, 14)
        )
        self.assertIn('21:30', d.schedule_text(d.board.clock(NOW)))

    def test_short_questions_can_use_more_than_sixteen_turns_before_compaction(self):
        t = d.Thread()
        for i in range(30):
            t.remember(f'再看第{i}个', '继续追踪')
        self.assertEqual(len(t.recent), 30)
        for i in range(100):
            t.remember(f'第{i}个', 'x' * 220)
        self.assertLessEqual(len(t.summary), d.MAX_SUMMARY)
        self.assertLessEqual(sum(len(q) + len(a) + 12 for q, a in t.recent), d.MAX_HISTORY)

    def test_closed_comparison_date_never_displaces_live_session(self):
        now = local('2026-12-14T23:42')

        def sample(day):
            data = d.board.clock(now, day)
            data.update(stocks={}, sectors={})
            for slot in data['slots']:
                slot.update(revision=90, covered=0, requested=11, leaders=[], quotes={})
            return data

        book = NS(
            cards=[],
            history_date=now.date(),
            source_session=date(2026, 12, 11),
            revision_id=4,
            published_at=now,
        )
        with (
            patch.object(d.ratings, 'saved_rating', return_value=book),
            patch.object(d.views, '_macro', side_effect=LookupError),
            patch.object(d.board, 'board', side_effect=lambda day=None: sample(day or now.date())),
        ):
            facts, *_ = d.collect('昨天和今天什么时候更新', d.Thread(), now)
        self.assertEqual(facts['行情']['时段'], '盘中')
        self.assertIn('非美股交易日', facts['对照日程'])
        self.assertIn('12-15 05:15', facts['时钟']['日程'])
        self.assertEqual(facts['分时'][2]['交易日'], '2026-12-14')

    def test_follow_up_carries_subject_but_refreshes_clock_when_requested(self):
        t = d.Thread()
        t.remember('夜盘哪个板块强', '能源', symbols=['XLE.US'], phase='overnight')
        stub = NS(cards=[])
        self.assertEqual(d._subject('它为什么强', t, stub), (['XLE.US'], 'overnight', True))
        self.assertEqual(d._subject('那它现在呢', t, stub), (['XLE.US'], None, True))
        self.assertEqual(d._subject('盘中苹果呢', t, stub), (['AAPL.US'], 'regular', True))

    def test_no_inference_or_memory_for_private_data_and_reset(self):
        with patch.object(d, 'infer') as infer, patch.object(d.ratings, 'saved_rating') as saved:
            for q in ['', '密码 test', '账户余额', '换个话题', '帮助']:
                card, update = d.respond(q, APP, d.Thread())
                self.assertFalse(update)
                self.assertNotIn('密码 test', str(card))
            saved.assert_not_called()
            infer.assert_not_called()

    def test_model_reply_uses_latest_packet_and_does_not_echo_context_to_chat(self):
        t = d.Thread()
        t.remember('为什么', '旧上下文', summary='已讨论行业')
        state = dict(as_of=NOW.isoformat(), trade_day='2026-12-14', stocks={}, sectors={})
        facts = {'评级': {'说明': '本期未发布', '档位': {}}}
        good = d.Insight(
            answer='本期尚未发布', basis='等待盘前时段', refs=['评级'], summary='关注盘前', watch='', focus=[]
        )
        with (
            patch.object(d, 'collect', return_value=(facts, state, None, [], None, True)),
            patch.object(d, '_extra'),
            patch.object(d, 'infer', return_value=('model', good)) as model,
        ):
            card, m = d.respond('那为什么？', APP, t)
            self.assertIn('旧上下文', str(model.call_args.args[0]['context']))
            self.assertIn('本期尚未发布', str(card))
            self.assertNotIn('旧上下文', str(card))
            self.assertEqual(m['summary'], '关注盘前')
            self.assertEqual(t.summary, '已讨论行业')

    def test_two_phases_only_compare_common_aligned_members(self):
        a = {
            'label': '盘前',
            'leaders': ['A', 'B'],
            'quotes': {'A': {'relative_pp': 1.1}, 'B': {'relative_pp': 1.2}},
        }
        b = {
            'label': '盘中',
            'leaders': ['B', 'C'],
            'quotes': {'B': {'relative_pp': 1.6}, 'C': {'relative_pp': -1}},
        }
        result = d.compare_slots(a, b)
        self.assertEqual(result['可比数'], 1)
        self.assertEqual(result['相对SPY百分点差的变化'], {'B': 0.4})

    def test_before_pre_release_does_not_substitute_prior_closing_rating(self):
        fri = NS(history_date=date(2026, 12, 11), source_session=date(2026, 12, 11), revision_id=52)
        info, grades = d._published('2026-12-14', fri)
        self.assertEqual(grades, {})
        self.assertIn('尚无当日', info)
        self.assertIn('12-11', info)
        now = local('2026-12-15T00:45')
        self.assertEqual(d.requested_day('昨天和今天比较', now), date(2026, 12, 14))

    def test_delivered_turn_only_is_remembered_and_old_messages_are_not_in_state(self):
        import time
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from threading import Event
        from market_signal import feishu_questions as q, feishu_push as push, feishu_app
        from test_feishu_questions import BOT, message

        bot = BOT.model_copy(update={'dave_gpt': True})
        items = [message('甲'), message('乙'), message('丙')]
        for i, x in enumerate(items):
            x['sender']['id'] = 'sender'
            x['message_id'] = 'om_fixturetest' + str(i)
        counts = []

        def respond(query, app, thread):
            counts.append(len(thread.recent))
            return research.card('GPT 研究解读', ['response']), dict(
                query=query, reply='response', summary='only in memory'
            )

        with (
            TemporaryDirectory() as folder,
            patch.object(q, 'STATE', Path(folder) / 'state.json'),
            patch.object(feishu_app.App, 'messages', return_value=items),
            patch.object(feishu_app.App, 'bot_id', return_value='ou_botfixture'),
            patch.object(push, 'receipt', return_value=None),
            patch.object(
                push,
                'deliver_once',
                side_effect=[
                    {'status': 'sent'},
                    {'status': 'uncertain', 'detail': 'unverified'},
                    {'status': 'sent'},
                ],
            ),
            patch.object(d, 'respond', side_effect=respond),
        ):
            q._save({'group': bot.app.identity(), 'enabled_at': int(time.time()) - 150})
            q.poll(bot, Event())
            self.assertEqual(counts, [0, 1, 1])
            self.assertNotIn('only in memory', q.STATE.read_text())
            self.assertNotIn('sender', q.STATE.read_text())
            self.assertEqual(q.status(bot)['last_answer_mode'], 'gpt')
