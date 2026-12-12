from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from market_signal import filing_research as filings, forward_checks, model_experiments as experiments, public_finance as public
from market_signal.api import app


class PublicDataTests(TestCase):
    def test_market_identity(self):
        for user,symbol in [('us.BRK.B','BRK.B.US'),('700.hk','00700.HK'),('SH.600519','600519.SH')]:
            self.assertEqual(public.normalize_symbol(user),symbol)
        for invalid in ('600519','https://example.org','NVDA.XY.US/','not a code','00000000.HK'):
            with self.assertRaises(ValueError): public.normalize_symbol(invalid)
        self.assertEqual(filings.subject('cik:1067983'),'CIK:0001067983')

    def test_tencent_exchange_time_and_exact_share_class(self):
        fields=['']*65
        for key,val in {1:'Company',2:'BRK_B.N',3:'20',4:'19',30:'2026-06-01 16:00:00',35:'USD',39:'22',51:'2'}.items():fields[key]=val
        with patch.object(public,'request',return_value=('v_usBRK_B="'+'~'.join(fields)+'";').encode()):
            out=public.tencent_quote('BRK.B.US').rows[0]
        self.assertEqual(out.observed_at.utcoffset(),timedelta(hours=-4))
        self.assertEqual(out.components['市净率（倍）'],2)
        fields[39]='loss'
        with patch.object(public,'request',return_value=('v_usBRK_B="'+'~'.join(fields)+'";').encode()):
            self.assertEqual(public.tencent_quote('BRK.B.US').rows[0].components,{'市净率（倍）':2})
        fields[2]='BRK_A.N'
        with patch.object(public,'request',return_value=('v_usBRK_B="'+'~'.join(fields)+'";').encode()),self.assertRaises(ValueError):
            public.tencent_quote('BRK.B.US')

    def test_east_unverified_exchange_is_never_guessed(self):
        with patch.object(public,'request',return_value=b'{"QuotationCodeTable":{"Data":[{"QuoteID":"116.00001"}]}}'),self.assertRaises(ValueError):
            public.east_secid('UNLISTED.US')
        self.assertEqual(public.east_secid('00700.HK'),'116.00700')

    def test_cftc_uses_category_longs_minus_shorts_and_verified_contract(self):
        import json
        def row(day,a,b,c,d):
            return {'report_date_as_yyyy_mm_dd':day,'cftc_contract_market_code':'13874A','asset_mgr_positions_long':a,
                    'asset_mgr_positions_short':b,'lev_money_positions_long':c,'lev_money_positions_short':d}
        data=[row('2026-12-01',90,40,30,80),row('2026-11-24',70,40,50,30)]
        with patch.object(public,'request',return_value=json.dumps(data).encode()):
            a,b=public.tff().rows
        self.assertEqual((a.value,a.previous,b.value,b.previous),(50,30,-50,20))
        data[0]['cftc_contract_market_code']='UNRELATED'
        with patch.object(public,'request',return_value=json.dumps(data).encode()),self.assertRaises(ValueError):public.tff()

    def test_company_ratios_match_issuer_and_financial_year(self):
        current={'SECUCODE':'00700.HK','DATE_TYPE_CODE':'001','REPORT_DATE':'2025-12-31','GROSS_PROFIT_RATIO':56}
        prior={**current,'REPORT_DATE':'2024-12-31','GROSS_PROFIT_RATIO':52}
        with patch.object(public,'east_rows',return_value=[current,prior]):
            row=public.annual_ratios('00700.HK').rows[0]
        self.assertEqual((row.label,row.value,row.previous,row.unit),('毛利率',56,52,'%'))
        with patch.object(public,'east_rows',return_value=[current,{**prior,'REPORT_DATE':'2023-12-31'}]):
            self.assertIsNone(public.annual_ratios('00700.HK').rows[0].previous)
        with patch.object(public,'east_rows',return_value=[{**current,'DATE_TYPE_CODE':'002'}]),self.assertRaises(ValueError):
            public.annual_ratios('00700.HK')

    def test_table_identifies_units_headings_and_negative_flows(self):
        html=b'<table><tr><td>noise</td></tr></table>Millions of dollars<table><tr><th></th><th>11/24/2026</th></tr><tr><td>Bond</td><td>-2,000</td></tr><tr><td>Total</td><td>1,200</td></tr><tr><td>Domestic</td><td>3,200</td></tr></table>'
        with patch.object(public,'request',return_value=html): result=public.etf_issuance()
        self.assertEqual(result.rows[0].value,-2000)
        self.assertEqual(result.rows[0].period,date(2026,11,24))
        with patch.object(public,'request',return_value=html.replace(b'Millions',b'Billions')),self.assertRaises(ValueError):public.etf_issuance()

    def test_snapshot_keeps_first_receipt_during_repeat_outage_and_regression(self):
        saved={}
        def store(key,update,*_,**kw):
            saved[key]=update(saved.get(key))
            return deepcopy(saved[key])
        def read(day):
            return public.DataSet(title='指数',url='https://example.com',basis='月度',rows=[public.Reading(label='增长',unit='点',value=51,period=day)])
        with patch.object(public,'update_on_change',side_effect=store):
            first=public.dataset('test',lambda:read('2025-12-01'))
            same=public.dataset('test',lambda:read('2025-12-01'))
            older=public.dataset('test',lambda:read('2025-11-01'))
            def unavailable():raise httpx.TimeoutException('timeout')
            lost=public.dataset('test',unavailable)
            empty=public.dataset('never',unavailable)
        self.assertEqual(first['available_at'],same['available_at'])
        self.assertEqual(first['data'],older['data'])
        self.assertEqual((lost['available_at'],lost['status']),(first['available_at'],'last_known'))
        self.assertEqual((empty['data'],empty['status']),(None,'unavailable'))

    def test_public_protocol_changes_only_registered_input(self):
        evidence={'prices':{},'structured_events':[{'category':'company','key':'story'}],'macro_factors':{'outlook':'x'},'public_finance':{'public.tff':{'value':8}}}
        original=deepcopy(evidence)
        c=experiments.arm_evidence(evidence,'C','public')
        d=experiments.arm_evidence(evidence,'D','public')
        self.assertEqual(d.pop('public_finance'),evidence['public_finance'])
        self.assertEqual(c,d)
        self.assertNotIn('public_finance',experiments.arm_evidence(evidence,'D','news'))
        self.assertEqual(evidence,original)

    def test_unreadable_reviewed_file_does_not_abort_other_sources(self):
        def missing():raise FileNotFoundError()
        def unavailable():raise httpx.TimeoutException('timeout')
        with patch.object(public,'update_on_change',side_effect=lambda key,update,*args,**kw:update(None)):
            result=public.dataset('etf',unavailable,reviewed=missing)
        self.assertEqual((result['status'],result['data']),('unavailable',None))
        self.assertIn('核验存档暂缺',result['issue'])

    def test_long_gap_in_collection_is_distinct_from_the_period_of_the_release(self):
        now=datetime.now(timezone.utc)
        old=now-timedelta(hours=8)
        raw={'available_at':old.isoformat(),'status':'observed','data':None}
        with patch.object(public,'resources_at',return_value={public.PREFIX+'gdp':(17,old,raw)}):
            self.assertTrue(public.market()['sources']['gdp']['refresh_overdue'])
            self.assertFalse(public.market(now)['sources']['gdp']['refresh_overdue'])

    def test_experiment_age_filters_and_reviewed_source_date(self):
        now=datetime(2026,12,6,tzinfo=timezone.utc)
        def source(day,when='observed',published=None):
            return {'data':{'rows':[{'period':day}],'published_on':published,'title':'x','basis':'y','url':'https://example.com'},
                    'available_at':now.isoformat(),'revision':8,'status':when}
        with patch.object(public,'market',return_value={'sources':{'tff':source('2026-10-01'),'etf':source('2026-12-01',published='2026-12-09'),
                        'southbound':source('2026-12-03','last_known'),'pmi':source('2026-11-01')}}):
            self.assertEqual(set(public.experimental_inputs(now)),{'public.pmi'})


