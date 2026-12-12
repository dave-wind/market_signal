import base64
from datetime import date, datetime, timedelta, timezone
import hashlib
from unittest import TestCase
from unittest.mock import Mock, patch

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from market_signal import futu_macro as macro, macro_topics, macro_triggers
from market_signal.futu_quotes import FutuQuotes, QuoteError

UTC = timezone.utc
NOW = datetime(2026, 11, 6, 13, 30, tzinfo=UTC)
DAY = date(2026, 11, 5)


class MacroDataTests(TestCase):
    def test_signed_readonly_request_matches_transmitted_body_and_path(self):
        key = Ed25519PrivateKey.generate()
        private = key.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
        def transport(req):
            path, _, query = req.url.raw_path.partition(b"?")
            digest = hashlib.sha256(req.content).hexdigest() if req.content else ""
            payload = "\n".join([req.headers["X-Timestamp"], req.method, path.decode(), query.decode(), digest])
            key.public_key().verify(base64.b64decode(req.headers["Authorization"]), payload.encode())
            self.assertEqual(req.url.host, "webapi.futunn.com")
            if req.method == "POST":
                self.assertIn(b"US.CLmain", req.content)
                body = {"snapshot_list": []}
            else:
                self.assertIn(b"ktype=2", query)
                body = {"kline_list": []}
            return httpx.Response(200, json={"ret_code":0, "data":body})
        with patch.dict("os.environ", {"FUTU_API_KEY":"test", "FUTU_SECRET":base64.b64encode(private).decode()}):
            with httpx.Client(transport=httpx.MockTransport(transport)) as client:
                api = FutuQuotes(client)
                self.assertEqual(api.bars("BD.US2Y", DAY, DAY), [])
                self.assertEqual(api.snapshot(["US.CLmain"]), [])

    def test_trading_date_bp_return_points_and_settlement(self):
        points = macro.daily_points([{"date":"20261105","close":"4.4743","last_close":"4.5979"},
                                    {"date":"20261106","close":9,"last_close":1}], "BD.US2Y", {DAY})
        self.assertEqual(list(points), [DAY])
        self.assertEqual((points[DAY].change, points[DAY].change_unit), (-12.36, "bp"))
        oil = macro.price("US.CLmain", 91.2, 88.04, 90.52)
        self.assertEqual((oil.value, oil.change, oil.settlement), (91.2, 3.589278, 90.52))
        self.assertEqual(macro.price("US..VIX", 28.18, 16.61).change, 11.57)
        self.assertIsNone(macro.price("US.CLmain", 1, 0).change)

    def test_release_time_excludes_future_and_converts_percent_units(self):
        row = dict(data_time="2026-10-01", release_time="2026-11-06 21:30:00", unit_type="PERCENT",
                   value="0.041", predict_value="0.042", previous_value="0.043")
        future = {**row, "data_time":"2026-11-01", "release_time":"2026-12-04 21:30:00", "value":"0"}
        self.assertIsNone(macro.latest_release([future, row], 1003000007, NOW-timedelta(seconds=1)))
        release = macro.latest_release([future, row], 1003000007, NOW)
        self.assertEqual((release.value, release.surprise, release.surprise_unit), (4.1, -0.1, "个百分点"))
        self.assertEqual(release.published_at, NOW)
        with self.assertRaises(ValueError):
            macro.latest_release([{**row,"unit_type":"VALUE"}], 1003000007, NOW)
        with self.assertRaisesRegex(QuoteError,"占位"):
            macro.latest_release([{**row,"value":"0"}], 1003000007, NOW)

    def test_latest_session_respects_half_days_and_incomplete_civil_day(self):
        sat = datetime(2026, 11, 28, 12, tzinfo=UTC)
        self.assertEqual(macro.session_window(None, sat)[-1], date(2026, 11, 27))
        fri = sat-timedelta(days=1)
        self.assertEqual(macro.session_window(None, fri)[-1], date(2026, 11, 25))
        with self.assertRaises(ValueError):
            macro.session_window(date(2026, 11, 26), sat)

    def test_ranks_exclude_target_treat_ties_and_require_all_four(self):
        days = [DAY-timedelta(days=i) for i in range(60,-1,-1)]
        history = {s: {d:macro.price(s, 101, 100) for d in days} for s in macro.DAILY}
        factors, score = macro.shock_factors(history, days)
        self.assertEqual((factors["stocks"].reference_count, score), (60,50))
        history["US..SPX"][DAY] = macro.price("US..SPX", 95, 100)
        factors, score = macro.shock_factors(history, days)
        self.assertEqual((factors["stocks"].percentile, score), (100,62.5))
        for day in days[:11]:
            del history["US.CLmain"][day]
        factors, score = macro.shock_factors(history, days)
        self.assertEqual(factors["energy"].reference_count, 49)
        self.assertIsNone(score)

    def test_permission_failure_does_not_hide_other_market_or_future_stamp(self):
        snapshot = {"code":"US.CLmain", "last_price":91.2, "prev_close_price":88.04, "data_date":"2026-11-06",
                    "update_time":int(NOW.timestamp()*1000)}
        api = Mock()
        api.snapshot.side_effect = [QuoteError("不支持"), [snapshot,{**snapshot,"code":"US.BZmain",
                                   "update_time":snapshot["update_time"]+1000}]]
        quotes, gaps = macro.live_prices(api, NOW)
        self.assertEqual(set(quotes), {"US.CLmain"})
        self.assertEqual(set(gaps), {"BD.US2Y", "US.BZmain"})
        self.assertEqual(quotes["US.CLmain"].status, "近五分钟更新")

    def test_historical_overlay_never_calls_today_news_or_financials(self):
        config = macro_topics.settings()
        api = Mock()
        with patch.object(macro_topics, "poll_news", side_effect=AssertionError):
            result = macro_topics.run_topics(["data-centers"], config, Mock(prices={}), NOW, api, True, replay=True)
        self.assertEqual(result["data-centers"].leads, [])
        self.assertIsNone(result["data-centers"].cashflows)
        api.cashflow.assert_not_called()


