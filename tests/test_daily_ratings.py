from datetime import date, datetime, timedelta
from unittest import TestCase
from unittest.mock import MagicMock, patch
from hashlib import sha256
import json

from market_signal import ratings
from market_signal.market_context import NY


class DailyRatingTests(TestCase):
    def test_batch_contract_rejects_out_of_scope_and_duplicate_targets(self):
        from pydantic import ValidationError
        contract=ratings.batch_contract({'US_MARKET':'市场','NVDA.US':'股票'})
        def verdict(identity):return dict(id=identity,grade=3,reasons=['观察'],falsifier='变化')
        for ids in (['US_MARKET','US_MARKET'],['US_MARKET','WMT.US'],['US_MARKET']):
            with self.assertRaises(ValidationError):contract.model_validate({'cards':[verdict(i) for i in ids]})
        self.assertEqual(len(contract.model_validate({'cards':[verdict(i) for i in ['US_MARKET','NVDA.US']]}).cards),2)
    def test_live_batch_schema_repair_is_bounded_and_does_not_accept_invalid_cards(self):
        from market_signal.model_output import validated_json
        from market_signal.resource_store import ResourceUnavailable
        valid=json.dumps({'cards':[dict(id='US_MARKET',grade=3,reasons=['宏观分歧'],falsifier='变化')]})
        with patch.object(ratings,'chat_json',side_effect=[('test','{}'),('test',valid)]) as chat:
            model,batch=validated_json(chat,None,'test','{}',ratings.Batch,3200,'正式评级')
        self.assertEqual(len(batch.cards),1);self.assertEqual(chat.call_count,2)
        self.assertIn('JSON Schema',chat.call_args.args[1])
        with patch.object(ratings,'chat_json',return_value=('test','{}')) as chat:
            with self.assertRaisesRegex(ResourceUnavailable,'cards'):
                validated_json(chat,None,'test','{}',ratings.Batch,3200,'正式评级')
        self.assertEqual(chat.call_count,2)
    def test_same_day_features_recover_from_prior_complete_revision(self):
        day=date(2026,12,1)
        def row(revision,session,prices):
            raw=json.dumps({"model_version":"us-ratings/2.0","model":"test","slot":"query",
                "published_at":"2026-12-02T14:00:00Z","source_session":str(session),"horizon":20,
                "cards":[],"evidence":{"prices":prices}})
            return revision,sha256(raw.encode()).hexdigest(),raw
        feature={"close":100,"return_1d":1,"return_20d":2,"return_63d":3,"drawdown_63d":-1}
        connection=MagicMock()
        cursor=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value=[row(3,day,{"XLI.US":None}),
            row(2,date(2026,11,30),{"XLI.US":{**feature,"close":99}}),
            row(1,day,{"XLI.US":feature})]
        with patch.object(ratings,"connect_from_env",return_value=connection):
            found=ratings.archived_daily_features(day)
        self.assertEqual(found["XLI.US"],(feature,1))

    def test_macro_citations_accept_exact_aliases_and_preserve_unknown_ids(self):
        batch=ratings.Batch(cards=[ratings.Verdict(id="US_MARKET",grade=3,reasons=["宏观分歧"],
            falsifier="同步转强",macro_alignment="mixed",
            macro_evidence_ids=["ind:30771724","核心 PCE 同比","PAYEMS","made_up"])])
        aliases=ratings.normalize_citations(batch,{"indicators":[{"code":"30771724","name":"核心 PCE 同比"}]},
                                            [{"id":"PAYEMS"}])
        self.assertEqual(batch.cards[0].macro_evidence_ids,["30771724","PAYEMS","made_up"])
        self.assertNotIn("made_up",aliases.values())

    def test_session_windows_follow_nyse(self):
        def slot(stamp):
            return ratings.scheduled_slot(datetime.fromisoformat(stamp).replace(tzinfo=NY))
        for stamp, expected in [
            ("2026-11-25T08:29",None),("2026-11-25T08:30","pre"),
            ("2026-11-25T09:30",None),("2026-11-25T16:14",None),("2026-11-25T16:15","close"),
            ("2026-11-26T16:30",None),("2026-11-27T13:15","close"),
            ("2026-11-28T08:30",None),("2026-07-06T08:30","pre")]:
            with self.subTest(stamp=stamp):
                self.assertEqual(slot(stamp),expected)

    def test_query_and_formal_editions_use_separate_persistence_keys(self):
        with patch.object(ratings,"read_resource") as store, patch.object(ratings,'update_on_change') as query:
            for slot in ("pre","close","query"):
                ratings.publish({},slot)
            calls=store.call_args_list+query.call_args_list
            self.assertEqual(3,len({c.args[0] for c in calls}))
            self.assertEqual([None,None,300],[c.args[3] for c in calls])

    def test_price_window_and_gaps(self):
        days=[date(2026,1,1)+timedelta(days=i) for i in range(64)]
        prices={d:100+i for i,d in enumerate(days)}
        f=ratings.price_features(prices,days)
        self.assertEqual(63,f["return_63d"])
        self.assertEqual(round(100*(163/143-1),3),f["return_20d"])
        del prices[days[4]]
        self.assertIsNone(ratings.price_features(prices,days))

    def test_scorecard_reuses_the_committed_validation_instead_of_recomputing_returns(self):
        with patch('market_signal.research_validation.scorecard',return_value={'evaluated':2}) as saved,\
             patch.object(ratings,'editions') as old_formula:
            self.assertEqual(ratings.scorecard(),{'evaluated':2})
        saved.assert_called_once_with();old_formula.assert_not_called()
