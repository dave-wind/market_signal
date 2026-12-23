from datetime import date,datetime,timedelta,timezone
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from market_signal import ratings,rating_review,research_validation as validation,research_jobs as jobs,job_worker
from market_signal.api import app
from market_signal.validation_models import StudyPlan,ValidationSettings,ClosingCapture,ClosingSeries,Checkpoint,ValidationRequest
from test_research_jobs import job


def plan():
    return StudyPlan(model_version=ratings.VERSION,activated_at='2026-11-24T12:00:00Z',settings=ValidationSettings())


def fixture():
    cal=ratings.calendar()
    days=list(cal.sessions_in_range(date(2026,11,25),cal.session_offset(date(2026,11,25),20)).date)
    capture=ClosingCapture(start=days[0],end=days[-1],fetched_at=cal.session_close(days[-1])+timedelta(hours=1),
        closes={'SPY.US':{day:100+i for i,day in enumerate(days)},'NVDA.US':{day:100+2*i for i,day in enumerate(days)}})
    edition=ratings.Edition(model_version=ratings.VERSION,model='test',slot='query',published_at='2026-11-25T15:00:00Z',
        source_session='2026-11-24',horizon=20,
        evidence={'prices':{'SPY.US':{'return_20d':-1},'NVDA.US':{'excess_20d_pp':-2}}},
        cards=[ratings.Rated(id='US_MARKET',name='市场',scope='market',grade=4,previous=None,reasons=['观察'],falsifier='变化'),
               ratings.Rated(id='NVDA.US',name='英伟达',scope='stock',grade=4,previous=None,reasons=['观察'],falsifier='变化')])
    saved=rating_review.FrozenRating(revision_id=42,resource_key='rating/test',first_seen_at=edition.published_at,
        sha256='f'*64,same_key_revisions=1,edition=edition)
    return saved,capture


def checkpoint(index=0,**changes):
    day=ratings.calendar().session_offset(date(2026,1,5),index).date()
    values=dict(source_revision=index+1,source_sha256='a'*64,model_version=ratings.VERSION,symbol='NVDA.US',scope='stock',grade=4,
        published_at=datetime(2026,1,1,tzinfo=timezone.utc),available_at=datetime(2026,1,1,tzinfo=timezone.utc),entry_date=day,
        horizon=20,due_date=ratings.calendar().session_offset(day,20).date(),status='supported',prospective=True,result_pct=2,
        ai_direction=1,price_baseline_direction=-1,ai_correct=True,baseline_correct=False,macro_conditions={})
    values.update(changes)
    return Checkpoint(**values)


