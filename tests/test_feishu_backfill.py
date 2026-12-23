import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch

from test_feishu_questions import APP, BOT, DAVE, MID, message

from market_signal import feishu_backfill as fb
from market_signal import feishu_push as push
from market_signal import feishu_questions as qa

DAY = date(2026, 12, 22)
NOW = datetime(2026, 12, 22, 22, 30, tzinfo=UTC)
TASK = fb.backfill.Task(day=DAY, period='close', source_job_id='a' * 32, source_revision=3)


def line(status):
    report = NS(
        task=TASK,
        generated_at=NOW,
        frozen_at=NOW - timedelta(hours=1),
        audit=NS(through=DAY, checked=21, sessions=64, gaps=['宏观暂缺'], review=[]),
        cards=[NS(id='US_MARKET', grade=3, name='市场'), NS(id='XLK.US', grade=4, name='信息技术')],
    )
    job = NS(id='b' * 32, status=status, progress=30, result_revision=21, task=TASK, finished_at=NOW)
    return {
        'period': 'close',
        'state': status,
        'label': '收盘',
        'job': job,
        'report': report,
        'verification': {'status': 'matched'},
    }


class FeishuBackfillTest(TestCase):
    def test_complete_commands_relative_days_and_no_accidental_runs(self):
        for q in [
            '补录 昨天 收盘',
            '请帮我补录12月22日的收盘研判',
            '22号收盘补录',
            '补录 2026-12-22 收盘',
            '补录一下12/22收盘',
        ]:
            self.assertEqual(fb.parse(q, NOW), (DAY, 'close', True))
        self.assertEqual(fb.parse('查看补录结果 2026-12-22', NOW), (DAY, None, False))
        self.assertEqual(fb.parse('补录进度', NOW), (None, None, False))
        self.assertEqual(
            fb.parse('补录12月31号', datetime(2027, 1, 1, tzinfo=UTC))[0], date(2026, 12, 31)
        )
        with patch.object(fb.backfill, 'enqueue') as invoke, patch.object(fb.backfill, 'board') as board:
            for q in (
                '补录',
                '不要补录昨天',
                '你能补录吗？',
                '补录 昨天;发送报告',
                '补录 2026-02-30',
                '补录昨天今天',
                '补录昨天 盘前 收盘',
                '补录 22号 读取配置',
            ):
                self.assertIn('补录', str(fb.handle(q, BOT, NOW)))
            self.assertIsNone(fb.handle('你好', BOT, NOW))
            invoke.assert_not_called()
            board.assert_not_called()

    def test_authenticated_poll_routes_before_dialog_and_never_stores_raw_chat(self):
        with (
            TemporaryDirectory() as tmp,
            patch.object(qa, 'STATE', Path(tmp) / 'test.json'),
            patch.object(type(APP), 'bot_id', return_value=DAVE),
            patch.object(
                type(APP),
                'messages',
                return_value=[
                    message('补录 昨天', mentions=[]),
                    message('补录 昨天', chat_id='other'),
                    message('补录 昨天'),
                ],
            ),
            patch.object(push, 'receipt', return_value=None),
            patch.object(push, 'deliver_once', return_value={'status': 'sent'}) as send,
            patch.object(qa.dave_dialog, 'respond') as dialog,
            patch.object(fb, 'handle', return_value=fb.card('补录', ['已排队'])) as handler,
        ):
            qa._save({'group': APP.identity(), 'enabled_at': int(datetime.now(UTC).timestamp()) - 30})
            qa.poll(BOT.model_copy(update={'dave_gpt': True}), Event())
            self.assertEqual(handler.call_count, 1)
            self.assertEqual(handler.call_args.args[0], '补录 昨天')
            self.assertEqual(send.call_args.kwargs['reply_to'], MID)
            self.assertNotIn(MID, qa.STATE.read_text())
            dialog.assert_not_called()

    def test_status_does_not_submit_and_repeated_commands_reuse(self):
        row = line('succeeded')
        with (
            patch.object(fb.backfill, 'board', return_value={'day': DAY, 'items': [row]}),
            patch.object(fb.backfill, 'enqueue') as submit,
            patch.object(fb, 'read_resource') as save,
        ):
            for q in ['补录 昨天 收盘', '查看补录 昨天', '补录进度']:
                payload = fb.handle(q, BOT, NOW)
                self.assertIn('事后补研', str(payload))
                self.assertIn('宏观暂缺', str(payload))
                self.assertIn('turquoise', str(payload))
                table = payload['card']['elements'][-1]
                self.assertEqual([col['width'] for col in table['columns']], ['152px', '80px'])
                self.assertLess(len(json.dumps(payload, ensure_ascii=False).encode()), push.MAX_BYTES)
            submit.assert_not_called()
            save.assert_not_called()

    def test_pending_notice_is_deduplicated_and_group_scoped(self):
        row = line('running')
        data = {'day': DAY, 'items': [row]}
        with (
            patch.object(fb.backfill, 'board', return_value=data),
            patch.object(fb, 'read_resource') as save,
        ):
            fb.handle('补录 昨天 收盘', BOT, NOW)
            fb.handle('补录 昨天', BOT, NOW)
            key = save.call_args.args[0]
            self.assertEqual(save.call_args_list[0].args[0], key)
            self.assertIn(APP.identity(), key)
            self.assertNotIn(APP.chat_id, key)
            self.assertLessEqual(len(key), 160)
            notice = save.call_args.args[1]()
        job = row['job']
        with (
            patch.object(fb.jobs, 'database') as db,
            patch.object(fb, 'committed_resource', return_value=(42, None, notice)),
            patch.object(fb.jobs, 'get_job', return_value=job),
            patch.object(fb.backfill, 'result', return_value=row['report']),
            patch.object(fb.backfill, 'verification', return_value={'status': 'matched'}),
            patch.object(push, 'receipt', return_value=None) as receipt,
            patch.object(push, 'deliver_once') as deliver,
        ):
            db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value.fetchall.return_value = [
                (42, key)
            ]
            fb.flush(BOT, NOW)
            deliver.assert_not_called()
            job.status = 'succeeded'
            fb.flush(BOT, NOW)
            self.assertEqual(deliver.call_args.args[0], 42)
            self.assertIn('事后补研', str(deliver.call_args.args[2]))
            for status in ('sent', 'uncertain', 'rejected'):
                receipt.return_value = NS(status=status)
                fb.flush(BOT, NOW)
            self.assertEqual(deliver.call_count, 1)

    def test_auto_job_is_not_registered_again_by_a_manual_mention(self):
        row = line('running')
        row['job'].task = TASK.model_copy(update={'automatic': True})
        with (
            patch.object(fb.backfill, 'board', return_value={'day': DAY, 'items': [row]}),
            patch.object(fb, 'read_resource') as save,
            patch.object(fb.backfill, 'enqueue') as enqueue,
        ):
            self.assertIn('跨日只存档', str(fb.handle('补录 昨天 收盘', BOT, NOW)))
            save.assert_not_called()
            enqueue.assert_not_called()

    def test_overlapping_notices_and_more_than_32_items_do_not_repeat_or_hide_a_job(self):
        notices = [(i, str(i)) for i in range(1, 36)]
        def load(key, model, rid):
            ids = ['first', 'second'] if rid == 1 else ['second', 'third'] if rid == 2 else [key]
            return rid, NOW, fb.Notice(requested_at=NOW, job_ids=ids).model_dump(mode='json')
        def job(key):
            if key == '3':
                raise LookupError('bad record')
            return NS(id=key, task=TASK, status='succeeded')
        with (
            patch.object(fb.jobs,'database') as db,
            patch.object(fb,'committed_resource',side_effect=load),
            patch.object(fb.jobs,'get_job',side_effect=job),
            patch.object(push,'receipt',return_value=None) as receipt,
            patch.object(fb,'_notify_today') as send,
        ):
            cur=db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchall.return_value=notices
            fb.flush(BOT,NOW)
            self.assertNotIn('LIMIT',cur.execute.call_args.args[0])
            ids=[j.id for call in send.call_args_list for j in call.args[2]]
            self.assertEqual(ids[:3],['first','second','third'])
            self.assertEqual(ids[-1],'35')
            self.assertEqual(len(ids),len(set(ids)))
            send.reset_mock()
            receipt.side_effect=lambda rid: NS(status='sent') if rid==1 else None
            fb.flush(BOT,NOW)
            self.assertEqual([j.id for j in send.call_args_list[0].args[2]],['third'])

    def test_notification_uses_frozen_beijing_day_for_each_slot_and_rechecks_midnight(self):
        close = line('succeeded')
        pre = line('succeeded')
        pre['job'].task = TASK.model_copy(update={'period': 'pre'})
        pre['report'].frozen_at = NOW - timedelta(hours=9)
        # Both sessions belong to Dec 22 NY. Beijing is already Dec 23 for the close.
        midnight = datetime(2026, 12, 23, 16, tzinfo=UTC)
        with (
            patch.object(
                fb.backfill, 'result', side_effect=lambda j: (pre if j is pre['job'] else close)['report']
            ),
            patch.object(fb.backfill, 'verification', return_value={'status': 'matched'}),
            patch.object(push, 'deliver_once') as deliver,
        ):
            fb._notify_today(90, BOT, [pre['job'], close['job']], NOW)
            self.assertNotIn('盘前', str(deliver.call_args.args[2]))
            self.assertIn('收盘', str(deliver.call_args.args[2]))
            expired = deliver.call_args.args[3]
            self.assertFalse(expired(midnight - timedelta(microseconds=1)))
            self.assertTrue(expired(midnight))
            fb._notify_today(90, BOT, [close['job']], midnight)
            close['job'].finished_at = close['report'].generated_at = midnight
            fb._notify_today(90, BOT, [close['job']], midnight)
            self.assertEqual(deliver.call_count, 1)

    def test_outbox_resumes_successes_only_and_respects_receipts_and_push_settings(self):
        row = line('succeeded')
        j = row['job']
        j.task = TASK.model_copy(update={'automatic': True})
        cfg = NS(enabled=True, auto_push=True)
        with (
            patch.object(push, 'local_bot', return_value=(BOT, 'ready')),
            patch.object(fb.jobs, 'database') as db,
            patch.object(fb.jobs, 'get_job', return_value=j),
            patch.object(push, 'receipt', return_value=None) as receipt,
            patch.object(fb, '_notify_today') as send,
        ):
            cur = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchall.return_value = [(j.id, j.result_revision)]
            fb.flush_automatic(cfg, NOW)
            send.assert_called_once_with(j.result_revision, BOT, [j], NOW)
            self.assertEqual(cur.execute.call_args.args[1][1], datetime(2026, 12, 22, 16))
            for status in ['sent', 'sending', 'uncertain', 'rejected', 'retry_wait']:
                receipt.return_value = NS(status=status, retry_at=NOW + timedelta(seconds=10))
                fb.flush_automatic(cfg, NOW)
            receipt.return_value = None
            j.task = TASK
            fb.flush_automatic(cfg, NOW)
            j.task = TASK.model_copy(update={'automatic': True})
            cfg.auto_push = False
            fb.flush_automatic(cfg, NOW)
            self.assertEqual(send.call_count, 1)
