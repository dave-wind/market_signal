from datetime import datetime, date, timedelta, timezone
from types import SimpleNamespace as Obj
from unittest import TestCase
from unittest.mock import patch, MagicMock
import os
from pydantic import ValidationError
from fastapi.testclient import TestClient

from market_signal import market_evidence as md, longbridge_gateway as gate, research_v4 as v4
from market_signal import paper_reconciliation as paper, analysis_control, context_provider
from market_signal.api import app

STAMP=datetime(2026,12,11,21,tzinfo=timezone.utc)
DAY=STAMP.date()


def payload():
    return dict(symbol='NVDA.US',observed_at=STAMP.isoformat(),source='codex',source_reference='validation-1',
        quote=dict(at=STAMP.isoformat(),last=127.53,previous=125.57),
        capital=dict(at=STAMP.isoformat(),inflow=dict(large=50,medium=0,small=20),outflow=dict(large=20,medium=0,small=10)),
        option_days=[dict(day='2026-12-11',calls=100,puts=60,call_open_interest=40,put_open_interest=30)])


class GatewayTests(TestCase):
    def test_market_only_explicit_allowlist(self):
        local=MagicMock(return_value=[1])
        for method,args in [('trade.submit_order',{}),('trade.stock_positions',{}),('api.get',{'path':'/asset/stock'}),
             ('api.post',{'path':'/trade/order'}),('quote.create_watchlist_group',{})]:
            with self.assertRaises(context_provider.ProviderError):gate.dispatch(method,args,local)
        local.assert_not_called()
        with patch.dict(os.environ,{'MARKET_SIGNAL_QUOTE_TRANSPORT':'terminal_api'}):
            self.assertEqual(gate.dispatch('quote.quote',{},local),[1])

    def test_partial_keys_never_switch_silently(self):
        with patch.dict(os.environ,{gate.KEYS[0]:'sample'},clear=True):
            self.assertEqual(gate.status()['transport'],'blocked_configuration')
            with self.assertRaises(context_provider.ProviderError):gate.dispatch('quote.quote',{},lambda:None)
        with patch.dict(os.environ,dict.fromkeys(gate.KEYS,'example-only'),clear=True),\
             patch.object(gate,'_sdk',side_effect=ValueError('example-only')):
            self.assertEqual(gate.status()['transport'],'sdk_hmac')
            self.assertNotIn('example-only',str(gate.status()))
            self.assertFalse(gate.status()['broker_trade_enabled'])
            with self.assertRaisesRegex(context_provider.ProviderError,'longbridge_sdk_unavailable'):
                gate.dispatch('quote.quote',{},lambda:None)

    def test_web_mode_does_not_need_codex(self):
        with patch.dict(os.environ,{'MARKET_SIGNAL_ANALYSIS_MODE':'deepseek'}):
            self.assertEqual(analysis_control.settings().mode,'deepseek')
            self.assertFalse(gate.status()['requires_mcp'])

    def test_sdk_counts_dates_and_offsets(self):
        self.assertEqual(md.stamp('2026-12-11 21:00:00.0 +00:00:00'),STAMP)
        self.assertEqual(md.stamp('2026-12-11T16:00:00-05:00'),STAMP)
        with self.assertRaises(context_provider.ProviderError):gate._plain(datetime(2026,12,11))
        self.assertEqual(gate._plain([STAMP]),[STAMP.isoformat()])

    def test_complete_sdk_path_never_runs_cli(self):
        with patch.dict(os.environ,dict.fromkeys(gate.KEYS,'local-placeholder'),clear=True),\
             patch.object(gate,'_contexts') as contexts,patch.object(context_provider.LongbridgeProvider,'_read') as cli:
            sdk=MagicMock()
            contexts.return_value=(sdk,MagicMock())
            sdk.quote.return_value=[{'symbol':'NVDA.US','timestamp':STAMP,'last_done':127.53,'prev_close':125.57}]
            p=context_provider.LongbridgeProvider()
            self.assertEqual(p.quotes(['NVDA.US'])[0]['last_price'],127.53)
            sdk.history_candlesticks_by_date.return_value=[dict(timestamp=STAMP,close=127.53,trade_session='Intraday')]
            self.assertEqual(p.daily_closes('NVDA.US',DAY,DAY,'forward')[DAY],127.53)
            cli.assert_not_called()