class ResearchValidationTests(TestCase):
    def test_market_summary_limits_results_to_registered_closes_with_a_direction(self):
        from types import SimpleNamespace
        def market(i,**fields):
            return checkpoint(i,symbol=ratings.MARKET,scope='market',**fields)
        records=[market(0),market(1,grade=3,ai_direction=0),market(2,grade=2,ai_direction=-1),
                 market(3,result_pct=0),market(4,result_pct=None,status='missing_data'),
                 market(5,prospective=False),market(6,model_version='old'),checkpoint(7),market(8)]
        report=SimpleNamespace(paper_closes={str(i):i+1 for i in range(8)},checkpoints=records,
                               data_through=date(2026,4,1),plan=SimpleNamespace(model_version=ratings.VERSION))
        text=''.join(validation.market_readout(report))
        self.assertIn('共 5 次正式收盘判断',text)
        self.assertIn('1 次中性',text)
        self.assertIn('能核对的 2 次里有 1 次',text)
        self.assertIn('照着之前 20 日的涨跌方向猜，看对 0 次',text)
        report.data_through=date(2026,1,9)
        records.append(market(0,horizon=1,status='diagnostic',due_date=date(2026,1,6)))
        early=''.join(validation.market_readout(report))
        self.assertIn('还没有一笔走完 20 个交易日',early)
        self.assertIn('第 1 个交易日',early)
        self.assertNotIn('能核对的',early)
        report.paper_closes={}
        self.assertIn('还没有可跟踪',''.join(validation.market_readout(report)))

    def test_published_trend_uses_frozen_relative_price_and_original_availability(self):
        saved,_=fixture()
        book=saved.edition
        book.evidence['prices']['NVDA.US'].update(return_20d=8,excess_20d_pp=-2)
        stock=book.cards[1]
        for symbol,grade in [('NULL.US',None),('NEUTRAL.US',3),('MISS.US',2),('FLAT.US',4)]:
            book.cards.append(stock.model_copy(update={'id':symbol,'grade':grade}))
        book.evidence['prices']['FLAT.US']={'excess_20d_pp':0}
        originally=book.model_dump_json()
        published=ratings.PublishedEdition(**book.model_dump(),revision_id=42,resource_key='rating/example',
            first_seen_at='2026-11-27T19:00:00Z',history_date='2026-11-27')
        comparison=published.trend_comparison
        self.assertEqual(comparison.entry_date,date(2026,11,30))
        self.assertEqual(comparison.calls['NVDA.US'].trailing_20d,-2)
        self.assertEqual([r.relation for r in comparison.calls.values()],
                         ['opposed','opposed','unrated','neutral','no_baseline','no_baseline'])
        self.assertEqual(book.model_dump_json(),originally)

    def test_incremental_diagnostic_deduplicates_before_selecting_disagreements(self):
        rows=[checkpoint(),checkpoint(source_revision=999,grade=2,ai_direction=-1),
              checkpoint(1),checkpoint(1,symbol='OTHER.US',status='contradicted',ai_correct=False,baseline_correct=True,result_pct=-2),
              checkpoint(2,status='flat',ai_correct=None,baseline_correct=None,result_pct=0),
              checkpoint(3,status='missing_data',ai_correct=None,baseline_correct=None,result_pct=None),
              checkpoint(10,status='awaiting_outcome',ai_correct=None,baseline_correct=None,result_pct=None),
              checkpoint(2,prospective=False),checkpoint(horizon=1,status='diagnostic')]
        report=validation.ValidationView(generated_at='2026-04-20T12:00:00Z',data_through=rows[5].due_date,plan=plan(),
            frozen_editions=8,covered_symbols=2,source_price_revisions={},checkpoints=rows,summaries=[],condition_groups=[],gaps=[])
        scored=next(r for r in report.trend_disagreements if r.prospective)
        self.assertEqual((scored.comparable,scored.opposed,scored.model_wins,scored.trend_wins,scored.scored_dates),(6,5,1,1,1))
        self.assertEqual((scored.flat,scored.missing,scored.pending,scored.due,scored.verified),(1,1,1,5,4))
        self.assertEqual(report.trend_disagreements[0].opposed,1)

    def test_primary_target_is_twenty_sessions_and_short_horizons_are_only_diagnostic(self):
        saved,capture=fixture()
        rows=validation.build_checkpoints([saved],capture,plan())
        self.assertEqual(len(rows),6)
        market=next(row for row in rows if row.symbol=='US_MARKET' and row.horizon==20)
        stock=next(row for row in rows if row.symbol=='NVDA.US' and row.horizon==20)
        self.assertEqual(market.result_pct,20)
        self.assertEqual(stock.result_pct,20)
        self.assertEqual(stock.absolute_return_pct,40)
        self.assertEqual(stock.benchmark_return_pct,20)
        self.assertTrue(stock.ai_correct);self.assertFalse(stock.baseline_correct)
        self.assertTrue(stock.prospective)
        for row in rows:
            if row.horizon!=20:
                self.assertEqual(row.status,'diagnostic');self.assertIsNone(row.ai_correct)

    def test_future_outcomes_and_late_imports_do_not_become_predictions(self):
        saved,capture=fixture()
        capture.end=date(2026,11,27)
        capture.closes={symbol:{day:value for day,value in prices.items() if day<=capture.end} for symbol,prices in capture.closes.items()}
        rows=validation.build_checkpoints([saved],capture,plan())
        self.assertTrue(all(row.status=='awaiting_outcome' and row.result_pct is None for row in rows if row.horizon==20))
        late=plan().model_copy(update={'activated_at':datetime(2026,11,26,tzinfo=timezone.utc)})
        self.assertTrue(all(not row.prospective for row in validation.build_checkpoints([saved],capture,late)))
        saved.first_seen_at=datetime(2026,11,30,12,tzinfo=timezone.utc)
        self.assertTrue(all(row.entry_date==date(2026,11,30) and row.status=='awaiting_entry'
                            for row in validation.build_checkpoints([saved],capture,plan())))

    def test_missing_intermediate_close_is_not_filled_or_skipped(self):
        saved,capture=fixture()
        del capture.closes['NVDA.US'][date(2026,11,27)]
        primary=next(row for row in validation.build_checkpoints([saved],capture,plan()) if row.symbol=='NVDA.US' and row.horizon==20)
        self.assertEqual(primary.status,'missing_data');self.assertIsNone(primary.result_pct)

    def test_many_correlated_cards_and_repeated_queries_cannot_create_date_sample_size(self):
        rows=[checkpoint(symbol='S'+str(i)+'.US') for i in range(100)]
        rows.append(rows[0].model_copy(update={'source_revision':999}))
        summary=validation.summarize(rows,plan())[0]
        self.assertEqual(summary.observed,100);self.assertEqual(summary.entry_dates,1)
        self.assertIsNone(summary.difference_ci95);self.assertEqual(summary.evidence_status,'insufficient_samples')

    def test_date_block_interval_is_a_candidate_screen_never_a_claim_of_proven_edge(self):
        rows=[checkpoint(i) for i in range(60)]
        summary=validation.summarize(rows,plan())[0]
        self.assertEqual(summary.difference_ci95,(1,1))
        self.assertEqual(summary.evidence_status,'candidate_for_independent_test')
        historical=validation.summarize([row.model_copy(update={'prospective':False}) for row in rows],plan())[0]
        self.assertIsNone(historical.difference_ci95)
        self.assertEqual(historical.evidence_status,'insufficient_samples')

    def test_rank_ic_uses_tied_ranks_and_unique_securities(self):
        rows=[checkpoint(symbol='S'+str(i)+'.US',grade=i+1,result_pct=float(i)) for i in range(5)]
        self.assertEqual(validation.rank_ic(rows),1)
        self.assertEqual(validation.rank_ic(rows+[rows[-1]]),1)
        self.assertEqual(validation.ranks([1,1,2]),[1.5,1.5,3])
        self.assertIsNone(validation.rank_ic([row.model_copy(update={'grade':3}) for row in rows]))

    def test_frozen_macro_groups_keep_surprise_direction_and_mismatched_periods_explicit(self):
        saved,_=fixture()
        saved.edition.evidence={'macro_assessment':{'indicators':[
            {'code':'30771942','value':55,'period':'2026-11'},
            {'code':'30771978','value':54,'period':'2026-10'},
            {'code':'30771661','surprise':.1,'change_from_prior_3_mean':-.1}],
            'financial_conditions':{'status':'stale','metrics':[{'symbol':'BD.US2Y','change':2},{'symbol':'BD.US10Y','change':3}]}}}
        groups=validation.macro_conditions(saved.edition)
        self.assertEqual(groups['demand'],'unavailable_or_mixed_periods')
        self.assertEqual(groups['core_pce_mom_surprise'],'above_forecast')
        self.assertEqual(groups['core_pce_mom_trend'],'below_prior_3_mean')
        self.assertEqual(groups['rates'],'unavailable')

    def test_close_contract_rejects_non_sessions_future_closes_and_out_of_bounds(self):
        valid=dict(symbol='NVDA.US',start='2026-11-25',end='2026-11-27',fetched_at='2026-11-27T19:00:00Z',closes={'2026-11-25':100})
        self.assertEqual(len(ClosingSeries(**valid).closes),1)
        for changes in [{'closes':{'2026-11-26':100}},{'closes':{'2026-11-24':100}},
                        {'fetched_at':'2026-11-27T17:00:00Z'},{'closes':{'2026-11-25':float('nan')}}]:
            with self.assertRaises(ValidationError):ClosingSeries(**{**valid,**changes})

    def test_new_plan_does_not_accept_silent_parameter_changes(self):
        changed=plan().model_copy(update={'settings':ValidationSettings(lookback_days=90)})
        with patch.object(validation,'read_resource',return_value=changed.model_dump(mode='json')):
            with self.assertRaisesRegex(RuntimeError,'升级协议版本'):validation.register_plan()

    def test_retry_preserves_the_original_registered_model_and_protocol(self):
        spec=ValidationRequest(through='2026-12-02',model_version='us-ratings/2.1',protocol_version='validation-protocol/1.0')
        failed=job(task=spec,status='failed')
        with patch.object(jobs,'get_job',return_value=failed),patch.object(jobs,'enqueue_validation') as enqueue:
            jobs.retry(failed.id)
        enqueue.assert_called_once_with(retry_of=failed.id,spec=spec)

    def test_compatibility_scorecard_uses_the_same_deduplicated_primary_outcomes(self):
        from market_signal.validation_models import ValidationBoard
        rows=[checkpoint(),checkpoint().model_copy(update={'source_revision':99}),
              checkpoint(1,status='awaiting_outcome',result_pct=None,ai_correct=None,baseline_correct=None),
              checkpoint(2,status='missing_data',result_pct=None,ai_correct=None,baseline_correct=None),
              checkpoint(3,model_version='old-model')]
        board=ValidationBoard(generated_at=datetime.now(timezone.utc),data_through='2026-12-02',plan=plan(),
            frozen_editions=5,covered_symbols=2,source_price_revisions={},checkpoints=rows,
            summaries=validation.summarize(rows,plan()),condition_groups=[],gaps=[])
        with patch.object(validation,'latest',return_value=board.model_dump(mode='json')):
            result=ratings.scorecard()
        self.assertEqual((result['evaluated'],result['pending'],result['missing']),(1,1,1))
        self.assertEqual(result['groups'],[dict(scope='stock',grade=4,n=1,mean_pct=2)])
        self.assertEqual(result['rows'][0]['source_revision'],99)

    def test_api_only_enqueues_and_worker_pins_validation_result_without_ai(self):
        spec=ValidationRequest(through='2026-12-02',model_version=ratings.VERSION,protocol_version='validation-protocol/1.0')
        queued=job(task=spec,model_version=validation.VERSION,symbol=ratings.MARKET,scope='market')
        with patch.object(jobs,'enqueue_validation',return_value=queued),patch.object(validation,'publish') as publish:
            response=TestClient(app).post('/v1/research/validation')
            self.assertEqual(response.status_code,202);self.assertEqual(response.json()['task']['kind'],'validation')
            publish.assert_not_called()
        claimed=jobs.Claim(job=queued.model_copy(update={'status':'running','attempt':1}),token='owner')
        with patch.object(validation,'publish'),patch.object(validation,'saved_plan',return_value=plan()),\
             patch.object(job_worker,'committed_resource',return_value=(99,datetime.now(timezone.utc),{})),\
             patch.object(jobs,'succeed') as succeed,patch.object(ratings,'publish') as ai:
            job_worker.execute(claimed)
        self.assertEqual(succeed.call_args.args[2],99);ai.assert_not_called()
