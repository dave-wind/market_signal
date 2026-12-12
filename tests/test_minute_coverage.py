"""Future launch fixtures remain isolated from the production clock and database."""
from datetime import date,datetime,timedelta,timezone
from unittest import TestCase
from unittest.mock import patch,MagicMock

from fastapi.testclient import TestClient

from market_signal import minute_coverage as coverage,minute_research,job_worker,research_jobs as jobs
from market_signal import equity_sessions as hours,resource_store as resources
from market_signal.event_models import ResearchTask
from market_signal.minute_models import MinuteBar,MinuteSeries
from market_signal.api import app
from test_research_jobs import job


def ny(text):return datetime.fromisoformat(text).replace(tzinfo=hours.NY)


def task(now):
    clock=now.astimezone(timezone.utc)
    return ResearchTask(kind='minute-coverage',through=date(2026,12,4),
        bucket=clock.replace(minute=clock.minute//15*15,second=0,microsecond=0).strftime('%Y-%m-%dT%H:%M'))


class Memory:
    def __init__(self):self.values={}
    def update(self,key,loader,model,ttl,reuse,**kwargs):
        old=self.values.get(key)
        if old and reuse(old):return old
        raw=model.model_validate(loader(old)).model_dump(mode='json');self.values[key]=raw;return raw


class Fixture:
    def __init__(self,now,missing=None,wrong=None,zero=None,maintenance=False,unavailable=False):
        self.now=now;self.missing=missing;self.wrong=wrong;self.zero=zero
        self.maintenance=maintenance;self.unavailable=unavailable;self.calls=[]
    def capture(self,provider,symbol,day,refresh=False):
        self.calls.append((symbol,day,refresh))
        if self.unavailable:raise resources.ResourceUnavailable('isolated source failure')
        start=datetime.combine(day,datetime.min.time(),hours.NY);bars=[]
        for i in range(1440):
            opened=(start+i*hours.MINUTE).astimezone(timezone.utc)
            if opened+hours.MINUTE>self.now:break
            phase=hours.session_at(opened)
            if self.maintenance and opened.astimezone(hours.NY).hour==20:phase='overnight'
            if not phase or opened==self.missing:continue
            bars.append(MinuteBar(opened_at=opened,close=100,volume=0 if opened==self.zero else 100,
                session='post' if opened==self.wrong else phase))
        series=MinuteSeries(symbol=symbol,day=day,fetched_at=self.now,source='ISOLATED FIXTURE',
            source_rows=len(bars),source_sha256='a'*64,bars=bars)
        series._resource_revision=42
        return series


class CoverageTests(TestCase):
    def run_build(self,now,fixture,memory,previous=None,spec=None):
        with patch.object(coverage,'update_on_change',side_effect=memory.update),patch.object(minute_research,'capture',side_effect=fixture.capture):
            return coverage.build(spec or task(now),object(),now,previous)

    def test_prelaunch_does_not_enqueue_or_request_a_provider(self):
        now=ny('2026-12-06T20:59:00')
        with patch.object(coverage,'saved',return_value=None),patch.object(minute_research,'capture') as fetch:
            self.assertIsNone(coverage.request(now,date(2026,12,4)))
            state=coverage.view(now)
        fetch.assert_not_called();self.assertEqual(state.phase,'awaiting_launch')
        self.assertEqual(state.next_check_at,ny('2026-12-06T21:15:00'))
        with patch.object(coverage,'saved',return_value=None),patch.object(minute_research,'capture') as fetch:
            response=TestClient(app).get('/v1/research/minute-coverage')
        self.assertEqual(response.status_code,200);fetch.assert_not_called()

    def test_actual_cutoff_crosses_midnight_with_two_calendar_archives_and_one_trade_date(self):
        now=ny('2026-12-07T00:34:00');fixture=Fixture(now)
        report=self.run_build(now,fixture,Memory())
        self.assertEqual(report.days[0].through,date(2026,12,7))
        self.assertEqual(report.as_of,ny('2026-12-07T00:32:00'))
        for row in report.days[0].rows:
            self.assertEqual((row.expected,row.covered,row.status),(212,212,'collecting'))
            self.assertEqual([s.day for s in row.sources],[date(2026,12,6),date(2026,12,7)])
        self.assertEqual(len(fixture.calls),8);self.assertFalse(report.days[0].final)

    def test_full_day_counts_zero_trades_without_hiding_missing_or_wrong_session(self):
        now=ny('2026-12-07T20:10:00')
        fixture=Fixture(now,missing=ny('2026-12-07T00:10:00'),wrong=ny('2026-12-07T00:11:00'),zero=ny('2026-12-07T00:12:00'))
        report=self.run_build(now,fixture,Memory());day=report.days[0]
        for row in day.rows:
            self.assertEqual((row.expected,row.covered,row.missing,row.wrong_session,row.zero_volume),(1380,1378,1,1,1))
            self.assertEqual(row.status,'gaps')
        self.assertFalse(day.final);self.assertEqual(report.remaining_closed_days,1)

    def test_maintenance_records_are_isolated_from_coverage_and_reaction_counts(self):
        now=ny('2026-12-07T20:47:00');fixture=Fixture(now,maintenance=True)
        report=self.run_build(now,fixture,Memory())
        self.assertEqual(coverage.phase_at(now),'maintenance')
        self.assertEqual(report.days[0].rows[0].covered,1380)
        self.assertEqual(len(report.maintenance),4)
        self.assertTrue(all(c.excluded_records==45 and c.excluded_traded==45 and not c.finished for c in report.maintenance))
        self.assertLessEqual(len(fixture.calls),24)

    def test_same_slot_recovery_reuses_committed_days_without_more_prices(self):
        now=ny('2026-12-07T20:10:00');memory=Memory();fixture=Fixture(now);spec=task(now)
        first=self.run_build(now,fixture,memory,spec=spec);count=len(fixture.calls)
        second=self.run_build(now,fixture,memory,spec=spec)
        # The ongoing maintenance check shares the live cache; day recovery itself never recaptures.
        self.assertEqual(second.days,first.days)
        self.assertEqual(sum(d==date(2026,12,6) for _,d,_ in fixture.calls),4)
        self.assertEqual(len(fixture.calls)-count,4)

    def test_delayed_same_slot_recovery_does_not_move_the_live_coverage_clock_forward(self):
        now=ny('2026-12-07T10:00:00');memory=Memory();spec=task(now)
        first=self.run_build(now,Fixture(now),memory,spec=spec)
        later=now+timedelta(minutes=40);fixture=Fixture(later)
        second=self.run_build(later,fixture,memory,first,spec)
        self.assertEqual(second.as_of,first.as_of);self.assertEqual(fixture.calls,[])
        with patch.object(coverage,'saved',return_value=second):self.assertTrue(coverage.view(later).stale)

    def test_long_downtime_catches_up_in_order_and_keeps_the_live_day_in_budget(self):
        now=ny('2026-12-10T13:00:00');memory=Memory();fixture=Fixture(now)
        report=self.run_build(now,fixture,memory)
        self.assertEqual([d.through for d in report.days],[date(2026,12,7),date(2026,12,8),date(2026,12,10)])
        self.assertEqual(report.audited_through,date(2026,12,8));self.assertEqual(report.remaining_closed_days,1)
        self.assertLessEqual(len(fixture.calls),24)
        later=now+timedelta(minutes=15);second=self.run_build(later,Fixture(later),memory,report)
        self.assertEqual(second.audited_through,date(2026,12,9));self.assertEqual(second.remaining_closed_days,0)

    def test_failed_first_day_never_skips_the_cursor_and_retries_are_bounded_and_durable(self):
        now=ny('2026-12-10T13:00:00');memory=Memory();previous=None
        for i in range(4):
            clock=now+i*timedelta(minutes=15);fixture=Fixture(clock,unavailable=True)
            report=self.run_build(clock,fixture,memory,previous)
            first=coverage.CoverageDay.model_validate(memory.values[coverage.day_key(date(2026,12,7))])
            self.assertEqual(first.attempts,min(i+1,3))
            self.assertTrue(all(r.status=='unavailable' for r in first.rows))
            if i<2:self.assertIsNone(report.audited_through)
            if i==2:self.assertEqual(report.audited_through,date(2026,12,8))
            if i==3:self.assertNotIn(date(2026,12,6),[day for _,day,_ in fixture.calls])
            previous=report

    def test_retry_can_repair_a_late_archive_and_source_revision_remains_explicit(self):
        now=ny('2026-12-07T20:10:00');memory=Memory()
        first=self.run_build(now,Fixture(now,missing=ny('2026-12-06T23:50:00')),memory)
        later=now+timedelta(minutes=15);fixture=Fixture(later)
        second=self.run_build(later,fixture,memory,first)
        self.assertTrue(second.days[0].final);self.assertEqual(second.days[0].attempts,2)
        self.assertEqual(second.audited_through,date(2026,12,7))
        self.assertTrue(any(refresh for _,_,refresh in fixture.calls))
        self.assertTrue(all(s.revision==42 for r in second.days[0].rows for s in r.sources))

    def test_holidays_half_days_and_stale_reads_do_not_change_regular_closes(self):
        self.assertEqual(coverage.phase_at(ny('2026-12-24T17:10:00')),'closed')
        self.assertEqual(coverage.finished_day(ny('2026-12-24T17:10:00')),date(2026,12,24))
        self.assertEqual(coverage.phase_at(ny('2027-01-17T21:30:00')),'closed')
        now=ny('2026-12-07T10:00:00');report=self.run_build(now,Fixture(now),Memory())
        with patch.object(coverage,'saved',return_value=report),patch.object(minute_research,'capture') as fetch:
            state=coverage.view(now+timedelta(minutes=50))
        self.assertTrue(state.stale);fetch.assert_not_called()

    def test_scheduler_admits_independent_coverage_and_keeps_events_after_coverage_failure(self):
        now=ny('2026-12-07T10:00:00');spec=task(now)
        with patch.object(job_worker.rating_schedule,'tick'),patch.object(jobs,'enqueue_validation'),\
             patch('market_signal.annual_review.request',side_effect=resources.ResourceUnavailable('isolated')),\
             patch('market_signal.storage_archive.request',return_value=None),\
             patch('market_signal.model_experiments.ensure_continuations'),patch('market_signal.model_experiments.plans',return_value=[]),\
             patch.object(coverage,'request',return_value=spec),patch.object(jobs,'enqueue_research') as enqueue:
            enqueue.side_effect=lambda spec:(_ for _ in ()).throw(resources.ResourceUnavailable('isolated')) if spec.kind=='minute-coverage' else 'event admitted'
            result=job_worker.admit_scheduled(now)
        self.assertEqual(result['Event research'],'event admitted')
        self.assertEqual([c.args[0].kind for c in enqueue.call_args_list],['minute-coverage','event-study'])

    def test_worker_and_job_results_use_the_coverage_contract(self):
        now=ny('2026-12-07T10:00:00');spec=task(now);report=self.run_build(now,Fixture(now),Memory())
        claimed=jobs.Claim(job=job(task=spec,model_version=coverage.VERSION,status='running',attempt=2),token='new-owner')
        with patch.object(coverage,'publish') as publish,patch.object(job_worker,'committed_resource',return_value=(17,now,report.model_dump(mode='json'))),\
             patch.object(jobs,'succeed') as succeed,patch.object(jobs,'fail') as fail:
            job_worker.execute(claimed)
        publish.assert_called_once();succeed.assert_called_once_with(claimed,coverage.resource_key(spec),17);fail.assert_not_called()
        done=claimed.job.model_copy(update={'status':'succeeded','progress':100,'result_key':coverage.resource_key(spec),'result_revision':17})
        with patch.object(jobs,'get_job',return_value=done),patch.object(jobs,'committed_resource',return_value=(17,now,report.model_dump(mode='json'))) as read:
            result=jobs.result(done.id)
        self.assertEqual(result['schema_version'],coverage.VERSION);self.assertIs(read.call_args.args[1],coverage.CoverageBoard)

    def test_publish_recovers_canonical_result_after_failure_before_latest_alias(self):
        now=ny('2026-12-07T10:00:00');spec=task(now);report=self.run_build(now,Fixture(now),Memory());cache={}
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):return now.astimezone(tz or timezone.utc)
        def read(key,loader,*args,**kwargs):
            if key not in cache:cache[key]=loader()
            return cache[key]
        with patch.object(coverage,'datetime',Clock),patch.object(coverage,'saved',return_value=None),\
             patch.object(coverage,'read_resource',side_effect=read),patch('market_signal.study.context_provider'),\
             patch.object(coverage,'build',return_value=report) as build,\
             patch.object(coverage,'committed_resource',return_value=(17,now,report.model_dump(mode='json'))),\
             patch.object(coverage,'publish_reference',side_effect=[resources.ResourceUnavailable('isolated crash after commit'),report.model_dump(mode='json')]):
            with self.assertRaises(resources.ResourceUnavailable):coverage.publish(spec)
            recovered=coverage.publish(spec)
        self.assertEqual(recovered['schema_version'],coverage.VERSION);build.assert_called_once()

    def test_database_integrity_failure_is_not_hidden_as_waiting_for_launch(self):
        with patch.object(coverage,'latest_resource',side_effect=resources.ResourceUnavailable('integrity')):
            with self.assertRaises(resources.ResourceUnavailable):coverage.saved()

    def test_future_checkpoint_or_prelaunch_publish_never_becomes_a_real_observation(self):
        now=ny('2026-12-07T10:00:00');report=self.run_build(now,Fixture(now),Memory())
        with self.assertRaises(resources.ResourceUnavailable):
            self.run_build(now,Fixture(now),Memory(),report.model_copy(update={'as_of':now+hours.MINUTE}))
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):return ny('2026-12-06T20:59:00').astimezone(tz or timezone.utc)
        with patch.object(coverage,'datetime',Clock),patch.object(coverage,'read_resource') as read:
            with self.assertRaises(ValueError):coverage.publish(task(now))
        read.assert_not_called()

    def test_explicit_late_source_recheck_respects_the_completed_day_cache_cooldown(self):
        now=ny('2026-12-10T10:00:00');series=Fixture(now).capture(object(),'SPY.US',date(2026,12,7))
        class Clock(datetime):
            @classmethod
            def now(cls,tz=None):return now.astimezone(tz or timezone.utc)
        with patch.object(minute_research,'datetime',Clock),patch.object(minute_research,'update_on_change') as update,\
             patch.object(minute_research,'saved_capture',return_value=series):
            minute_research.capture(object(),series.symbol,series.day,refresh=True)
            reuse=update.call_args.args[4]
            recent=series.model_copy(update={'fetched_at':now-timedelta(minutes=1)}).model_dump(mode='json')
            old=series.model_copy(update={'fetched_at':now-timedelta(minutes=20)}).model_dump(mode='json')
            self.assertTrue(reuse(recent));self.assertFalse(reuse(old))
            minute_research.capture(object(),series.symbol,series.day)
            self.assertTrue(update.call_args.args[4](old))