class TriggerTests(TestCase):
    def setUp(self):
        self.row = dict(id="NFP", title="非农", timestamp=NOW.isoformat(), source="长桥", estimate="65000", unit="人", actual="0")
        self.calendar = {"days":[{"events":[self.row], "official_releases":[]}]}

    def observe(self, now, previous=None, news=None):
        events, upcoming = macro_triggers.snapshot(self.calendar, news or {}, now)
        marks, fresh = macro_triggers.changes(events, previous or {}, now)
        return marks, [event.kind for event in fresh], upcoming

    def test_due_then_delayed_zero_then_correction_across_restart(self):
        marks, kinds, upcoming = self.observe(NOW - timedelta(seconds=1))
        self.assertEqual((kinds,upcoming), ([],NOW))
        self.row["actual"] = None
        marks, kinds, _ = self.observe(NOW, marks)
        self.assertEqual(kinds, ["calendar_due"])
        self.row["actual"] = "0"
        marks, kinds, _ = self.observe(NOW, marks)
        self.assertEqual(kinds, ["release"])
        restored = {k:macro_triggers.Mark.model_validate_json(v.model_dump_json()) for k,v in marks.items()}
        self.assertEqual(self.observe(NOW,restored)[1], [])
        self.row["actual"] = "1000"
        marks, kinds, _ = self.observe(NOW, restored)
        self.assertEqual(kinds, ["revision"])
        self.assertEqual(self.observe(NOW,marks)[1], [])
        self.assertEqual(self.observe(NOW+timedelta(days=8),marks)[0], {})

    def test_official_new_york_time_and_undated_event(self):
        self.calendar["days"] = [{"events":[], "official_releases":[
            {"date":"2026-11-06","time_et":"08:30","agency":"BLS","title":"非农"},
            {"date":"2026-11-06","time_et":None,"agency":"Fed","title":"会议"}]}]
        self.assertEqual(self.observe(NOW-timedelta(hours=1))[2], NOW)
        self.assertEqual(self.observe(NOW)[1], ["calendar_due"])

    def test_calendar_retains_multiplier_and_detects_unit_correction(self):
        self.row.update(actual="189", unit="人", multiplier="1000")
        events, _ = macro_triggers.snapshot(self.calendar, {}, NOW)
        event = next(e for e in events.values() if e.kind == "release")
        self.assertEqual((event.actual,event.multiplier,event.unit), ("189","1000","人"))
        marks, _ = macro_triggers.changes(events,{},NOW)
        self.row["multiplier"] = "1"
        self.assertEqual(self.observe(NOW,marks)[1], ["revision"])

    def test_news_independent_of_clock_and_calendar_deduplicated_across_topics(self):
        self.calendar = {}
        spec = macro_topics.settings()["topics"]["huang-oversight"]
        row = {"title":"民主党议员致函英伟达","excerpt":"委员会要求回应","time":NOW.isoformat(),
               "url":"https://example.org/report","source_name":"source"}
        leads = macro_topics.match_news([row, row, {**row,"title":"民主党谈两党议程","url":"https://example.org/b"},
                                       {**row,"time":(NOW+timedelta(seconds=1)).isoformat()}], spec, NOW)
        self.assertEqual(len(leads), 1)
        batch = macro_topics.NewsBatch(available=True, leads=leads)
        marks, kinds, _ = self.observe(NOW, news={"a":batch, "b":batch})
        self.assertEqual(kinds, ["news"])
        self.assertEqual(self.observe(NOW+timedelta(seconds=1), marks, {"b":batch})[1], [])


