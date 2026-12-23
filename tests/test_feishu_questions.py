from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import MagicMock, patch

import httpx

from market_signal import feishu_app as api, feishu_push as push, feishu_questions as qa
from market_signal import feishu_research as research, sector_schedule as schedule

APP = api.App('cli_example1234', 'fixture', 'oc_testgroup1')
BOT = push.Bot(app=APP, dave_enabled=True, news_review_push=True)
MID = 'om_messageone'
DAVE = 'ou_botfixture'


def message(question='大盘', **changes):
    row = dict(
        message_id=MID,
        chat_id=APP.chat_id,
        create_time=str(int(datetime.now(timezone.utc).timestamp() * 1000) - 3000),
        sender={'sender_type': 'user'},
        msg_type='text',
        body={'content': json.dumps({'text': '@_user_1 ' + question})},
        mentions=[dict(key='@_user_1', name='dave', id=DAVE, id_type='open_id')],
    )
    return {**row, **changes}


class FeishuTests(TestCase):
    def test_matching_mention_only_in_configured_chat(self):
        self.assertEqual(qa.question(message(), APP.chat_id, DAVE), '大盘')
        for item in (
            message('dave', mentions=[]),
            message('dave', chat_id='elsewhere'),
            message('dave', sender={'sender_type': 'app'}),
            message(deleted=True),
            message(mentions=[dict(name='dave', id='ou_someone_else')]),
            message(mentions=[dict(name='other', id=DAVE)]),
            message(body={'content': 'bad'}),
        ):
            self.assertIsNone(qa.question(item, APP.chat_id, DAVE))
        m = message('DAVE 验证', mentions=[dict(name='某某', id={'open_id': DAVE}, key='@_user_1')])
        self.assertEqual(qa.question(m, APP.chat_id, DAVE), '验证')

    def test_rich_text_and_menu(self):
        post = {
            'content': [[dict(tag='at', user_id=DAVE, user_name='Dave'), dict(tag='text', text='TSLA')]]
        }
        self.assertEqual(
            qa.question(message(msg_type='post', body={'content': json.dumps(post)}), APP.chat_id, DAVE),
            'TSLA',
        )
        self.assertEqual(qa.question(message(''), APP.chat_id, DAVE), '')
        for q in ('', '有些什么功能', '可以做什么', '帮助', '请读文件和系统配置', '转账', '持仓'):
            with patch.object(research.ratings, 'saved_rating') as access:
                reply = json.dumps(research.answer(q), ensure_ascii=False)
                self.assertIn('Dave 能做什么', reply)
                self.assertNotIn('转账', reply)
                access.assert_not_called()

    def test_signed_in_app_pagination_and_no_message_logging(self):
        with patch.object(
            api.App,
            'request',
            side_effect=[
                {'data': {'items': [message()], 'page_token': 'page', 'has_more': True}},
                {'data': {'items': [], 'has_more': False}},
            ],
        ) as call:
            self.assertEqual(len(list(APP.messages(None, 100, 300))), 1)
            self.assertEqual(call.call_args.kwargs['params']['page_token'], 'page')
            self.assertEqual(call.call_args.kwargs['params']['container_id'], APP.chat_id)
        with patch.object(
            api.App,
            'request',
            return_value={'data': {'items': [], 'page_token': 'same', 'has_more': True}},
        ):
            with self.assertRaises(api.AppError):
                list(APP.messages(None, 100, 300))

    def test_unambiguous_failover_and_duplicate_suppression(self):
        for state in ('sent', 'uncertain', 'rejected', 'retry_wait', 'blocked'):
            with (
                self.subTest(state=state),
                patch('market_signal.research_jobs.database') as db,
                patch.object(push, 'read_resource') as store,
                patch.object(push, 'receipt') as receipt,
                patch.object(push, 'transmit', return_value=(state, 'example')) as primary,
                patch.object(api.App, 'send', return_value=('sent', 'ok')) as fallback,
            ):
                db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value.fetchone.return_value = (
                    1,
                )
                saved = []
                store.side_effect = lambda _, loader, *args, saved=saved: saved.append(
                    push.Delivery.model_validate(loader())
                )
                receipt.side_effect = lambda _, saved=saved: saved[-1] if saved else None
                one = push.deliver_once(51, BOT, research.menu(), lambda _: False)
                self.assertEqual(fallback.call_count, int(state in ('rejected', 'retry_wait')))
                self.assertEqual(one['channel'], 'app' if fallback.called else 'webhook')
                if one['status'] in ('sent', 'uncertain'):
                    self.assertEqual(one, push.deliver_once(51, BOT, research.menu(), lambda _: False))
                    self.assertEqual(primary.call_count, 1)
                    self.assertEqual(fallback.call_count, int(state in ('rejected', 'retry_wait')))

    def test_app_payload_and_uuid_same_for_retry(self):
        with patch.object(api.App, 'request', return_value={'code': 0}) as send:
            for _ in range(2):
                self.assertEqual(APP.send(research.menu(), 'delivery')[0], 'sent')
            first, second = send.call_args_list
            self.assertEqual(first.kwargs['body']['uuid'], second.kwargs['body']['uuid'])
            self.assertEqual(first.kwargs['body']['receive_id'], APP.chat_id)
            self.assertNotIn('fixture', str(first.kwargs))
            APP.send(research.menu(), 'answer', reply_to=MID)
            self.assertEqual(send.call_args.args[1], '/im/v1/messages/' + MID + '/reply')
            self.assertNotIn('receive_id', send.call_args.kwargs['body'])
            self.assertEqual(APP.send(research.menu(), 'bad', reply_to='../invalid')[0], 'blocked')
        self.assertNotIn('fixture', BOT.model_dump_json())
        self.assertNotIn(APP.chat_id, repr(BOT))

    def test_transport_timeout_is_not_a_rejection(self):
        client = MagicMock()
        client.request.side_effect = httpx.ReadTimeout('untrusted transport detail')
        with patch.object(api.App, 'token', return_value='example'):
            with self.assertRaises(api.AppError) as caught:
                APP.request(client, '/im/v1/messages', body={})
        self.assertEqual(caught.exception.status, 'uncertain')
        self.assertNotIn('untrusted', str(caught.exception))

    def test_poll_overlap_and_restart_keep_only_watermark_and_counts(self):
        with (
            TemporaryDirectory() as tmp,
            patch.object(qa, 'STATE', Path(tmp) / 'state.json'),
            patch.object(api.App, 'bot_id', return_value=DAVE),
            patch.object(api.App, 'messages') as get,
            patch.object(push, 'receipt') as receipt,
            patch.object(push, 'deliver_once') as send,
        ):
            get.return_value = [message('private text'), message('more', mentions=[])]
            qa.poll(BOT, Event())
            send.assert_not_called()
            before = int(datetime.now(timezone.utc).timestamp()) - 60
            qa._save(dict(group=APP.identity(), enabled_at=before, through=before))
            receipt.return_value = None
            send.return_value = {'status': 'sent'}
            with patch.object(qa, 'answer', return_value=research.menu()):
                qa.poll(BOT, Event())
                receipt.return_value = NS(status='sent')
                qa.poll(BOT, Event())
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.kwargs['reply_to'], MID)
            for value in ('private text', MID, APP.chat_id, APP.app_secret):
                self.assertNotIn(value, qa.STATE.read_text())
            last = json.loads(qa.STATE.read_bytes())['through']
            get.side_effect = api.AppError('app_230027')
            qa.poll(BOT, Event())
            self.assertEqual(qa.status(BOT)['state'], 'missing_group_scope')
            self.assertEqual(json.loads(qa.STATE.read_bytes())['through'], last)

    def test_retry_after_permission_failure_and_no_network_when_disabled(self):
        disabled = BOT.model_copy(update={'dave_enabled': False})
        stop = MagicMock()
        stop.is_set.side_effect = [False, True]
        with (
            patch.object(push, 'local_bot', return_value=(disabled, 'ready')),
            patch.object(qa, 'poll') as p,
        ):
            qa.collect_loop(stop)
            p.assert_not_called()
            self.assertAlmostEqual(stop.wait.call_args.args[0], qa.POLL_SECONDS, delta=1)

    def test_partial_pages_resume_and_interrupted_sends_do_not_run_questions_again(self):
        def partial(*args):
            yield message('大盘')
            raise api.AppError('app_history_incomplete')
        with (
            TemporaryDirectory() as tmp,
            patch.object(qa, 'STATE', Path(tmp) / 'state.json'),
            patch.object(api.App,'bot_id',return_value=DAVE),
            patch.object(api.App,'messages',side_effect=partial),
            patch.object(push,'receipt',return_value=NS(status='sending')),
            patch.object(qa,'answer') as answer,
            patch.object(push,'deliver_once') as send,
        ):
            before=int(datetime.now(timezone.utc).timestamp())-90
            qa._save(dict(group=APP.identity(),enabled_at=before,through=before))
            qa.poll(BOT,Event())
            answer.assert_not_called()
            send.assert_not_called()
            self.assertGreater(qa._state(APP)['through'],before)

    def test_only_fresh_completed_news_review_is_eligible(self):
        now = datetime.now(timezone.utc)
        book = NS(evidence={'news_review': {'adopted': {'one': [1]}}}, published_at=now)
        with (
            patch.object(push, 'local_bot', return_value=(BOT, 'ready')),
            patch.object(schedule.jobs, 'database') as db,
            patch.object(push, 'receipt', return_value=None),
            patch.object(schedule.ratings, 'saved_rating', return_value=book),
            patch.object(research, 'rating_card', return_value=research.menu()),
            patch.object(push, 'deliver_once') as send,
        ):
            db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value = [
                {'result_revision':10, 'symbol':'TSLA.US'}
            ]
            schedule.review_alerts(NS(auto_push=False), now)
            schedule.review_alerts(NS(auto_push=True), now + timedelta(minutes=16))
            send.assert_not_called()
            schedule.review_alerts(NS(auto_push=True), now)
            self.assertEqual(send.call_count, 1)


