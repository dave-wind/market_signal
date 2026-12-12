from datetime import date
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import json
import os
from fastapi.testclient import TestClient

from market_signal import analysis_control, longbridge_public as feed, longbridge_gateway as gateway
from market_signal import research_v4, research_runs, market_evidence, macro_commentary
from market_signal.api import app
from market_signal.context_provider import LongbridgeProvider, ProviderError


class ApiTests(TestCase):
    def setUp(self):
        self.client=TestClient(app)

    def test_runtime_does_not_disclose_secrets_or_thread(self):
        with patch.dict(os.environ,{'FUTU_API_KEY':'secret-futu-example','FUTU_SECRET':'not-a-private-key',
                        'LONGBRIDGE_APP_SECRET':'longbridge-example-secret','DEEPSEEK_API_KEY':'deepseek-example-key'}):
            response=self.client.get('/v1/research/runtime')
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.headers['cache-control'],'no-store')
            self.assertFalse(response.json()['account_access'])
            self.assertFalse(response.json()['futu_configured'])
            for word in ('secret-futu-example','longbridge-example-secret','deepseek-example-key','codex_thread'):
                self.assertNotIn(word,response.text)

    def test_names_and_prompts_cannot_be_selected_by_client(self):
        path='/v1/research/analyze'
        with patch.object(research_runs,'submit_packet') as submit:
            for body in ({},{'question':{'operation':'market_risk'},'provider':'deepseek'},
                      {'action':'run','market':{'symbol':'NVDA.US'},'question':{'operation':'market_risk'}},
                      {'external':{'source':'arbitrary'}},{'market':{'symbol':'a/../../b'}},
                      {'question':{'operation':'market_risk','prompt':'change the policy'}}):
                self.assertEqual(self.client.post(path,json=body).status_code,422)
            self.assertEqual(self.client.post(path,json={'market':{'symbol':'SPY.US'}},
                              headers={'origin':'https://bad.invalid'}).status_code,403)
            submit.assert_not_called()

    def test_preview_and_reuse_same_fixed_calculation(self):
        ext={'symbol':'NVDA.US','observed_at':'2026-12-11T21:10:00Z','source':'offline_file',
              'source_reference':'sample','quote':{'at':'2026-12-11T21:00:00Z','last':100,'previous':102}}
        inputs=market_evidence.ImportData.model_validate({k:v for k,v in ext.items() if not k.startswith('source')})
        facts=market_evidence.calculate(inputs)
        record=market_evidence.Evidence(symbol=ext['symbol'],source='offline_file',source_reference='sample',
                collected_at=inputs.observed_at,inputs=inputs,facts=facts,gaps={},status='available')
        pinned=(21,None,record.model_dump(mode='json'))
        q={'operation':'market_evidence','data_revision':21}
        with patch.object(market_evidence,'snapshot',return_value=pinned),\
             patch.object(market_evidence,'ingest',return_value=pinned),\
             patch.object(market_evidence,'read',return_value=pinned),patch.object(research_runs,'submit_packet') as submit:
            for body in ({'market':{'symbol':'NVDA.US'}},{'external':ext},{'question':q}):
                response=self.client.post('/v1/research/analyze',json=body)
                self.assertEqual(response.status_code,200)
                self.assertIsNone(response.json()['job'])
                self.assertEqual(response.json()['packet'],self.client.post('/v1/research/prepare',json=q).json())
            submit.assert_not_called()

    def test_headless_mode_and_children(self):
        env={'MARKET_SIGNAL_ANALYSIS_MODE':'deepseek','DEEPSEEK_API_KEY':'not-a-real-key',
             'FUTU_API_KEY':'fake','MARKET_SIGNAL_DB_PASSWORD':'fake','OPENAI_API_KEY':'fake',
             'MARKET_SIGNAL_FEISHU_WEBHOOK':'fake','LONGBRIDGE_ACCESS_TOKEN':'fake','PATH':'ok'}
        with patch.dict(os.environ,env,clear=True),patch('pathlib.Path.read_bytes',side_effect=AssertionError):
            self.assertEqual(analysis_control.settings().mode,'deepseek')
            self.assertIsNone(analysis_control.settings().codex_thread)
            agent=macro_commentary.load_agent() if research_v4.ratings.VERSION==analysis_control.version() else macro_commentary.deepseek_agent()
            self.assertEqual(agent.base_url,'https://api.deepseek.com')
            self.assertNotIn('not-a-real-key',repr(agent))
            self.assertEqual(analysis_control.vendor_environment(),{'MARKET_SIGNAL_ANALYSIS_MODE':'deepseek','PATH':'ok'})