class SchedulingTests(TestCase):
    def test_new_news_invalidates_before_heartbeat_and_manual_has_separate_cursor(self):
        now = datetime.now(UTC)
        close = macro.build_close({}, {}, [DAY], now, now, {})
        close.gaps.clear()
        base = macro.Monitor(mode="持续观测", analyzed_at=now, close=close, latest_quotes={}, quote_gaps={}, topics={})
        topic = macro_topics.TopicResult(name="主题", status="待核验的新闻线索", compare=[], verification="", leads=[])
        def analyze(*args, **kw):
            return base.model_copy(update={"topics":{"a":topic}}) if kw.get("news") is not None else base.model_copy()
        cached = {}
        def store(key, update, model, ttl, reuse_if, **kw):
            if key not in cached or not reuse_if(cached[key]):
                cached[key] = update(cached.get(key))
            return cached[key]
        config = {"topics":{"a":{}}, "scheduled":["a"]}
        batch = macro_topics.NewsBatch(available=True, leads=[])
        with patch.object(macro, "update_on_change", side_effect=store), patch.object(macro_topics,"settings",return_value=config), \
             patch.object(macro_topics, "poll_news", return_value={"a":batch}), patch.object(macro, "analyze_monitor", side_effect=analyze) as calls:
            self.assertEqual(macro.scheduled_monitor({},300)["triggers"][0]["kind"], "startup")
            batch.leads.append(macro_topics.NewsLead(title="新闻", source="来源", url="https://example.org/n", published_at=now))
            report = macro.scheduled_monitor({},300)
            self.assertEqual(report["triggers"][0]["kind"], "news")
            self.assertEqual(macro.scheduled_monitor({},300), report)
            self.assertEqual(calls.call_count,2)
            with patch.object(macro,"read_resource",side_effect=lambda key,fn,*a,**kw: cached.setdefault(key,fn())):
                manual = macro.manual_monitor(DAY, [])
            self.assertFalse(manual["seen"])
            self.assertEqual(manual["triggers"][0]["kind"], "manual")
            self.assertEqual(cached[macro.KEY], report)
