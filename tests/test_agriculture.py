"""No external providers or side effects. Dates and numbers below are synthetic fixtures."""
from datetime import date,datetime,timedelta,timezone
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import patch
import json

from fastapi.testclient import TestClient
from market_signal import (agri_sources as sources, agriculture as ag, agri_validation as validation,
                           sector_digest as digest, sector_news as news, sector_history, ratings, feishu_push)
from market_signal.api import app
from test_sector_briefings import fixture

NOW=datetime(2026,12,12,5,tzinfo=timezone.utc)
DAY=date(2026,12,11)
CAL=ratings.calendar()
CLOSE=CAL.session_close(DAY).to_pydatetime()
OUTLOOK="""300 PM EST Fri December 11 2026
6-10 DAY OUTLOOK TABLE
Outlook for Dec 17 - 21 2026
NEBRASKA A B   KANSAS B A   IOWA N N
8-14 DAY OUTLOOK TABLE
Outlook for Dec 19 - 25 2026
NEBRASKA N B   KANSAS B A   IOWA A B
"""


def agricultural_report():
    r=fixture()
    s=r.snapshot
    s.cutoff=CLOSE+timedelta(minutes=16)
    s.period='close'
    s.price_day=DAY
    s.revisions['agriculture']=24
    r.created_at=CLOSE+timedelta(minutes=20)
    s.topics['agriculture']=dict(name='农业与极端气候',companies=['DE.US'],price={'pct':-1.1},
        agri=dict(markets={k:dict(change_pct=.5,status='available',trailing_target_20d=1.) for k in ag.FUNDS},
                  evidence={'drought':dict(source_date='2026-12-08'),'outlook':dict(source_date='2026-12-11')}))
    a=r.analysis.model_dump()
    a['views'].append(dict(topic='agriculture',bias='分歧',affected=[],reason='农业企业传导有差异',news_ids=[],
        evidence_ids=['drought'],transmission='干旱程度与供给变化仍需区分',falsifier='核对下次单产和库存变化',
        directions={k:'正向' for k in ag.FUNDS}))
    r.analysis=digest.Assessment.model_validate(digest.contract(s).model_validate(a).model_dump())
    r.response_hash=digest.inputs_digest(r.analysis.model_dump(mode='json'))
    return r