class SourceTextTests(TestCase):
    def test_challenge_page_is_never_source_text(self):
        with self.assertRaises(ValueError):filings.extract(b'<title>Access Denied</title><p>Reference number 10</p>')

    def test_policy_document_requires_matching_date_and_document_type(self):
        when=datetime(2025,10,29,18,tzinfo=timezone.utc)
        html=b'<p>October 29, 2025</p><h1>Federal Reserve issues FOMC statement</h1><p>The target range was adjusted.</p>'
        def read(key,load,*_):
            archive['doc']=load()
        archive={}
        with patch.object(filings,'read_resource',side_effect=read),patch.object(filings,'committed_resource',side_effect=lambda *_:(3,when,archive['doc'])),patch.object(filings,'request',return_value=html):
            self.assertEqual(filings.policy_document('statement',when)['passage']['position'],3)
            with self.assertRaises(ValueError):filings.policy_document('statement',when+timedelta(days=1))
            with self.assertRaises(ValueError):filings.policy_document('press_conference',when)

    def test_retains_real_html_positions_ignores_scripts_and_makes_no_pdf_page_claim(self):
        raw=b'<head>not an observation</head><p>First</p><script>fake number</script><p>Net operating cash was 42.</p>'
        data=filings.extract(raw).model_dump()
        self.assertEqual(data['parts'],['First','Net operating cash was 42.'])
        self.assertEqual(data['unit'],'段')
        self.assertEqual(filings.find_passages(data,'OPERATING')[0]['position'],2)
        self.assertFalse(filings.find_passages(data,'fake'))

    def test_selection_only_accepts_eligible_source_and_pinned_revision(self):
        with patch.object(filings,'committed_resource',return_value=(12,None,{'sources':[]})),patch.object(filings,'request') as network:
            with self.assertRaises(LookupError):filings.passages(identity='research.unknown',revision=12)
        network.assert_not_called()
        for url in ['http://www.sec.gov/a','https://www.sec.gov.example.org/a','https://u@www.sec.gov/a','https://www.sec.gov:999/a']:
            with self.assertRaises(ValueError): filings.safe_link(url,filings.ISSUER_HOSTS)

    def test_api_bad_identity_and_clean_manager_lookup(self):
        client=TestClient(app)
        self.assertEqual(client.get('/v1/research/public-security/invalid%20value').status_code,422)
        with patch.object(filings,'index',return_value={'documents':[]}),patch.object(public,'quote_sources') as quotes:
            result=client.get('/v1/research/public-security/CIK:1067983').json()
        self.assertEqual(result['symbol'],'CIK:0001067983')
        quotes.assert_not_called()