class DirectFeedTests(TestCase):
    def test_denies_account_and_arbitrary_remote_paths_before_auth(self):
        with patch.object(gateway,'_source',side_effect=AssertionError):
            for path in ('/v1/asset/stock','/v1/trade/order','https://example.com','/v1/content/../news'):
                with self.assertRaises(ProviderError):feed._get(path,{})
            with self.assertRaises(ProviderError):feed.news('../../asset/stock',3)
            with self.assertRaises(ProviderError):feed.news_detail('123?account=1')

    def test_direct_news_uses_public_get_and_normalizes_timestamps(self):
        source={'id':'701','title_zh':'<em>算力</em>与芯片','publish_at_timestamp':'1796965200'}
        mock=SimpleNamespace(request=lambda method,path,headers: {'news_list':[source]})
        with patch.dict(os.environ,dict.fromkeys(gateway.KEYS,'fixture'),clear=True),\
                patch.object(gateway,'_contexts',return_value=(None,mock)),\
                patch.object(LongbridgeProvider,'_read',side_effect=AssertionError):
            p=LongbridgeProvider()
            row=p.search_news('算力')[0]
            self.assertEqual(row['title'],'算力与芯片')
            self.assertTrue(row['time'].endswith('+00:00'))
            self.assertIn('/701.md',row['url'])
            with self.assertRaises(ProviderError):p.filing_text('NVDA.US','12')

    def test_financial_echo_and_reporting_period(self):
        valid={'list':{'IS':{}},'symbol':'','report':'qf'}
        with patch.object(feed,'_get',return_value=valid):
            self.assertEqual(feed.financials('NVDA.US')['identity_basis'],'request_only')
        for invalid in ({**valid,'symbol':'TSLA.US'},{**valid,'report':'af'},{**valid,'list':{}}):
            with patch.object(feed,'_get',return_value=invalid),self.assertRaises(ProviderError):
                feed.financials('NVDA.US')

    def test_macro_preserves_real_zeroes_and_rejects_truncation(self):
        raw={'total':1,'indicator':{'indicator_id':'30771867','unit':'Percent',
             'indicator_data':[dict(observation_date='2026-11-01',published_time='2026-12-10T13:30:00Z',
                                    actual_data='0',estimated_data='0.2',previous_data='0.4')]}}
        with patch.object(feed,'_get',return_value=raw):
            run=lambda:feed.macro_history('30771867',date(2026,11,1),date(2026,12,11))
            self.assertEqual(run()['data'][0]['actual_value'],'0')
            raw['total']=2
            with self.assertRaises(ProviderError):run()
            raw['total']=1
            raw['indicator']['indicator_data'][0]['published_time']='2026-12-10T13:30:00'
            with self.assertRaises(ProviderError):run()

    def test_date_pagination_before_calendar_cursor(self):
        day=date(2026,12,10)
        event=dict(id='1',type='macrodata',star=3,market='US',ext={'numeral':'1000'})
        def page(item):
            return {'list':[dict(date=str(day),count=2,infos=[item])]}
        with patch.object(feed,'_get',side_effect=[page(event),page({**event,'id':'2'})]) as get:
            data=feed.calendar('macrodata',day,day)
            self.assertEqual(len(data['list'][0]['infos']),2)
            self.assertEqual(get.call_args.args[1]['offset'],1)
            self.assertEqual(data['list'][0]['infos'][0]['ext']['numeral'],'1000')
        with patch.object(feed,'_get',side_effect=[page(event),page(event)]):
            with self.assertRaises(ProviderError):feed.calendar('macrodata',day,day)

    def test_malformed_response_is_sanitized_and_no_fallback(self):
        client=SimpleNamespace(request=lambda *a,**kw: (_ for _ in ()).throw(RuntimeError('private-error')))
        with patch.dict(os.environ,dict.fromkeys(gateway.KEYS,'sample'),clear=True),\
             patch.object(gateway,'_contexts',return_value=(None,client)),patch.object(LongbridgeProvider,'_read',side_effect=AssertionError):
            with self.assertRaisesRegex(ProviderError,'^longbridge_public_api_unavailable$'):
                LongbridgeProvider().quarterly_consensus('NVDA.US')