class SourceTests(TestCase):
    def test_outlook_two_windows_preserve_codes_and_missing_states(self):
        x=sources.parse_outlook(OUTLOOK,NOW)
        self.assertEqual(x['windows']['6-10']['states']['NE']['precipitation'],'B')
        self.assertEqual(x['windows']['8-14']['states']['IA']['temperature'],'A')
        self.assertEqual(x['windows']['8-14']['start'],'2026-12-19')
        self.assertNotIn('ND',x['windows']['6-10']['states'])
        with self.assertRaises(ValueError):sources.parse_outlook(OUTLOOK,NOW-timedelta(days=2))
        with self.assertRaises(ValueError):sources.parse_outlook(OUTLOOK.replace('Dec 17','Dec 18'),NOW)
        with self.assertRaises(ValueError):sources.parse_outlook(OUTLOOK.split('8-14')[0],NOW)

    def test_outlook_next_year(self):
        raw=OUTLOOK.replace('December 11 2026','December 25 2026').replace(
            'Dec 17 - 21 2026','Dec 31 - Jan 4 2027').replace('Dec 19 - 25 2026','Jan 2 - 8 2027')
        x=sources.parse_outlook(raw,NOW+timedelta(days=14))
        self.assertEqual(x['windows']['6-10']['end'],'2027-01-04')

    def test_outlook_cross_year_with_both_years_and_legacy_forms(self):
        raw=OUTLOOK.replace('Fri December 11 2026','Tue December 22 2026').replace(
            'Dec 17 - 21 2026','Dec 28, 2026 - Jan 01, 2027').replace(
            'Dec 19 - 25 2026','Dec 30, 2026 - Jan 05, 2027')
        now=NOW+timedelta(days=11)
        parsed=sources.parse_outlook(raw,now)
        self.assertEqual(parsed['source_date'],'2026-12-22')
        self.assertEqual({k:(v['start'],v['end']) for k,v in parsed['windows'].items()},
                         {'6-10':('2026-12-28','2027-01-01'),'8-14':('2026-12-30','2027-01-05')})
        self.assertEqual(parsed['windows']['6-10']['states']['IA']['precipitation'],'N')
        self.assertEqual(parsed['windows']['8-14']['states']['IA']['precipitation'],'B')
        for text in (raw.replace(', 2026 -',' -'),raw.replace(', 20',' 20')):
            self.assertEqual(sources.parse_outlook(text,now),parsed)
        for before,after in [('28, 2026','28, 2027'),('30, 2026','30, 2025'),
                             ('01, 2027','01, 2026'),('05, 2027','05, 2026'),
                             ('Jan 01','Jan 02'),('Dec 30','Dec 31')]:
            with self.subTest(after=after), self.assertRaises(ValueError):
                sources.parse_outlook(raw.replace(before,after),now)

    def test_outlook_cross_year_without_start_year_requires_the_correct_end_year(self):
        raw=OUTLOOK.replace('Fri December 11 2026','Tue December 22 2026').replace(
            'Dec 17 - 21 2026','Dec 28 - Jan 01, 2026').replace('Dec 19 - 25 2026','Dec 30 - Jan 05, 2027')
        with self.assertRaises(ValueError):
            sources.parse_outlook(raw,NOW+timedelta(days=11))

    def test_drought_uses_exact_week_and_cumulative_area(self):
        raw=('MapDate,StateAbbreviation,None,D0,D1,D2,D3,D4,StatisticFormatID\n'
             '20261208,IA,30,70,35,10,5,0,1\n20261201,IA,40,60,30,13,8,0,1')
        self.assertEqual(sources.parse_drought(raw,'IA',DAY)['d2_week_pp'],-3.)
        self.assertIsNone(sources.parse_drought(raw.split('20261201')[0],'IA',DAY)['d2_week_pp'])
        for bad in [raw.replace('IA','IL'),raw.replace('35,10','35,50'),raw.replace('20261208','20261218')]:
            with self.assertRaises(ValueError):sources.parse_drought(bad,'IA',DAY)

    def test_crop_distinguishes_harvest_and_condition(self):
        raw="""Released November 30, 2026, by the National Agricultural Statistics Service
last weekly Crop Progress report issued for the 2026 season.
Corn Harvested - Selected States
State     :November 29, :November 22, :November 29, : 2021-2025
          : 2025 : 2026 : 2026 : Average
18 States ....: 99 94 97 99
Winter Wheat Condition - Selected States: Week Ending November 29, 2026
Very poor : Poor : Fair : Good : Excellent
18 States ....: 3 8 32 46 11
Previous week ..: 3 9 34 43 11
"""
        result=sources.parse_crop(raw,'https://example.invalid',NOW)
        self.assertTrue(result['season_ended'])
        self.assertEqual(result['rows'][0]['progress'],97)
        self.assertEqual(result['rows'][1]['good_excellent'],57)
        self.assertEqual(result['rows'][1]['previous'],54)
        with self.assertRaises(ValueError):sources.parse_crop(raw.replace('46 11','80 11'),'x',NOW)
        with self.assertRaises(ValueError):sources.crop_link('href="https://example.invalid/prog0025.txt"')

    def test_wasde_isolates_corn_and_same_marketing_year(self):
        raw="""WASDE - 111 - 12 December 2026
U.S. Feed Grain and Corn Supply and Use
2024/25 2025/26 Est. 2026/27 Proj. 2026/27 Proj.
Item Nov Dec
FEED GRAINS
Million Metric Tons
Ending Stocks 55 44 33 22
CORN
Yield per Harvested Acre 100 105 106 107
Million Bushels
Production 120 125 126 127
  Use, Total 100 100 100 100
Ending Stocks 5 14 14 15
"""
        def read(text):return sources.parse_wasde(text,'source',date(2026,12,1))['rows']['corn']
        r=read(raw.replace('\n','\r\n'))
        self.assertEqual((r['ending_mbu'],r['ending_mbu_change'],r['stocks_use_pct']),(15,1,15))
        self.assertNotIn('ending_mbu_change',read(raw.replace('2026/27 Proj.','2025/26 Est.',1)))
        with self.assertRaises(ValueError):read(raw.replace('Million Bushels','Million Metric Tons'))
        with self.assertRaises(ValueError):read(raw.replace('December','November'))
        with self.assertRaises(ValueError):read(raw.replace('CORN','OTHER'))

    def test_prior_observation_not_promoted_after_an_error(self):
        raw=dict(observed_at=NOW.isoformat(),data=sources.parse_outlook(OUTLOOK,NOW))
        self.assertEqual(ag.source_state('outlook',raw,NOW),'partial')
        self.assertEqual(ag.source_state('outlook',raw,NOW+timedelta(days=3)),'stale')
        self.assertEqual(ag.source_state('outlook',dict(raw,failed=True),NOW),'refresh_failed')
        self.assertEqual(ag.source_state('outlook',raw,NOW-timedelta(minutes=1)),'missing')
        self.assertEqual(ag.source_state('crop',dict(observed_at=NOW.isoformat(),
            data=dict(source_date='2026-11-30',season_ended=True)),NOW),'season_ended')

    def test_source_failure_is_local(self):
        def read(key,fn,model,*args,**kwargs):
            return fn(dict(observed_at=NOW.isoformat(),data={'source_date':'2026-11-30'}))
        with patch.object(ag,'committed_resource',side_effect=ag.ResourceNotFound()),\
             patch.object(ag,'update_on_change',side_effect=read),patch.object(sources,'collect',side_effect=ValueError()):
            self.assertTrue(ag.update_source('crop')['failed'])