class EvidenceTests(TestCase):
    def test_quote_stock_flows_and_pc_have_distinct_units(self):
        data=md.Upload.model_validate(payload())
        facts=md.calculate(data)
        self.assertEqual(facts['capital']['net_to_classified_pct'],40)
        self.assertEqual(facts['capital']['net']['large'],30)
        self.assertEqual(facts['options']['volume_pc'],.6)
        self.assertEqual(facts['options']['open_interest_pc'],.75)
        self.assertIsNone(facts['options']['prior_median'])
        self.assertIsNone(md.ratio(3,0))
        self.assertEqual(md.ratio(0,100),0)

    def test_median_excludes_last_observation(self):
        p=payload()
        for n in range(1,11):
            p['option_days'].append(dict(day=v4.ratings.calendar().session_offset(DAY,-n).date(),calls=1,puts=n))
        self.assertEqual(md.calculate(md.Upload.model_validate(p))['options']['prior_median'],5.5)
        levels=md.derivative_comparisons(md.Upload.model_validate(p).option_days)
        self.assertEqual(levels['volume']['relation'],'below')
        self.assertIsNone(levels['open_interest']['own_median'])
        for row in p['option_days'][1:]:
            row.update(put_open_interest=2,call_open_interest=5)
        levels=md.derivative_comparisons(md.Upload.model_validate(p).option_days)
        self.assertEqual(levels['open_interest']['own_median'],.4)
        self.assertEqual(levels['open_interest']['relation'],'above')
        self.assertEqual(levels['volume']['own_median'],5.5)
        self.assertEqual(levels['volume']['total_relation'],'above')
        self.assertEqual(levels['volume']['total_median'],6.5)
        self.assertIn('期权成交量合计高于其自身历史中位数',md.comparison_text(levels))
        self.assertIn('成交量认沽认购比低于其自身历史中位数',md.comparison_text(levels))

    def test_price_analysis_cannot_invent_ratio_numbers(self):
        with self.assertRaises(ValidationError):
            v4.MarketJudgment(interpretation='参考错误的中位数 1.58',alternative='数据之间有分歧',
                falsifier='重新核对价格变化',evidence_ids=['observations','limitations'])

    def test_bad_imports_blocked(self):
        for extra in [{'source':'sdk_hmac'},{'token':'token'},{'quote':{'at':(STAMP+timedelta(minutes=1)).isoformat(),'last':1}},
                      {'option_days':payload()['option_days']*2},{'option_days':[dict(day='2026-12-12',calls=2,puts=0)]},
                      {'symbol':'XYZ/../.US'},{'symbol':'700.HK'},{'observed_at':(datetime.now(timezone.utc)+timedelta(minutes=10)).isoformat()}]:
            with self.assertRaises(ValidationError):md.Upload.model_validate({**payload(),**extra})

    def test_incomplete_day_and_volume_mismatch(self):
        s={'symbol':'NVDA.US','timestamp':str(int((STAMP-timedelta(hours=16)).timestamp())),
           'total_put_volume':'3','total_call_volume':'2','total_volume':'5'}
        self.assertFalse(md.option_rows({'stats':[s]},'NVDA.US',STAMP-timedelta(minutes=1)))
        self.assertEqual(md.option_rows({'stats':[s]},'NVDA.US',STAMP)[0].puts,3)
        for body in [{'stats':[{**s,'total_volume':'6'}]},{'stats':[{**s,'symbol':'AAPL.US'}]},{'_truncated':True,'stats':[]}]:
            with self.assertRaises(ValueError):md.option_rows(body,'NVDA.US',STAMP)

    def test_permission_failure_scoped_to_missing_sections(self):
        def respond(method,args):
            if method=='quote.quote':return [dict(symbol='NVDA.US',last_done=10,timestamp=STAMP.isoformat())]
            if method=='quote.depth':return {'asks':[{'position':1,'price':None,'volume':0}],'bids':[]}
            raise context_provider.ProviderError('longbridge_permission')
        with patch.object(gate,'transport',return_value='terminal_api'):
            data=md.collect(md.Query(symbol='NVDA.US'),Obj(_quote_rpc=respond))
        self.assertEqual(data.gaps['depth'],'no_data')
        self.assertEqual(data.gaps['option_days'],'longbridge_permission')
        self.assertNotIn('options',data.facts)
        self.assertEqual(data.facts['quote']['last'],10)
        self.assertFalse(data.facts['quote']['fresh_at_capture'])

    def test_standardized_upload_and_preparation(self):
        c=TestClient(app)
        archive={}
        def save(key,fn,*args,**kwargs):
            if key not in archive:archive[key]=fn()
            return archive[key]
        with patch.object(md,'read_resource',side_effect=save),patch.object(md,'committed_resource',side_effect=lambda k,m:(124,STAMP,archive[k])):
            a=c.post('/v1/market-data/import',json=payload()).json()
            self.assertEqual(a['revision'],124)
            self.assertTrue(a['stale']['quote'])
            self.assertEqual(c.post('/v1/market-data/import',json=payload()).json()['data'],a['data'])
            self.assertEqual(len(archive),1)
            self.assertEqual(c.post('/v1/market-data/import',json=payload(),headers={'origin':'https://bad.invalid'}).status_code,403)
            with patch.object(md,'read',return_value=(124,STAMP,a['data'])):
                p=c.post('/v1/research/prepare',json={'operation':'market_evidence','data_revision':124}).json()
                self.assertEqual(p['facts']['source'],'codex')
                self.assertEqual(p['status'],'awaiting_model')
                self.assertIsNone(p['probability_up'])


