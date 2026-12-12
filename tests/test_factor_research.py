from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from market_signal import factor_research as research, macro_factors as mf, ratings
from market_signal.api import app
from market_signal.market_context import ROOT
from market_signal.macro_commentary import Agent
from market_signal.resource_store import ResourceNotFound, ResourceUnavailable

NOW=datetime(2026,12,5,2,tzinfo=timezone.utc)


def catalog():
    config=json.loads((ROOT/'config/factor_research.json').read_text(encoding='utf-8'))
    return research.ResearchCatalog(imported_at=NOW,reviewed_at=config['reviewed_at'],content_sha256='a'*64,
        sources=config['sources'],review_method=config['review_method']).model_dump(mode='json')


class FactorResearchTests(TestCase):
    def test_eight_reviewed_primary_sources_keep_opinions_distinct_from_papers(self):
        data=catalog()
        self.assertEqual(sum(r['kind']=='paper' for r in data['sources']),4)
        self.assertEqual(len({r['publisher'] for r in data['sources'] if r['kind']=='institutional_view'}),4)
        self.assertTrue(all(r['url'].startswith('https://') and r['limitation'] and r['locator'] for r in data['sources']))
        self.assertEqual(len({r['id'] for r in data['sources']}),8)

    def test_old_publication_dates_cannot_backdate_this_systems_knowledge(self):
        self.assertEqual(research.eligible(catalog(),NOW-timedelta(seconds=1)),[])
        self.assertEqual(len(research.eligible(catalog(),NOW)),8)

    def test_expired_views_remain_archived_and_do_not_expire_methodology_papers(self):
        rows=research.eligible(catalog(),NOW+timedelta(days=120))
        self.assertTrue(all(r['status']=='archived_view' for r in rows if r['kind']=='institutional_view'))
        self.assertTrue(all(r['status']=='method_reference' for r in rows if r['kind']=='paper'))

    def test_future_dated_reports_are_excluded_even_if_a_catalog_is_supplied(self):
        data=catalog();data['sources'][0]['published_period']='2027-01-01'
        self.assertNotIn(data['sources'][0]['id'],{r['id'] for r in research.eligible(data,NOW)})

    def test_read_only_api_does_not_fetch_import_or_call_ai(self):
        with patch.object(research,'latest',return_value={'sources':[]}),patch.object(research,'refresh') as refresh,patch.object(ratings,'infer') as ai:
            self.assertEqual(TestClient(app).get('/v1/research/factor-research').status_code,200)
        refresh.assert_not_called();ai.assert_not_called()

    def test_historical_api_uses_exact_cutoff_and_distinguishes_an_empty_archive(self):
        endpoint='/v1/research/factor-research'
        cutoff=datetime(2025,12,1,10,tzinfo=timezone.utc)
        client=TestClient(app)
        with patch.object(research,'latest',return_value={'revision':4}) as lookup:
            response=client.get(endpoint,params={'as_of':cutoff.isoformat()})
            self.assertEqual((response.status_code,response.json()['revision']),(200,4))
            lookup.assert_called_once_with(cutoff)
        with patch.object(research,'latest',side_effect=ResourceNotFound('尚无已入库目录')):
            self.assertEqual(client.get(endpoint,params={'as_of':cutoff.isoformat()}).status_code,404)
        with patch.object(research,'latest') as lookup:
            for invalid in (cutoff.replace(tzinfo=None),datetime.now(timezone.utc)+timedelta(days=1)):
                self.assertEqual(client.get(endpoint,params={'as_of':invalid.isoformat()}).status_code,422)
            lookup.assert_not_called()

    def test_ratings_reject_unknown_institution_or_paper_citations(self):
        evidence={'source_session':'2026-12-04','prices':{'SPY.US':{'return_20d':1}},'structured_events':[],
            'factor_research':{'sources':research.eligible(catalog(),NOW)}}
        result={'cards':[dict(id='US_MARKET',grade=3,reasons=['条件判断'],falsifier='通胀反转',research_evidence_ids=['research.made-up'])]}
        agent=Agent(model='test',base_url='https://api.deepseek.com',api_key='fixture')
        with patch.object(ratings,'chat_json',return_value=('test',json.dumps(result))):
            with self.assertRaises(ResourceUnavailable):ratings.infer({'US_MARKET':'市场'},evidence,agent=agent)
        result['cards'][0]['research_evidence_ids']=['research.jarocinski-karadi-2018']
        with patch.object(ratings,'chat_json',return_value=('test',json.dumps(result))):
            edition=ratings.infer({'US_MARKET':'市场'},evidence,agent=agent)
        self.assertEqual(edition['cards'][0]['research_evidence_ids'],['research.jarocinski-karadi-2018'])
        self.assertEqual(edition['evidence']['factor_research'],evidence['factor_research'])

    def test_expired_institution_cannot_be_cited_as_current_even_if_in_packet(self):
        evidence={'source_session':'2026-12-04','prices':{},'structured_events':[],
            'factor_research':{'sources':research.eligible(catalog(),NOW+timedelta(days=120))}}
        result={'cards':[dict(id='US_MARKET',grade=3,reasons=['条件判断'],falsifier='通胀反转',research_evidence_ids=['research.gsam-20261202'])]}
        agent=Agent(model='test',base_url='https://api.deepseek.com',api_key='fixture')
        with patch.object(ratings,'chat_json',return_value=('test',json.dumps(result))):
            with self.assertRaises(ResourceUnavailable):ratings.infer({'US_MARKET':'市场'},evidence,agent=agent)

    def test_institutional_opinions_do_not_change_fixed_macro_weights(self):
        from test_macro_factors import assessment,policy_history,NOW as cutoff
        base=assessment();changed=deepcopy(base)
        changed['factor_research']=catalog()
        left=mf.compile_factors(base,[],{},policy_history(),cutoff)
        right=mf.compile_factors(changed,[],{},policy_history(),cutoff)
        self.assertEqual(left,right)

    def test_explicit_spy_daily_claim_cannot_borrow_a_previous_days_index_return(self):
        from pydantic import ValidationError
        evidence={'prices':{'SPY.US':{'return_1d':-1.502}},'source_session':'2026-12-04'}
        card=ratings.Verdict(id='US_MARKET',grade=3,reasons=['SPY日涨0.06%，风险确认偏弱'],falsifier='后续反转')
        with self.assertRaisesRegex(ValueError,'不可混用'):ratings.validate_daily_returns(card,evidence)
        card.reasons=['SPY单日下跌1.50%，对后续风险偏好形成压力']
        ratings.validate_daily_returns(card,evidence)
        card.reasons=['若SPY未来单日上涨2%，重新核验风险改善']
        ratings.validate_daily_returns(card,evidence)
