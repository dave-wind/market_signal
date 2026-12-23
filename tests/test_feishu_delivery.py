"""All transports in this suite are local doubles; no chat, account or live DB access."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import MagicMock, patch

from market_signal import briefing_ratings as br
from market_signal import feishu_app, feishu_push as push, research_jobs as jobs, sector_schedule as clock
from market_signal import sector_digest as digest, sector_news as news
from market_signal.resource_store import ResourceUnavailable
from test_feishu_questions import APP, BOT
from test_research_jobs import job
from test_sector_briefings import fixture

NOW = datetime(2026, 12, 21, 19, tzinfo=UTC)


def brief(period='mid', at=NOW):
    return news.BriefTask(period=period, bucket='scheduled', day=at.date(),
                          deadline=at+timedelta(minutes=40), push=True, config_digest='test', engine='mock')


def saved(status, rid=11, at=NOW, **kwargs):
    return push.Delivery(revision=rid, status=status, at=at, attempt=1, detail='test',
                         payload_hash='test', **kwargs)


class OutboxTests(TestCase):
    def test_push_requested_during_preview_survives_restart_without_changing_the_report(self):
        task=brief('manual').model_copy(update={'push':False})
        preview=NS(id='preview',status='running',task=task)
        cfg=NS(enabled=True,auto_push=False,codex_review=False,manual_period_minutes=10)
        stored={}
        def record(key,load,*args):
            stored[key]=load()
        with (
            patch.object(clock.news,'settings',return_value=cfg),
            patch.object(clock,'make',return_value=task.model_copy(update={'push':True})),
            patch.object(clock,'enqueue',return_value=preview),
            patch.object(clock,'read_resource',side_effect=record),
            patch.object(push,'local_bot',return_value=(BOT,'ready')),
            patch.object(push,'receipt',return_value=None),
            patch.object(push,'push') as send,
            patch.object(clock,'committed_resource',side_effect=lambda k,m:(1,NOW,stored[k])),
            patch.object(digest,'read') as read,
        ):
            self.assertIs(clock.manual(push=True),preview)
            send.assert_not_called()
            report=fixture()
            report.created_at=report.snapshot.cutoff=NOW
            report.key=digest.OUTPUT+digest.identity(task)
            read.return_value=(42,report)
            clock._briefing(cfg,NOW,dict(job_id='preview',task_json=task.model_dump_json(),result_revision=42))
            send.assert_called_once_with(42,automatic=True)
            self.assertFalse(task.push)

    def test_outbox_is_not_the_recent_page_and_bad_item_does_not_stop_later_items(self):
        task = brief()
        cfg = NS(auto_push=True, codex_review=False)
        report = fixture()
        report.key = digest.OUTPUT + digest.identity(task)
        report.created_at = report.snapshot.cutoff = NOW
        report.snapshot.period = task.period
        entries = [{'task_json':task.model_dump_json(), 'result_revision':r} for r in range(41)]
        with (
            patch.object(clock, 'recent', side_effect=AssertionError('dashboard limit')),
            patch.object(jobs,'database') as db,
            patch.object(push,'receipt',side_effect=lambda rid: saved('sent',rid) if 0<rid<40 else None),
            patch.object(digest,'read',side_effect=[ResourceUnavailable(),(40,report)]),
            patch.object(push,'local_bot',return_value=(BOT,'ready')),
            patch.object(push,'push') as send,
        ):
            cur=db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchall.return_value=entries
            clock.reconcile(cfg,NOW)
            self.assertNotIn('LIMIT',cur.execute.call_args.args[0])
            send.assert_called_once_with(40,automatic=True)

    def test_disabled_or_unconfirmed_or_not_due_does_not_retry(self):
        task=brief()
        row={'task_json':task.model_dump_json(),'result_revision':11}
        cfg=NS(auto_push=False, codex_review=False)
        with patch.object(push,'receipt',return_value=saved('retry_wait')) as receipt, patch.object(digest,'read') as read:
            clock._briefing(cfg,NOW,row)
            cfg.auto_push=True
            for status in ['blocked','rejected','sending','uncertain','sent']:
                receipt.return_value=saved(status)
                clock._briefing(cfg,NOW,row)
            receipt.return_value=saved('retry_wait',retry_at=NOW+timedelta(seconds=30))
            clock._briefing(cfg,NOW,row)
            read.assert_not_called()

    def test_market_boundary_includes_half_day_and_does_not_relabel_pre_as_live(self):
        report=fixture()
        for kind,cutoff,boundary in [
            ('pre','2026-12-21T14:10:00Z','2026-12-21T14:30:00Z'),
            ('late','2026-12-21T20:35:00Z','2026-12-21T21:00:00Z'),
            ('late','2026-11-27T17:35:00Z','2026-11-27T18:00:00Z'),
            ('mid','2026-07-01T19:45:00Z','2026-07-01T20:00:00Z'),
        ]:
            report.snapshot.period=kind
            report.created_at=report.snapshot.cutoff=datetime.fromisoformat(cutoff)
            moment=datetime.fromisoformat(boundary)
            with self.subTest(kind=kind,at=boundary):
                self.assertFalse(push.stale(report,moment-timedelta(microseconds=1)))
                self.assertTrue(push.stale(report,moment))

    def test_news_review_beyond_32_and_damaged_first_revision(self):
        from market_signal import feishu_research
        entries=[{'result_revision':rid,'symbol':'KO.US'} for rid in range(35)]
        book=NS(published_at=NOW,evidence={'news_review':{'adopted':{'event':1}}})
        with (
            patch.object(clock,'_completed',return_value=entries),
            patch.object(push,'receipt',side_effect=lambda rid: saved('sent',rid) if 0<rid<34 else None),
            patch.object(push,'local_bot',return_value=(BOT,'ready')),
            patch.object(clock.ratings,'saved_rating',side_effect=[LookupError(),book]),
            patch.object(feishu_research,'rating_card',return_value={}),
            patch.object(push,'deliver_once') as send,
        ):
            clock.review_alerts(NS(auto_push=True),NOW)
            self.assertEqual(send.call_args.args[0],34)
            send.assert_called_once()

    def test_producer_retries_connection_failures_inside_original_deadline_only(self):
        at=datetime.now(UTC)
        def fail(task, reason):
            claim=jobs.Claim(job=job(task=task,attempt=3,max_attempts=3),token='only-owner')
            with patch.object(jobs,'database') as db:
                jobs.fail(claim,'source_unavailable',reason,retryable=True)
                cur=db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
                return cur.execute.call_args.args[1]
        task=brief(at=at)
        first=fail(task,'网络连接失败（ConnectError）')
        self.assertEqual((first[0],first[6],first[8]),('retry_wait',300,4))
        self.assertEqual(fail(task,'网络传输超时（ReadTimeout）')[0],'failed')
        self.assertEqual(fail(task.model_copy(update={'deadline':at+timedelta(minutes=2)}),'ConnectError')[0],'failed')

    def test_slot_independent_of_short_chart_and_duplicate_watchlist_rows(self):
        before=br.Mark(revision=10,grade=4,available_at=NOW-timedelta(hours=2))
        current=br.Mark(revision=18,grade=3,available_at=NOW)
        with (
            patch.object(br.watchlist,'list_followed',return_value=[NS(symbol='XLE.US',name='能源')]),
            patch.object(br,'_marks',side_effect=[{'XLE.US':current},{'XLE.US':before}]),
            patch.object(br,'history',return_value=[]),
            patch.object(br,'edition_ready',return_value=True),
        ):
            panel=br.freeze('pre',NOW,{'XLE.US':{'name':'能源'}})
        self.assertEqual(len(panel.rows),1)
        result=str(br.trend_sections(NS(rating_changes=panel,period='pre',cutoff=NOW)))
        self.assertNotIn('暂未入库',result)
        self.assertIn('↓ 1 项下调',result)
        self.assertIn('4→3',result)


class DeliveryTests(TestCase):
    def setUp(self):
        self.log=[]
        def store(key, loader, *args):
            self.log.append(push.Delivery.model_validate(loader()))
        db=self.enterContext(patch.object(jobs,'database'))
        self.cur=db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
        self.cur.fetchone.return_value=(1,)
        self.enterContext(patch.object(push,'read_resource',side_effect=store))
        self.enterContext(patch.object(push,'receipt',side_effect=lambda key:self.log[-1] if self.log else None))
        self.webhook=self.enterContext(patch.object(push,'transmit',return_value=('retry_wait','http_429')))
        self.app=self.enterContext(patch.object(feishu_app.App,'send',return_value=('rejected','app_rejected')))

    def send(self, **kwargs):
        return push.deliver_once(11,BOT,{},lambda at:False,**kwargs)

    def test_temporary_webhook_failure_survives_permanent_fallback_rejection(self):
        self.assertEqual(self.send()['status'],'retry_wait')
        self.send()
        self.webhook.assert_called_once()
        self.log[-1].retry_at=NOW-timedelta(days=900)
        self.webhook.return_value=('sent','ok')
        self.assertEqual(self.send()['status'],'sent')
        self.send()
        self.assertEqual(self.webhook.call_count,2)
        self.app.assert_called_once()

    def test_unknown_fallback_is_never_retried_even_manually(self):
        self.app.return_value=('uncertain','app_transport_unknown')
        self.assertEqual(self.send()['status'],'uncertain')
        self.assertEqual(self.send(retry_rejected=True)['status'],'uncertain')
        self.webhook.assert_called_once()
        self.app.assert_called_once()

    def test_delivery_expiring_before_next_retry_is_terminal(self):
        deadline=datetime.now(UTC)+timedelta(seconds=30)
        self.assertEqual(push.deliver_once(11,BOT,{},lambda at:at>=deadline)['detail'],'retry_after_expiry')
        self.assertEqual(self.send()['status'],'blocked')
        self.webhook.assert_called_once()

    def test_recover_interrupted_sends_only_after_lock_release(self):
        self.cur.fetchall.return_value=[(push.PREFIX+'11',)]
        self.log.append(saved('sending',at=NOW-timedelta(seconds=50)))
        self.cur.fetchone.return_value=(0,)
        push.recover_interrupted(NOW)
        self.assertEqual(self.log[-1].status,'sending')
        self.cur.fetchone.return_value=(1,)
        push.recover_interrupted(NOW)
        self.assertEqual(self.log[-1].status,'uncertain')
        self.send()
        self.webhook.assert_not_called()
        self.app.assert_not_called()

    def test_same_day_makeup_does_not_repeat_unconfirmed_primary(self):
        at=datetime.now(UTC)
        with patch.object(clock,'scheduled_revisions',return_value=[(12,'mid')]), \
             patch.object(push,'receipt',side_effect=lambda rid: saved('uncertain',rid) if rid==12 else None):
            result=self.send(slot=(at.astimezone(push.NY).date(),'mid'))
        self.assertEqual(result['detail'],'slot_unconfirmed')
        self.webhook.assert_not_called()

    def test_app_checks_expiry_after_authentication(self):
        client=MagicMock()
        with patch.object(feishu_app.App,'token',return_value='not-used'):
            with self.assertRaises(feishu_app.AppError) as exc:
                APP.request(client,'/im/v1/messages',body={},expired=lambda _:True)
        self.assertEqual(exc.exception.status,'blocked')
        client.request.assert_not_called()
