from unittest import TestCase
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from market_signal.api import app
from market_signal import ratings


class FrontendRouteTests(TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_deep_links_share_shell_and_disable_html_caching(self):
        for path in ("/market", "/crypto", "/crypto?revision=42", "/stocks", "/stocks/NVDA.US", "/calendar?weeks=1&category=inflation", "/review?edition=42", "/history?symbol=TSLA.US"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertIn('id="main-nav"', response.text)
                self.assertRegex(response.text, r'src="/assets/app\.js\?v=[a-zA-Z0-9_-]+"')
        for asset in ("app.css", "app.js", "ui.js", "router.js", "jobs.js", "crypto.js", "rating-views.js", "rating-history.js", "calendar.js", "review.js", "macro-assessment.js"):
            self.assertEqual(self.client.get("/assets/" + asset).status_code, 200)

    def test_legacy_stock_link_preserves_symbol_and_canonicalizes_it(self):
        for source, target in (("/signals?symbol=US.NVDA", "/stocks/NVDA.US"),
                               ("/signals?symbol=BRK.B", "/stocks/BRK.B.US"),
                               ("/signals", "/stocks"), ("/signals?symbol=%3Cscript%3E", "/stocks")):
            with self.subTest(source=source):
                response = self.client.get(source, follow_redirects=False)
                self.assertEqual(response.status_code, 308)
                self.assertEqual(response.headers["location"], target)

    def test_reading_a_saved_stock_does_not_generate_an_ai_rating(self):
        card = ratings.Rated(id="NVDA.US", name="英伟达", scope="stock", grade=3,
                             reasons=["样本依据"], falsifier="条件变化", previous=None)
        edition = ratings.PublishedEdition(model_version=ratings.VERSION, model="test", slot="query",
                                  source_session="2026-12-01", published_at="2026-12-02T14:00:00Z",
                                  horizon=20, cards=[card], evidence={},revision_id=42,resource_key="rating/example",
                                  first_seen_at="2026-12-02T14:00:01Z",history_date="2026-12-02")
        with patch.object(ratings, "saved_rating", return_value=edition) as read, patch.object(ratings, "publish") as publish:
            response = self.client.get("/v1/ratings/US.NVDA")
            self.assertEqual(response.status_code, 200)
            read.assert_called_once_with("NVDA.US",None)
            publish.assert_not_called()
        with patch.object(ratings, "saved_rating", side_effect=LookupError):
            self.assertEqual(self.client.get("/v1/ratings/AAPL.US").status_code, 404)
        self.assertEqual(self.client.get("/v1/ratings/HK.700").status_code, 422)

    def test_latest_stock_query_skips_editions_that_do_not_cover_the_symbol(self):
        def edition(cards):
            return ratings.Edition(model_version=ratings.VERSION, model="test", slot="query",
                source_session="2026-12-01", published_at="2026-12-02T14:00:00Z", horizon=20,
                cards=[ratings.Rated(id=symbol, name=symbol, scope="stock", grade=3, reasons=["依据"],
                                    falsifier="条件变化", previous=None) for symbol in cards], evidence={}).model_dump_json()
        connection = MagicMock()
        cursor = connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (42,"rating/example",datetime(2026,12,2,14,tzinfo=timezone.utc))
        payload=ratings.Edition.model_validate_json(edition(["NVDA.US","KO.US"])).model_dump(mode="json")
        with patch.object(ratings, "connect_from_env", return_value=connection), patch.object(ratings, "publish") as publish,\
             patch.object(ratings,"committed_resource",return_value=(42,None,payload)):
            saved = ratings.saved_rating("NVDA.US")
        self.assertEqual([card.id for card in saved.cards], ["NVDA.US"])
        self.assertIn("JSON_CONTAINS",cursor.execute.call_args.args[0])
        self.assertEqual(saved.revision_id,42)
        publish.assert_not_called()
