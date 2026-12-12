from datetime import date, datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock, patch
from collections import defaultdict
from copy import deepcopy

from fastapi.testclient import TestClient

from market_signal import price_quality as quality, ratings, research_validation as validation
from market_signal.api import app
from market_signal.context_provider import DailySample, LongbridgeProvider, ProviderError, clean_daily_rows
from market_signal.regime_statistics import join_closes
from market_signal.workflow import normalize_mcp
from test_research_validation import fixture, plan


DAYS = [date(2026,11,30), date(2026,12,1), date(2026,12,2)]


def check(raw, forward, actions=None, previous=None):
    return quality.analyze(DAYS, DailySample(dict(zip(DAYS,raw))), DailySample(dict(zip(DAYS,forward))),
                           actions or {}, [], previous or {})


def board(row, symbol="KO.US", sessions=DAYS):
    return quality.Board(through=sessions[-1], generated_at=datetime.now(timezone.utc), sessions=sessions,
                         checks={symbol:row},status="clean")


class PriceQualityTests(TestCase):
    def test_full_recheck_finds_corrections_despite_recent_partial_checks_and_then_reuses_result(self):
        end=date(2026,12,2)
        cal=ratings.calendar()
        sessions=list(cal.sessions_in_range(cal.session_offset(end,1-quality.WINDOW),end).date)
        anchor=cal.previous_session(sessions[0]).date()
        before={d:100.0 for d in [anchor,*sessions]}
        original=quality.analyze(sessions,DailySample(before),DailySample(before),{},[],{},anchor)
        now=datetime.now(timezone.utc)
        cached=quality.Board(through=end,generated_at=now-timedelta(hours=7),sessions=sessions,anchor_day=anchor,
            checks={'NVDA.US':original,'SPY.US':original.model_copy(update={'source_gaps':['split/incomplete']})},
            status='incomplete').model_dump(mode='json')
        saved=deepcopy(cached)
        provider=Mock()
        def fetch(code,start,stop,mode,*,required=()):
            return DailySample({**before,**({end:101.0} if code=='NVDA.US' else {})})
        provider.daily_close_sample.side_effect=fetch
        def update(key,build,*args,**kwargs):
            nonlocal cached
            cached=build(cached)
            return cached
        with patch.object(quality,'scope',return_value={'SPY.US','NVDA.US'}),\
             patch.object(validation,'latest_closed',return_value=end),\
             patch.object(quality,'read_board',side_effect=lambda *args:(9,now,cached)),\
             patch.object(quality,'baseline',return_value=(None,None,{},{})),\
             patch.object(quality,'calendars',return_value=(defaultdict(dict),defaultdict(list))),\
             patch.object(quality,'context_provider',return_value=provider),\
             patch.object(quality,'update_on_change',side_effect=update),patch.object(quality,'publish_reference'):
            first=quality.refresh(end)
            self.assertEqual(provider.daily_close_sample.call_count,4)
            self.assertEqual(first['checks']['NVDA.US']['changed_days'],[str(end)])
            self.assertEqual((first['previous_through'],first['previous_revision']),(str(end),9))
            self.assertGreaterEqual(datetime.fromisoformat(first['full_checked_at']),now)
            self.assertEqual(quality.refresh(end),first)
            self.assertEqual(provider.daily_close_sample.call_count,4)
        self.assertEqual(saved['checks']['NVDA.US']['pairs'][str(end)],[100,100])

    def test_cleaner_deduplicates_and_isolates_wrong_basis_or_conflicts_in_either_order(self):
        row = dict(time="2026-11-30T05:00:00Z", close=12, open=10, low=9, high=13, volume=4)
        invalid = {**row,"time":str(DAYS[1]),"high":10}
        for other in ({"adjust":"none"},{"session":"post"},{"symbol":"SPY.US"},{"adjust_type":0},{"volume":5}):
            for data in ([row,{**row,**other}], [{**row,**other},row]):
                result = clean_daily_rows(data + [invalid],"KO.US",DAYS[0],DAYS[-1],"forward")
                self.assertEqual(result.closes, {})
                self.assertEqual(set(result.rejected), set(DAYS[:2]))
        result = clean_daily_rows([row,row,{"time":"bad","close":3},{"time":str(DAYS[-1]),"close":float("nan")}],
                                  "KO.US", DAYS[0], DAYS[-1], "forward")
        self.assertEqual((result.closes,result.duplicates,result.undated),({DAYS[0]:12},1,1))
        self.assertEqual(result.rejected[DAYS[-1]],"invalid_daily_price")

    def test_forward_regular_import_rejects_contradictory_row_labels_and_duplicates(self):
        row = dict(timestamp=str(DAYS[0]),open=5,high=6,low=4,close=5,volume=20)
        payload = dict(adjustment="forward",session="regular",candles={"KO.US":[row,{**row,"adjust":"none"}]})
        with self.assertRaisesRegex(ValueError,"metadata"):
            normalize_mcp(payload)
        payload["candles"]["KO.US"] = [row,{**row,"volume":21}]
        with self.assertRaisesRegex(ValueError,"Conflicting"):
            normalize_mcp(payload)

    def test_cash_split_reverse_split_and_genuine_large_move(self):
        cash = {"type":"dividend","currency":"USD","data_kv":[{"type":"ex-dividend","value_raw":"0.53"}]}
        result = check([95.94,93.98,94.58],[95.412,93.98,94.58],{DAYS[1]:[cash]})
        self.assertEqual([(f.kind,f.result) for f in result.findings],[("dividend","confirmed")])
        for ratio,raw,forward in [("10-for-1",[1208.88,121.79,120],[120.404,121.254,119.47]),
                                  ("1-for-10",[2,20,21],[20,20,21])]:
            result = check(raw,forward,{DAYS[1]:[{"type":"split","content":ratio+" Stock Split"}]})
            self.assertEqual(result.findings[0].result,"confirmed")
            self.assertEqual(result.blocked_edges,[])
        result = check([100,55,70],[50,27.5,35])
        self.assertEqual((result.findings,result.blocked_edges),([],[]))

    def test_confirmed_action_without_expected_adjustment_and_unknown_factor_block_only_the_edge(self):
        action = {"type":"split","content":"10-for-1 Stock Split"}
        result = check([100,10,11],[100,10,11],{DAYS[1]:[action]})
        self.assertEqual(result.findings[0].result,"mismatch")
        self.assertEqual((result.blocked_days,result.blocked_edges),([],[DAYS[1]]))
        result = check([100,10,11],[10,10,11])
        self.assertEqual(result.findings[0].result,"unexplained")
        self.assertEqual(result.blocked_edges,[DAYS[1]])
        unknown = check([100,99,101],[100,99,101],{DAYS[1]:[{"type":"dividend","currency":"EUR"}]})
        self.assertEqual(unknown.findings[0].result,"unverified")
        self.assertIsNone(unknown.findings[0].expected_factor)

    def test_first_session_action_uses_previous_session_anchor(self):
        anchor = date(2026,11,27)
        raw = DailySample({anchor:200,DAYS[0]:100,DAYS[1]:105,DAYS[2]:103})
        forward = DailySample({anchor:100,DAYS[0]:100,DAYS[1]:105,DAYS[2]:103})
        actions = {DAYS[0]:[{"type":"split","content":"2-for-1 Stock Split"}]}
        result = quality.analyze(DAYS,raw,forward,actions,[],{},anchor)
        self.assertEqual((result.findings[0].result, len(result.pairs),result.rejected),("confirmed",3,{}))
        self.assertEqual(result.anchor_pair,(200,100))
        result = quality.analyze(DAYS,raw,DailySample(),actions,["forward/unavailable"],{},anchor)
        self.assertEqual((result.findings[0].result,result.blocked_days),("unverified",DAYS))

    def test_uniform_rebase_and_dated_revisions_remain_distinct_from_missing_history(self):
        pairs = dict(zip(DAYS,[(50,50),(52,52),(51,51)]))
        self.assertEqual(quality.compare_vintage(pairs,{d:(None,p[1]*2) for d,p in pairs.items()}),("uniform_rebase",[]))
        for old,reason in [((None,54),"return_revision"),((54,52),"raw_revision")]:
            self.assertEqual(quality.compare_vintage(pairs,{**pairs,DAYS[1]:old}),(reason,[DAYS[1]]))
        self.assertEqual(quality.compare_vintage(pairs,{}),("insufficient_overlap",[]))

    def test_quarantine_applies_to_sequences_actually_scored_and_preserves_frozen_input(self):
        saved, capture = fixture()
        days = sorted(capture.closes["NVDA.US"])
        prices = capture.closes["NVDA.US"]
        sample = DailySample(dict(prices))
        row = quality.analyze(days,sample,sample,{},[],{})
        report = board(row,"NVDA.US",days)
        scaled = {day:price/2 for day,price in prices.items()}
        self.assertEqual(quality.disputed_edges(scaled,report,row),set())
        changed = {**prices,days[1]:prices[days[1]]*1.1}
        capture = capture.model_copy(update={"closes":{**capture.closes,"NVDA.US":changed}})
        before = capture.model_dump_json()
        filtered = quality.apply_to_capture(capture,report)
        self.assertEqual(filtered.blocked_edges,{"NVDA.US":days[1:3]})
        self.assertEqual(capture.model_dump_json(),before)
        checks = validation.build_checkpoints([saved],filtered,plan())
        self.assertTrue(all(r.status=="missing_data" for r in checks if r.symbol=="NVDA.US"))
        self.assertTrue(all(r.result_pct is not None for r in checks if r.symbol==ratings.MARKET))
        # A fresh entry at the disputed edge can earn the following clean return.
        row.blocked_edges=[days[1]]
        filtered = quality.apply_to_capture(capture.model_copy(update={"closes":{**capture.closes,"NVDA.US":prices}}),report)
        saved.first_seen_at = datetime(2026,11,25,22,tzinfo=timezone.utc)
        next_day = validation.build_checkpoints([saved],filtered,plan())
        self.assertEqual(next(r.status for r in next_day if r.horizon==1 and r.symbol=="NVDA.US"),"diagnostic")

    def test_bounded_calendar_filters_other_dates_symbols_and_never_hides_pagination(self):
        provider = LongbridgeProvider()
        event = {"symbol":"KO.US","type":"dividend"}
        feed = {"list":[{"date":"2026-12-01","infos":[event,{**event,"symbol":"NVDA.US"}]},
                        {"date":"2026-12-10","infos":[event]}],"next_date":"2026-12-02"}
        with patch.object(provider,"_read",return_value=feed) as call:
            self.assertEqual(provider.action_calendar("dividend",["KO.US"],DAYS[0],DAYS[-1]),([(DAYS[1],event)],False))
            self.assertIn("--symbol",call.call_args.args[0])
        with patch.object(provider,"action_calendar",side_effect=ProviderError("unavailable")):
            events, gaps = quality.calendars(provider,["KO.US"],DAYS[0],DAYS[-1])
        self.assertFalse(events); self.assertEqual(gaps["KO.US"],["dividend/incomplete","split/incomplete"])

    def test_recovery_skips_holiday_and_recovers_one_gap_without_forecasting(self):
        before = date(2026,11,25)
        self.assertEqual(quality.next_missed({before,DAYS[-1]},DAYS[-1]),date(2026,11,27))
        self.assertIsNone(quality.next_missed(set(DAYS),DAYS[-1]))
        self.assertIsNone(quality.next_missed(set(),DAYS[-1]))

    def test_annual_seam_rejects_different_vintages_without_modifying_the_old_series(self):
        series = {DAYS[0]:10}
        for chunk in ({DAYS[1]:12},{DAYS[0]:9.9,DAYS[1]:12}):
            with self.assertRaisesRegex(ValueError,"overlapping"):
                join_closes(series,chunk,DAYS[0])
            self.assertEqual(series,{DAYS[0]:10})
        join_closes(series,{DAYS[0]:10,DAYS[1]:12},DAYS[0])
        self.assertEqual(series[DAYS[1]],12)

    def test_public_endpoint_only_reads_pinned_results(self):
        report = board(check([1,2,3],[1,2,3])).model_dump(mode="json")
        client = TestClient(app)
        with patch.object(quality,"read_board",return_value=(32,None,report)) as read, patch.object(quality,"refresh") as fetch:
            response = client.get("/v1/research/price-quality?through=2026-12-02&revision=32")
            self.assertEqual(response.json()["revision"],32)
            read.assert_called_once_with(DAYS[-1],32)
            self.assertEqual(client.get("/v1/research/price-quality?revision=32").status_code,422)
            self.assertEqual(client.post("/v1/research/price-quality").status_code,405)
            fetch.assert_not_called()
