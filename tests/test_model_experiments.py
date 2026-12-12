from copy import deepcopy
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from market_signal import model_experiments as experiments, ratings, rating_review, research_validation


class ModelExperimentTests(TestCase):
    def test_no_news_arm_removes_raw_headlines_and_derived_event_ids(self):
        source={'source_session':'2026-12-01','prices':{},'earnings':{},'news':{'NVDA.US':[{'title':'SECRET_NEWS'}]},
                'fundamentals':{'NVDA.US':{'valuation':{'overview':{'aichat_data':{'text':'SECRET_NEWS'}}}}},
                'structured_events':[{'category':'earnings','key':'SECRET_NEWS','subjects':['NVDA.US']},
                                     {'category':'macro','key':'CPI','subjects':['US_MARKET']}],
                'macro_dimensions':{'earnings_events':{'event_ids':['SECRET_NEWS']}}}
        original=deepcopy(source)
        c=experiments.arm_evidence(source,'C')
        d=experiments.arm_evidence(source,'D')
        self.assertNotIn('SECRET_NEWS',str(c))
        self.assertIn('SECRET_NEWS',str(d))
        self.assertEqual(source,original)
        self.assertEqual(c['prices'],d['prices'])
        self.assertEqual(c['earnings'],d['earnings'])

    def test_ridge_predictions_are_fitted_on_training_statistics_only(self):
        rows=[([float(i),float(i%2)],2*i+1,date(2026,1,i+1)) for i in range(10)]
        fitted=experiments.ridge_fit(rows,.01)
        self.assertAlmostEqual(experiments.ridge_predict(fitted,[10,0]),21,delta=.1)
        self.assertEqual(fitted['centers'][0],4.5)

    def test_shared_inference_accepts_an_evidence_packet_without_raw_news(self):
        source={'source_session':'2026-12-01','prices':{'SPY.US':{'return_20d':1,'return_63d':2,'drawdown_63d':0}},
                'structured_events':[],'earnings':{},'product_types':{},'current_session':{},'macro_assessment':None}
        from market_signal.macro_commentary import Agent
        agent=Agent(model='test',base_url='https://api.deepseek.com',api_key='fixture')
        response='{"cards":[{"id":"US_MARKET","grade":3,"reasons":["证据不足"],"falsifier":"新发布"}]}'
        with patch.object(ratings,'chat_json',return_value=('test',response)):
            result=ratings.infer({'US_MARKET':'市场'},source,agent=agent)
        self.assertEqual(result['cards'][0]['grade'],3)
        self.assertNotIn('news',result['evidence'])

    def test_training_excludes_labels_not_mature_at_prediction_cutoff(self):
        cutoff=datetime.fromisoformat('2026-12-02T14:00:00Z')
        edition=ratings.Edition(model_version=ratings.VERSION,model='test',slot='query',published_at='2026-10-01T12:00:00Z',
            source_session='2026-09-30',horizon=20,cards=[],evidence={'prices':{'SPY.US':{'return_20d':1}}})
        saved=rating_review.FrozenRating(revision_id=1,resource_key='rating/test',first_seen_at=edition.published_at,
            sha256='f'*64,same_key_revisions=1,edition=edition)
        common=dict(horizon=20,scope='market',source_revision=1,result_pct=5,symbol='US_MARKET')
        report=SimpleNamespace(checkpoints=[SimpleNamespace(**common,entry_date=date(2026,10,1),due_date=date(2026,11,1)),
            SimpleNamespace(**common,entry_date=date(2026,11,1),due_date=date(2026,12,2))])
        report.checkpoints[0].due_date=date(2026,11,2)
        with patch.object(research_validation,'latest',return_value=report) as visible,patch.object(rating_review,'frozen_ratings',return_value=[saved]):
            rows,sources=experiments.training_data(cutoff,'market',False)
        visible.assert_called_once_with(as_of=cutoff)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][2],date(2026,10,1))
        with patch.object(research_validation,'latest',return_value=report),patch.object(rating_review,'frozen_ratings',return_value=[saved]):
            macro_rows,macro_sources=experiments.training_data(cutoff,'market',False,macro=True)
        self.assertEqual((macro_rows,macro_sources),([],[]))

    def test_training_reads_real_repository_json_instead_of_silently_staying_empty(self):
        from test_research_validation import checkpoint
        cutoff=datetime.fromisoformat('2026-12-02T14:00:00Z')
        edition=ratings.Edition(model_version=ratings.VERSION,model='test',slot='query',published_at='2026-01-01T12:00:00Z',
            source_session='2025-12-31',horizon=20,cards=[],evidence={'prices':{'SPY.US':{'return_20d':1}}})
        saved=rating_review.FrozenRating(revision_id=1,resource_key='rating/test',first_seen_at=edition.published_at,
            sha256='f'*64,same_key_revisions=1,edition=edition)
        report={'checkpoints':[checkpoint(scope='market',symbol='US_MARKET').model_dump(mode='json')]}
        with patch.object(research_validation,'latest',return_value=report),patch.object(rating_review,'frozen_ratings',return_value=[saved]):
            rows,sources=experiments.training_data(cutoff,'market',False)
        self.assertEqual(len(rows),1)
        self.assertEqual(sources,[1])

    def test_fractional_date_weighted_comparisons_are_not_truncated_to_integers(self):
        grouped={date(2026,1,i+1):[1,0] for i in range(20)}
        self.assertIsNone(experiments.paired_date_interval(grouped))
        grouped[date(2026,1,21)]=[1,0]
        self.assertEqual(experiments.paired_date_interval(grouped),[.5,.5])

    def test_research_job_contract_and_read_only_routes(self):
        from fastapi.testclient import TestClient
        from market_signal.api import app
        from market_signal import research_controller as controller,research_jobs as jobs
        from market_signal.event_models import EventBoard,ResearchTask
        board=EventBoard(generated_at='2026-12-02T22:00:00Z',through='2026-12-02',events=[],windows=[],quality={},gaps=[])
        with patch.object(controller.event_research,'latest',return_value=board.model_dump(mode='json')),patch.object(jobs,'enqueue_research') as enqueue:
            self.assertEqual(TestClient(app).get('/v1/research/events').status_code,200)
            enqueue.assert_not_called()
        spec=ResearchTask(kind='event-study',through='2026-12-02',bucket='2026-12-02T22:00')
        from pydantic import TypeAdapter
        self.assertEqual(TypeAdapter(jobs.Task).validate_json(spec.model_dump_json()),spec)