class TopicTests(TestCase):
    def test_six_topics_and_unmodified_industries(self):
        cfg=news.settings()
        self.assertEqual(len(cfg.topics),6)
        topic=next(x for x in cfg.topics if x.id==ag.TOPIC)
        self.assertEqual(topic.symbols,['MOO.US'])
        self.assertEqual(set(ag.COMPANIES),set(topic.companies))
        self.assertEqual(len(digest.research_v4.sectors()),11)
        self.assertFalse(set(ag.FUNDS)&set(ratings.sector_targets()))

    def test_weather_headline_filtering_and_duplicates(self):
        cfg=news.settings()
        titles=['中国农业银行发布业绩','美国干旱可能导致玉米减产','USDA 下调美国玉米单产预估']
        rows=[dict(title=s,time=(NOW-timedelta(minutes=1)).isoformat()) for s in titles]
        result=news.merge(None,cfg,{ag.TOPIC:rows+rows},NOW)
        self.assertEqual(result.counts[ag.TOPIC],2)
        self.assertEqual([x.title for x in result.articles if x.important],[titles[-1]])
        self.assertFalse(news.candidates(result,cfg,NOW,[]))

    def test_no_new_read_time_when_pinned(self):
        panel=ag.Panel(observed_at=NOW,session='last_regular_close',price_day=DAY,
            markets={s:dict(status='available',last=5.,change_pct=1.,at=CLOSE.isoformat()) for s in ag.FUNDS},
            releases={},states={},revisions={})
        self.assertEqual(ag.view(panel,NOW)['funds_available'],5)
        stale=ag.view(panel,NOW+timedelta(days=5))
        self.assertEqual(stale['funds_available'],0)
        self.assertTrue(all(x['last'] is None for x in stale['markets'].values()))
        with self.assertRaises(ag.ResourceNotFound):ag.view(panel,NOW-timedelta(minutes=1))
        self.assertEqual(panel.markets['MOO.US']['last'],5)

    def test_forecasts_need_eligible_sources_and_quotes(self):
        r=agricultural_report()
        raw=r.analysis.model_dump()
        view=raw['views'][-1]
        model=digest.contract(r.snapshot)
        for bad in [dict(evidence_ids=['outlook']),dict(evidence_ids=['crop']),dict(directions={}),
                    dict(evidence_ids=['drought','drought'])]:
            with self.assertRaises(ValueError):
                model.model_validate(dict(raw,views=[raw['views'][0],{**view,**bad}]))
        r.snapshot.topics['agriculture']['agri']['markets']['WEAT.US']['status']='stale'
        with self.assertRaises(ValueError):model.model_validate(raw)
        view['directions']['WEAT.US']='待核实'
        self.assertTrue(model.model_validate(raw))

    def test_new_card_and_legacy_roundtrip(self):
        for r in (agricultural_report(),fixture()):
            saved=digest.Report.model_validate_json(r.model_dump_json())
            self.assertEqual(digest.inputs_digest(saved.analysis.model_dump(mode='json')),r.response_hash)
            payload=json.dumps(feishu_push.card(saved,88),ensure_ascii=False)
            self.assertLess(len(payload.encode()),feishu_push.MAX_BYTES)
            self.assertEqual('天气和供需会影响谁' in payload,'agriculture' in saved.snapshot.topics)
        r=agricultural_report()
        r2=r.model_copy(deep=True)
        r2.snapshot.revisions['agriculture']+=1
        stats=sector_history.measures([r,r,r2],NOW,['agriculture'])
        self.assertEqual(stats['1']['editions'],2)

    def test_endpoint_is_read_only(self):
        client=TestClient(app)
        with patch.object(ag,'read',return_value={'revision':2}) as read,patch.object(ag,'refresh') as refresh:
            self.assertEqual(client.get('/v1/research/agriculture?revision=2').status_code,200)
            read.assert_called_once_with(2)
            self.assertEqual(client.get('/v1/research/agriculture?revision=-1').status_code,422)
            self.assertEqual(client.post('/v1/research/agriculture').status_code,405)
            refresh.assert_not_called()

    def test_review_pins_original_evidence_without_stale_inputs(self):
        data=dict(price_day=str(DAY),revision=22,session='last_regular_close',revisions={'outlook':21},
                  coverage=dict(crop='season_ended',outlook='available'),states={},markets={},
                  observed_at=NOW.isoformat(),funds_available=5,releases={
                  'outlook':dict(observed_at=NOW.isoformat(),data=sources.parse_outlook(OUTLOOK,NOW)),
                  'crop':dict(data={'private':'must be excluded'})})
        with patch.object(ag,'read',return_value=data) as read:
            packet=digest.research_v4.prepare(dict(operation='agriculture_review',data_revision=22))
        read.assert_called_once_with(22)
        self.assertEqual(packet.revisions['agriculture'],22)
        self.assertEqual(set(packet.facts['evidence']),{'outlook'})
        self.assertNotIn('url',packet.facts['evidence']['outlook'])
        self.assertEqual(packet.status,'awaiting_model')

    def test_outlook_without_eligible_market_cannot_start_model(self):
        data=dict(price_day=str(DAY),session='last_regular_close',revisions={},
                  coverage=dict(crop='season_ended'),states={},markets={},
                  observed_at=NOW.isoformat(),funds_available=0,releases={})
        with patch.object(ag,'read',return_value=data):
            packet=digest.research_v4.prepare(dict(operation='agriculture_review',data_revision=22))
        self.assertEqual(packet.status,'blocked_data')