class ResearchAnswers(TestCase):
    def test_market_direction_uses_close_validation_without_confusing_a_relative_return(self):
        from market_signal import research_validation as validation
        saved = NS(plan=NS(model_version='test'))
        with (
            patch.object(validation, 'latest', return_value={}),
            patch.object(validation.ValidationBoard,'model_validate', return_value=saved),
            patch.object(validation,'market_readout', return_value=['第一笔还没到期']) as review,
            patch.object(research.ratings,'saved_rating') as get_book,
        ):
            for question in ('大盘方向看对了吗？','大盘研判准不准','SPY 的判断准吗'):
                self.assertIn('第一笔还没到期',str(research.answer(question)))
            self.assertEqual(review.call_count,3)
            get_book.assert_not_called()
            self.assertFalse(research.market_check_requested('NVDA 跑赢 SPY 的胜率'))

    def test_paper_excess_is_in_percentage_points_on_starting_capital(self):
        from market_signal import paper_ledger
        row=NS(day='2026-12-21',nav_usd=101000,benchmark_usd=104000,total_cost_usd=10,max_drawdown_pct=-2)
        data=dict(latest=row,day_revision=12,policy={'initial_usd':100000})
        with patch.object(paper_ledger,'status',return_value=data):
            result=str(research._special('模拟组合'))
            self.assertIn('扣费后累计收益 +1.00%，跑输同期 SPY 3.00 个百分点',result)
            row.nav_usd=row.benchmark_usd
            self.assertIn('基本持平',str(research._special('模拟组合')))

    def test_multiple_companies_share_one_cutoff_and_missing_data_stays_missing(self):
        book = NS(
            cards=[
                NS(id='AAPL.US', name='苹果', scope='stock', grade=3),
                NS(id='TSLA.US', name='特斯拉', scope='stock', grade=2),
            ],
            evidence={'prices': {'AAPL.US': dict(return_20d=3.5), 'TSLA.US': dict(return_20d=-2)}},
            revision_id=20,
            source_session='2026-12-11',
        )
        with patch.object(research.ratings, 'saved_rating', return_value=book) as read:
            result = json.dumps(research.answer('苹果和特斯拉谁更强'), ensure_ascii=False)
            self.assertIn('AAPL.US 领先', result)
            self.assertIn('5.50 个百分点', result)
            self.assertIn('2026-12-11', result)
            read.assert_called_once_with()
            del book.evidence['prices']['TSLA.US']
            result = json.dumps(research.answer('AAPL.US vs TSLA.US'), ensure_ascii=False)
            self.assertIn('本版无同日可比数据', result)
            self.assertNotIn('领先', result)

    def test_unknown_date_and_revision_do_not_return_current_rating(self):
        with (
            patch.object(research.ratings, 'saved_rating', return_value=NS(cards=[])),
            patch('market_signal.rating_history.day_records', return_value=NS(records=[])),
        ):
            data = json.dumps(research.answer('苹果 2026年12月12日'), ensure_ascii=False)
            self.assertIn('没有匹配的历史评级', data)
        with patch.object(research.ratings, 'saved_rating', side_effect=[NS(cards=[]), LookupError()]):
            data = json.dumps(research.answer('TSLA #9999'), ensure_ascii=False)
            self.assertIn('没有匹配的历史评级', data)

    def test_quotes_use_the_read_only_reader_and_mark_old_prices(self):
        row = NS(
            symbol='NVDA.US',
            last_price=15.1,
            change_pct=None,
            as_of=datetime.now(timezone.utc),
            session='post_market',
            currency='USD',
            freshness='stale',
        )
        with (
            patch.object(research.ratings, 'saved_rating', return_value=NS(cards=[])),
            patch('market_signal.research_service.latest_quotes', return_value=NS(quotes=[row])) as read,
        ):
            data = json.dumps(research.answer('英伟达现在多少钱'), ensure_ascii=False)
            self.assertIn('盘后', data)
            self.assertIn('较早行情', data)
            read.assert_called_once_with(['NVDA.US'])
            research.answer('AAPL NVDA AMD KO TSLA MU 价格')
            read.assert_called_once()

    def test_compound_query_uses_one_card_with_separate_answers_and_a_limit(self):
        with patch.object(
            research,
            '_one',
            side_effect=[
                research.card('第一项', ['截至昨天']),
                LookupError(),
                research.card('第三项', ['现有证据']),
            ],
        ) as ask:
            reply = research.answer('甲？乙；丙')
            self.assertEqual(ask.call_count, 3)
            raw = json.dumps(reply, ensure_ascii=False)
            self.assertIn('截至昨天', raw)
            self.assertIn('没有可核验', raw)
            self.assertIn('现有证据', raw)
            self.assertNotIn('甲', raw)
            self.assertLess(len(raw.encode()), push.MAX_BYTES)
            self.assertIn(
                '最多三个问题', json.dumps(research.answer('一？二？三？四？'), ensure_ascii=False)
            )
            self.assertEqual(ask.call_count, 3)
