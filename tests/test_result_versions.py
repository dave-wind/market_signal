from datetime import date, datetime, timezone
from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from market_signal import ratings, research_jobs as jobs, job_worker
from market_signal.api import app
from market_signal.resource_store import ResourceUnavailable
from test_research_jobs import job
from types import SimpleNamespace


def edition():
    return ratings.Edition(model_version=ratings.VERSION,model="fixture",slot="query",
        published_at="2026-12-02T14:00:00Z",source_session="2026-12-01",horizon=20,evidence={"as_of":"2026-12-02T13:59:00Z"},
        cards=[ratings.Rated(id="TSLA.US",name="特斯拉",scope="stock",grade=3,previous=None,reasons=["冻结依据"],falsifier="条件")])


class RatingResultVersionTests(TestCase):
    def test_request_keys_survive_midnight_and_preserve_legacy_scheduled_keys(self):
        first=date(2026,12,2);next_day=date(2026,12,3)
        key=ratings.publication_key("query","TSLA.US",first,"a"*32)
        self.assertEqual(key,ratings.publication_key("query","TSLA.US",next_day,"a"*32))
        self.assertNotEqual(key,ratings.publication_key("query","TSLA.US",first,"b"*32))
        self.assertTrue(key.endswith("/query"))
        self.assertEqual(ratings.publication_key("close",None,first),ratings.PREFIX+"book/2026-12-02/close")
        with self.assertRaises(ValueError):
            ratings.publication_key("close",None,first,"a"*32)

    def test_read_receipt_uses_original_observation_day_and_never_changes_frozen_payload(self):
        book=edition().model_dump(mode="json")
        original=dict(book)
        connection=MagicMock()
        cur=connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value=(42,"rating/old/query",datetime(2026,12,4,5,1,tzinfo=timezone.utc))
        with patch.object(ratings,"connect_from_env",return_value=connection),\
             patch.object(ratings,"committed_resource",return_value=(42,None,book)) as read:
            saved=ratings.saved_rating("TSLA.US",42)
            read.assert_called_once_with("rating/old/query",ratings.Edition,42)
            self.assertEqual(saved.history_date,date(2026,12,4))
            self.assertEqual(saved.published_at,edition().published_at)
            self.assertEqual(saved.evidence,edition().evidence)
            with self.assertRaises(LookupError):
                ratings.saved_rating("NVDA.US",42)
            with self.assertRaises(LookupError):
                ratings.saved_rating(revision=42)
        self.assertEqual(book,original)

    def test_result_endpoint_keeps_exact_job_revision_and_rejects_another_source(self):
        saved=ratings.PublishedEdition(**edition().model_dump(),revision_id=42,resource_key="rating/original/query",
            first_seen_at="2026-12-02T14:00:01Z",history_date="2026-12-02")
        complete=job(status="succeeded",progress=100,result_key=saved.resource_key,result_revision=42)
        with patch.object(jobs,"get_job",return_value=complete),patch.object(ratings,"saved_rating",return_value=saved) as read:
            response=TestClient(app).get("/v1/analysis-jobs/"+"a"*32+"/result")
            self.assertEqual(response.json()["revision_id"],42)
            self.assertEqual(response.json()["published_at"],"2026-12-02T14:00:00Z")
            read.assert_called_once_with("TSLA.US",42)
        with patch.object(jobs,"get_job",return_value=complete.model_copy(update={"result_key":"rating/another"})),\
             patch.object(ratings,"saved_rating",return_value=saved):
            with self.assertRaisesRegex(ResourceUnavailable,"原始来源"):
                jobs.result(complete.id)

    def test_fixed_revision_http_read_never_falls_back_to_latest_or_starts_research(self):
        client=TestClient(app)
        with patch.object(ratings,"saved_rating",side_effect=LookupError) as read,patch.object(jobs,"enqueue") as enqueue:
            self.assertEqual(client.get("/v1/ratings/TSLA.US?revision=999").status_code,404)
            read.assert_called_once_with("TSLA.US",999)
            enqueue.assert_not_called()
        self.assertEqual(client.get("/v1/ratings?revision=-1").status_code,422)

    def test_worker_checks_the_whole_result_even_when_publication_times_match(self):
        claimed=jobs.Claim(job=job(status="running",attempt=1),token="owner")
        original=edition().model_dump(mode="json")
        other={**original,"evidence":{"as_of":"2026-12-02T14:00:00Z"}}
        with patch.object(jobs,"progress"),patch.object(job_worker,"latest_resource",return_value={}),\
             patch.object(job_worker,'analysis_settings',return_value=SimpleNamespace(mode='deepseek')),\
             patch.object(ratings,"publish",return_value=original),\
             patch.object(job_worker,"committed_resource",return_value=(42,None,other)),\
             patch.object(jobs,"succeed") as succeed,patch.object(jobs,"fail") as fail:
            job_worker.execute(claimed)
        succeed.assert_not_called()
        self.assertEqual(fail.call_args.args[1],"source_unavailable")