class ForwardCheckTests(TestCase):
    def test_official_text_is_only_read_after_release_and_retries_are_bounded(self):
        from unittest.mock import Mock
        now=datetime(2026,12,1,12,tzinfo=timezone.utc); at=now+timedelta(hours=1)
        catalog={'imported_at':now.isoformat(),'revision':3,'sources':[{'id':'research.example','publisher':'机构',
                 'status':'current_view','factor_views':{'policy':'观察指引'},'horizon':'年度','url':'https://example.org'}]}
        event={'phase':'statement','release_at':at.isoformat()}
        read=Mock(side_effect=[httpx.TimeoutException('timeout'),{'url':'https://www.federalreserve.gov/','revision':5}])
        board=forward_checks.compile_cases(None,{'upcoming':[event]},catalog,now,read)
        read.assert_not_called()
        board=forward_checks.compile_cases(board,{},catalog,at,read)
        self.assertIn('超时',board['cases'][0]['status'])
        board=forward_checks.compile_cases(board,{},catalog,at+timedelta(minutes=30),read)
        self.assertEqual(read.call_count,1)
        board=forward_checks.compile_cases(board,{},catalog,at+timedelta(hours=1),read)
        self.assertEqual(board['cases'][0]['status'],'已核对官方原文')
        self.assertEqual(forward_checks.compile_cases(board,{},catalog,at+timedelta(days=1),read),board)

    def test_first_observation_is_frozen_and_later_vintage_kept_separate(self):
        now=datetime(2026,12,1,12,tzinfo=timezone.utc); at=now+timedelta(days=1)
        catalog={'imported_at':now.isoformat(),'revision':3,'sources':[{'id':'research.test','publisher':'资管',
                 'status':'current_view','factor_views':{'inflation':'通胀压力'},'horizon':'年度','url':'https://example.org'}]}
        event={'code':'30771844','release_at':at.isoformat(),'period':'2026-11','latest_source_forecast':0.2,'fact_id':11}
        board=forward_checks.compile_cases(None,{'upcoming':[event]},catalog,now)
        self.assertEqual(board['cases'][0]['forecast'],.2)
        event['latest_source_forecast']=.4
        again=forward_checks.compile_cases(board,{'upcoming':[event]},catalog,now+timedelta(hours=1))
        self.assertEqual(board,again)
        actual={**event,'first_actual':.3,'first_actual_seen_at':at.isoformat(),'pre_release_forecast':.25,'surprise':.05,'first_actual_fact_id':25}
        settled=forward_checks.compile_cases(board,{'release_quality':[actual]},catalog,at+timedelta(hours=1))
        case=settled['cases'][0]
        self.assertEqual((case['forecast'],case['outcome']['surprise']),(.2,.05))
        self.assertFalse(forward_checks.compile_cases(None,{'upcoming':[event],'release_quality':[actual]},catalog,at)['cases'])
        actual['source_disagreement']=True
        self.assertIsNone(forward_checks.compile_cases(board,{'release_quality':[actual]},catalog,at)['cases'][0]['outcome'])