class ForwardTests(TestCase):
    def test_returns_never_mix_stock_and_fund_basis(self):
        entry=CAL.next_session(DAY).date()
        due=CAL.session_offset(entry,20).date()
        days=list(CAL.sessions_in_range(entry,due).date)
        def checks(last):
            pairs={d:(100.,100.) for d in days}
            pairs[due]=(last,last)
            return NS(pairs=pairs,blocked_days=[],blocked_edges=[],rejected={})
        board=NS(through=due,sessions=days,checks={'SPY.US':checks(110),'MOO.US':checks(105),'DBA.US':checks(105)})
        def score(code):return validation.evaluate(code,'正向',entry,20,due,lambda d:(72,board))
        self.assertEqual(score('MOO.US')['result_pct'],-5.)
        self.assertEqual(score('DBA.US')['result_pct'],5.)
        board.checks['SPY.US'].blocked_edges=[days[2]]
        self.assertEqual(score('MOO.US')['status'],'missing_prices')
        self.assertTrue(score('DBA.US')['hit'])
        del board.checks['DBA.US'].pairs[days[3]]
        self.assertIsNone(score('DBA.US')['result_pct'])

    def test_only_first_actual_close_is_eligible(self):
        r=agricultural_report()
        future=CAL.next_session(DAY).date()
        manual=r.model_copy(deep=True)
        manual.snapshot.period='manual'
        archived=[(1,CLOSE+timedelta(minutes=23),manual),(2,CLOSE+timedelta(minutes=24),r),
                  (3,CLOSE+timedelta(minutes=28),r),(4,NOW,r)]
        out=validation.summarize(archived,DAY,lambda _:self.fail('not due'),NOW)
        self.assertEqual(out['excluded'],{'other_period':1,'duplicate':1,'outside_window':1})
        self.assertEqual(out['dates'],1)
        self.assertEqual(len(out['rows']),5)
        self.assertEqual(out['rows'][0]['entry'],str(future))
        self.assertTrue(all(s['observed']==0 and s['hit_delta_pp'] is None for s in out['summaries']))
        self.assertIsNone(out['probability_up'])
