"""Close boundaries, delayed prices and immutable result pointers; no live data writes."""
from datetime import date, datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from market_signal import ratings, research_jobs as jobs, research_validation as validation
from market_signal.market_context import NY
from market_signal.validation_models import ValidationBoard, ValidationRequest
from test_research_jobs import job
from test_research_validation import checkpoint, fixture, plan


def board(**changes):
    values = dict(generated_at=datetime.now(timezone.utc)-timedelta(minutes=20),
        data_through=date(2026,11,27),plan=plan(),frozen_editions=1,covered_symbols=2,
        source_price_revisions={},checkpoints=[],summaries=[],condition_groups=[],gaps=[])
    values.update(changes)
    return ValidationBoard(**values)


def sql_row(value):
    names = {'id':'job_id','created_at':'create_time','updated_at':'update_time','task':'task_json'}
    row = {names.get(key,key):item for key,item in value.model_dump().items()}
    row['task_json'] = value.task.model_dump_json() if value.task else None
    return row


class CloseUpdateTests(TestCase):
    def test_new_quality_revision_reopens_a_complete_validation_and_preserves_its_old_pointer(self):
        spec=ValidationRequest(through='2026-11-27',model_version=ratings.VERSION,protocol_version=plan().schema_version)
        old=job(task=spec,model_version=validation.VERSION,status='succeeded',progress=100,result_key='validation/test',result_revision=101)
        fresh=job(id='b'*32,task=spec,model_version=validation.VERSION)
        report=board(price_quality_revision=7)
        connection=MagicMock()
        cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect=[{'acquired':1},None,sql_row(old),{'total':0},sql_row(fresh)]
        with patch.object(jobs,'database',return_value=connection),\
             patch.object(jobs,'committed_resource',return_value=(101,None,report.model_dump(mode='json'))),\
             patch('market_signal.price_quality.read_board',return_value=(8,None,{})):
            self.assertTrue(validation.quality_changed(report))
            admitted=jobs._admit(ratings.MARKET,'query',validation.VERSION,'same-key',task=spec,config=jobs.JobSettings())
        self.assertEqual((admitted.id,old.result_revision),(fresh.id,101))
        self.assertEqual(sum(c.args[0].startswith('INSERT') for c in cursor.execute.call_args_list),1)

    def test_corrected_audit_refreshes_only_disputed_series_and_keeps_the_original_capture(self):
        from market_signal import price_quality as quality
        from market_signal.context_provider import DailySample
        from market_signal.validation_models import ClosingSeries
        from copy import deepcopy
        saved,_=fixture()
        days=[date(2026,11,25),date(2026,11,27)]
        original={code:ClosingSeries(symbol=code,start=days[0],end=days[-1],fetched_at='2026-11-27T19:00:00Z',
            closes=dict(zip(days,values))).model_dump(mode='json')
            for code,values in {'SPY.US':[100,101],'NVDA.US':[100,102]}.items()}
        prior=deepcopy(original)
        checks={}
        for code,values in {'SPY.US':[100,101],'NVDA.US':[100,103]}.items():
            sample=DailySample(dict(zip(days,values)))
            checks[code]=quality.analyze(days,sample,sample,{},[],{})
        audit=quality.Board(through=days[-1],generated_at=datetime.now(timezone.utc),sessions=days,checks=checks,status='clean')
        provider=Mock()
        provider.daily_closes.return_value=dict(zip(days,[100,103]))
        def read(key,loader,model,ttl,valid_until):
            code=key.split(':')[2]
            raw=original[code]
            if valid_until(raw) is not None:
                raw=loader()
            self.assertIsNone(valid_until(raw))
            return raw
        with patch.object(validation,'context_provider',return_value=provider),\
             patch.object(validation,'read_resource',side_effect=read),\
             patch.object(validation,'committed_resource',return_value=(9,None,None)):
            capture,_=validation.capture_prices([saved],days[-1],plan(),lambda *args:None,quality=audit)
        provider.daily_closes.assert_called_once_with('NVDA.US',days[0],days[-1],'forward')
        self.assertEqual(capture.closes['NVDA.US'][days[-1]],103)
        self.assertEqual(original,prior)

    def test_validation_clock_observes_full_half_holiday_and_dst_closes(self):
        for stamp, expected in [
            ('2026-12-04T16:14:59','2026-12-03'),('2026-12-04T16:15:00','2026-12-04'),
            ('2026-11-26T16:30:00','2026-11-25'),('2026-11-27T13:14:59','2026-11-25'),
            ('2026-11-27T13:15:00','2026-11-27'),('2026-11-28T09:00:00','2026-11-27'),
            ('2026-07-06T16:14:59','2026-07-02'),('2026-07-06T16:15:00','2026-07-06')]:
            with self.subTest(stamp=stamp):
                self.assertEqual(validation.latest_closed(datetime.fromisoformat(stamp).replace(tzinfo=NY)),date.fromisoformat(expected))

    def test_enqueue_rejects_an_unfinished_day_before_mutating_the_queue(self):
        with patch.object(validation,'register_plan',return_value=plan()), \
             patch.object(validation,'latest_closed',return_value=date(2026,12,3)), \
             patch.object(jobs,'_admit') as admit:
            with self.assertRaisesRegex(ValueError,'尚未完成'):
                jobs.enqueue_validation(date(2026,12,4))
        admit.assert_not_called()

    def test_one_day_is_next_trading_close_and_remains_diagnostic(self):
        saved,capture=fixture()
        for through in (date(2026,11,25),date(2026,11,27)):
            limited=capture.model_copy(update={'end':through,'closes':{
                code:{day:value for day,value in prices.items() if day<=through} for code,prices in capture.closes.items()}})
            rows=validation.build_checkpoints([saved],limited,plan())
            one=[row for row in rows if row.horizon==1]
            self.assertTrue(all(row.due_date==date(2026,11,27) for row in one))
            if through==date(2026,11,25):
                self.assertTrue(all(row.status=='awaiting_outcome' and row.result_pct is None for row in one))
            else:
                self.assertTrue(all(row.status=='diagnostic' and row.result_pct==1 for row in one))
                self.assertTrue(all(row.ai_correct is None and row.baseline_correct is None for row in one))
                self.assertTrue(all(row.result_pct is None for row in rows if row.horizon in (5,20)))
        saved.first_seen_at=datetime(2026,11,25,21,15,tzinfo=timezone.utc)
        rows=validation.build_checkpoints([saved],capture,plan())
        self.assertTrue(all(row.entry_date==date(2026,11,27) and row.due_date==date(2026,11,30) for row in rows if row.horizon==1))

    def test_incomplete_prices_expire_but_complete_price_revisions_stay_frozen(self):
        saved,_=fixture()
        expected={date(2026,11,25):100,date(2026,11,27):101}
        provider=Mock()
        callbacks=[]
        def resource(key,loader,model,ttl,**options):
            raw=loader()
            callbacks.append((raw,options['valid_until']))
            return raw
        with patch.object(validation,'context_provider',return_value=provider), \
             patch.object(validation,'read_resource',side_effect=resource), \
             patch.object(validation,'committed_resource',return_value=(17,None,None)):
            provider.daily_closes.return_value={date(2026,11,25):100}
            partial,_=validation.capture_prices([saved],date(2026,11,27),plan(),lambda *args:None)
            self.assertEqual(len(partial.gaps),2)
            for raw,expiry in callbacks:
                self.assertEqual(expiry(raw)-datetime.fromisoformat(raw['fetched_at']),timedelta(minutes=15))
            old_payloads=[raw.copy() for raw,_ in callbacks]
            callbacks.clear()
            provider.daily_closes.return_value=expected
            complete,revisions=validation.capture_prices([saved],date(2026,11,27),plan(),lambda *args:None)
        self.assertEqual(complete.gaps,[])
        self.assertEqual(set(revisions),{'SPY.US','NVDA.US'})
        self.assertTrue(all(expiry(raw) is None for raw,expiry in callbacks))
        self.assertTrue(all(len(raw['closes'])==1 for raw in old_payloads))

    def test_refresh_requires_missing_prices_and_fifteen_real_minutes(self):
        partial=board(prices_complete=False)
        self.assertFalse(validation.refresh_due(partial,partial.generated_at+timedelta(minutes=14,seconds=59)))
        self.assertTrue(validation.refresh_due(partial,partial.generated_at+timedelta(minutes=15)))
        self.assertFalse(validation.refresh_due(partial.model_copy(update={'prices_complete':True}),partial.generated_at+timedelta(days=10)))

    def test_partial_result_requeues_with_a_budget_and_preserves_the_old_result_pointer(self):
        spec=ValidationRequest(through='2026-11-27',model_version=ratings.VERSION,protocol_version=plan().schema_version)
        old=job(task=spec,model_version=validation.VERSION,status='succeeded',progress=100,result_key='validation/test',result_revision=101)
        fresh=job(id='b'*32,task=spec,model_version=validation.VERSION)
        for count,expected in ((1,fresh),(4,old)):
            connection=MagicMock()
            cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.side_effect=[{'acquired':1},None,sql_row(old),{'total':count},{'total':0},sql_row(fresh)]
            with self.subTest(count=count),patch.object(jobs,'database',return_value=connection), \
                 patch.object(jobs,'committed_resource',return_value=(101,None,board(prices_complete=False).model_dump(mode='json'))):
                admitted=jobs._admit(ratings.MARKET,'query',validation.VERSION,'key',task=spec,config=jobs.JobSettings())
            self.assertEqual(admitted.id,expected.id)
            self.assertEqual(old.result_revision,101)
            insertions=[call for call in cursor.execute.call_args_list if call.args[0].startswith('INSERT')]
            self.assertEqual(len(insertions),int(count<4))

    def test_active_validation_is_reused_before_considering_any_new_capture(self):
        spec=ValidationRequest(through='2026-11-27',model_version=ratings.VERSION,protocol_version=plan().schema_version)
        active=job(task=spec,model_version=validation.VERSION)
        connection=MagicMock()
        cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect=[{'acquired':1},sql_row(active)]
        with patch.object(jobs,'database',return_value=connection),patch.object(jobs,'committed_resource') as read:
            self.assertEqual(jobs._admit(ratings.MARKET,'query',validation.VERSION,'key',task=spec,config=jobs.JobSettings()).id,active.id)
        read.assert_not_called()

    def test_new_official_close_reopens_complete_validation_once_under_the_same_admission_key(self):
        spec=ValidationRequest(through='2026-11-27',model_version=ratings.VERSION,protocol_version=plan().schema_version)
        pinned=spec.model_copy(update={'close_revision':42})
        old=job(task=spec,status='succeeded',progress=100,result_key='validation/test',result_revision=101)
        fresh=job(id='b'*32,task=pinned)
        for recorded in ({},{spec.through:42}):
            connection=MagicMock()
            cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.side_effect=[{'acquired':1},None,sql_row(old),{'total':0},sql_row(fresh)]
            with patch.object(jobs,'database',return_value=connection),patch.object(jobs,'committed_resource',
                    return_value=(101,None,board(paper_closes=recorded).model_dump(mode='json'))):
                admitted=jobs._admit(ratings.MARKET,'query',validation.VERSION,'unchanged-key',task=pinned,config=jobs.JobSettings())
            self.assertEqual(admitted.id,old.id if recorded else fresh.id)
            self.assertEqual(sum(c.args[0].startswith('INSERT') for c in cursor.execute.call_args_list),int(not recorded))

    def test_admission_pins_delivery_from_the_requested_session(self):
        day=date(2026,11,27)
        with patch.object(validation,'register_plan',return_value=plan()),patch.object(validation,'latest_closed',return_value=day),\
             patch('market_signal.research_stability.delivered_closes',return_value={day:42}) as delivered,patch.object(jobs,'_admit') as admit:
            jobs.enqueue_validation(day.isoformat())
        delivered.assert_called_once_with(day,day)
        self.assertEqual(admit.call_args.kwargs['task'].close_revision,42)

    def test_complete_and_recent_partial_results_do_not_enqueue_extra_work(self):
        spec=ValidationRequest(through='2026-11-27',model_version=ratings.VERSION,protocol_version=plan().schema_version)
        old=job(task=spec,model_version=validation.VERSION,status='succeeded',progress=100,result_key='validation/test',result_revision=101)
        for report in (board(),board(prices_complete=False,generated_at=datetime.now(timezone.utc))):
            connection=MagicMock()
            cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.side_effect=[{'acquired':1},None,sql_row(old)]
            with patch.object(jobs,'database',return_value=connection), \
                 patch.object(jobs,'committed_resource',return_value=(101,None,report.model_dump(mode='json'))):
                admitted=jobs._admit(ratings.MARKET,'query',validation.VERSION,'key',task=spec,config=jobs.JobSettings())
            self.assertEqual(admitted.id,old.id)
            self.assertFalse(any(call.args[0].startswith('INSERT') for call in cursor.execute.call_args_list))

    def test_expired_close_task_cannot_backfill_a_historical_rating(self):
        from market_signal import job_worker
        claimed=jobs.Claim(job=job(slot='close',status='running',attempt=1),token='owner')
        with patch.object(job_worker,'datetime') as clock,patch.object(jobs,'fail') as fail, \
             patch.object(job_worker,'latest_resource') as source,patch.object(ratings,'publish') as ai, \
             patch.object(job_worker,'committed_resource',side_effect=job_worker.ResourceNotFound('尚无采集快照')):
            clock.now.return_value=datetime(2026,12,3,22,tzinfo=timezone.utc)
            job_worker.execute(claimed)
        self.assertEqual(fail.call_args.args[1],'scheduled_window_expired')
        source.assert_not_called();ai.assert_not_called()

    def test_unique_counts_do_not_turn_multiple_editions_into_more_one_day_targets(self):
        saved,capture=fixture()
        later=saved.model_copy(update={'revision_id':43,'first_seen_at':saved.first_seen_at+timedelta(minutes=1)})
        rows=validation.build_checkpoints([saved,later],capture,plan())
        summaries=validation.summarize(rows,plan())
        self.assertEqual(sum(row.targets for row in summaries if row.horizon==1),2)
        self.assertEqual(sum(row.observed for row in summaries if row.horizon==1),2)

    def test_previous_report_schemas_remain_readable_without_resetting_the_plan(self):
        raw=board(summaries=validation.summarize([checkpoint()],plan())).model_dump(mode='json')
        for summary in raw['summaries']:
            summary.pop('targets')
        for schema in ('research-validation/1.0','research-validation/1.1'):
            raw['schema_version']=schema
            raw.pop('prices_complete',None)
            parsed=ValidationBoard.model_validate(raw)
            self.assertTrue(parsed.prices_complete)
            self.assertEqual(parsed.plan,plan())
            self.assertIsNone(parsed.summaries[0].targets)