class PaperReconciliationTests(TestCase):
    def data(self):
        fill=dict(order_id='o',side='buy',symbol='NVDA.US',filled_at=STAMP,quantity=2)
        return dict(source='longbridge_paper',currency='USD',day=DAY,as_of=STAMP,day_revision=2,source_revision=1,
             fills=[dict(fill,trade_id='a',price=100),dict(fill,trade_id='b',price=102)],
             positions=[dict(symbol='NVDA.US',quantity=4,cost_price=101)],fees_by_order_usd={'o':1},cash_usd=50)

    def test_declaration_and_duplicate_execution_guard(self):
        body=self.data()
        for change in [{'source':'live'},{'positions':body['positions']*2},{'fills':body['fills']*2},
                       {'account_id':'not-allowed'},{'fees_by_order_usd':{'unknown':1}}]:
            with self.assertRaises(ValidationError):paper.Export.model_validate({**body,**change})

    def test_vwap_fee_once_and_no_fake_zero(self):
        export=paper.Export.model_validate(self.data())
        row=Obj(day=DAY,active_rating=1,fills=[dict(symbol='NVDA.US',quantity=5,side='buy',reference_close=100,simulated_price=100.1)],
                positions_usd={'NVDA.US':500},nav_usd=550,price_revision=3)
        board=Obj(through=DAY,checks={'NVDA.US':Obj(pairs={DAY:[101,99]},rejected=[],blocked_days=[])})
        r=paper.compare(export,row,board)
        self.assertEqual(r.executions[0]['reported_vwap'],101)
        self.assertEqual(r.executions[0]['quantity_status'],'partial')
        self.assertEqual(r.fees_usd,1)
        self.assertEqual(r.nav_usd,454)
        board.checks={}
        export.fees_by_order_usd={}
        r=paper.compare(export,row,board)
        self.assertIsNone(r.fees_usd)
        self.assertIsNone(r.nav_usd)
        self.assertFalse(r.broker_identity_verified)
