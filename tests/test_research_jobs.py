from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from pydantic import ValidationError

from market_signal.api import app
from market_signal import research_jobs as jobs, job_worker, ratings
from market_signal.resource_store import ResourceUnavailable
from market_signal.analysis_control import Settings


def job(**changes):
    stamp='2026-12-02T15:00:00Z'
    values=dict(id='a'*32,scope='stock',symbol='TSLA.US',slot='query',request_day='2026-12-02',
        model_version=ratings.VERSION,status='queued',stage='queued',progress=0,message='已排队',
        attempt=0,max_attempts=3,created_at=stamp,updated_at=stamp,started_at=None,finished_at=None,
        next_attempt_at=stamp,result_key=None,result_revision=None,error_code=None,error_message=None,retry_of=None)
    values.update(changes)
    return jobs.Job.model_validate(values)


class ResearchJobTests(TestCase):
    def setUp(self):
        mode=patch.object(job_worker,'analysis_settings',return_value=Settings(mode='deepseek'))
        mode.start();self.addCleanup(mode.stop)
        dispatch=patch('market_signal.manual_analysis.request_dispatch')
        dispatch.start();self.addCleanup(dispatch.stop)

    def test_submit_returns_accepted_without_executing_research(self):
        client=TestClient(app)
        with patch.object(jobs,'enqueue',return_value=job()) as enqueue,patch.object(ratings,'publish') as publish:
            response=client.post('/v1/ratings/US.TSLA')
            self.assertEqual(response.status_code,202)
            self.assertEqual(response.json()['status'],'queued')
            enqueue.assert_called_once_with('TSLA.US')
            publish.assert_not_called()
        with patch.object(jobs,'enqueue',return_value=job(scope='market',symbol='US_MARKET')) as enqueue:
            self.assertEqual(client.post('/v1/ratings').status_code,202)
            enqueue.assert_called_once_with()

    def test_job_reads_results_and_retry_are_explicit_endpoints(self):
        client=TestClient(app)
        with patch.object(jobs,'get_job',return_value=job()):
            self.assertEqual(client.get('/v1/analysis-jobs/'+'a'*32).json()['symbol'],'TSLA.US')
        with patch.object(jobs,'get_job',side_effect=LookupError):
            self.assertEqual(client.get('/v1/analysis-jobs/'+'b'*32).status_code,404)
        with patch.object(jobs,'result',side_effect=jobs.JobNotReady('等待完成')):
            self.assertEqual(client.get('/v1/analysis-jobs/'+'a'*32+'/result').status_code,409)
        with patch.object(jobs,'retry',return_value=job()) as retry:
            self.assertEqual(client.post('/v1/analysis-jobs/'+'a'*32+'/retry').status_code,202)
            retry.assert_called_once_with('a'*32)
        self.assertEqual(client.get('/v1/analysis-jobs/invalid-id').status_code,422)

    def test_success_requires_a_committed_result_pointer(self):
        with self.assertRaises(ValidationError):job(status='succeeded',progress=100)
        self.assertEqual(job(status='succeeded',progress=100,result_key='rating/example',result_revision=1).progress,100)
        with self.assertRaises(ValidationError):jobs.JobSettings(heartbeat_seconds=15,lease_seconds=15)

    def test_lost_lease_stops_before_paid_research(self):
        claimed=jobs.Claim(job=job(status='running',attempt=1),token='owner')
        with patch.object(jobs,'progress',side_effect=jobs.JobLeaseLost),patch.object(ratings,'publish') as publish,patch.object(jobs,'fail') as fail:
            job_worker.execute(claimed)
        publish.assert_not_called();fail.assert_not_called()

    def test_worker_pins_the_exact_committed_revision(self):
        claimed=jobs.Claim(job=job(status='running',attempt=1),token='owner')
        book={'published_at':'2026-12-02T15:01:00Z'}
        with patch.object(jobs,'progress'),patch.object(job_worker,'latest_resource',return_value={}),\
             patch.object(ratings,'publish',return_value=book) as publish,\
             patch.object(job_worker,'committed_resource',return_value=(123,datetime.now(timezone.utc),book)),\
             patch.object(job_worker.rating_history,'archive_revision') as archive,\
             patch.object(jobs,'succeed') as succeed:
            job_worker.execute(claimed)
        self.assertEqual(publish.call_args.args[2],'TSLA.US')
        self.assertTrue(callable(publish.call_args.kwargs['progress']))
        self.assertEqual(publish.call_args.kwargs['request_id'],claimed.job.id)
        succeed.assert_called_once_with(claimed,ratings.PREFIX+'stock/TSLA.US/request/'+claimed.job.id+'/query',123)
        archive.assert_called_once_with(123)

    def test_validation_errors_never_expose_configuration_values(self):
        try:jobs.JobSettings(max_workers='PRIVATE_CONFIG_VALUE')
        except ValidationError as exc:code,message,retryable=job_worker.failure(exc)
        self.assertEqual(code,'validation_error');self.assertNotIn('PRIVATE_CONFIG_VALUE',message);self.assertFalse(retryable)
        self.assertTrue(job_worker.failure(ResourceUnavailable('DeepSeek 网络连接失败。'))[2])
        self.assertFalse(job_worker.failure(ResourceUnavailable('模型引用了未知指标。'))[2])

    def test_deadline_terminates_the_process_and_records_failure(self):
        process=Mock()
        claimed=jobs.Claim(job=job(status='running',attempt=1),token='owner')
        config=jobs.JobSettings(timeout_seconds=60)
        with patch.object(job_worker,'terminate') as terminate,patch.object(jobs,'fail') as fail:
            self.assertTrue(job_worker.reap(process,claimed,0,61,config))
        terminate.assert_called_once_with(process)
        self.assertEqual(fail.call_args.args[1],'deadline_exceeded')

    def test_changed_model_version_cannot_run_under_an_old_job_label(self):
        claimed=jobs.Claim(job=job(status='running',attempt=1,model_version='us-ratings/old'),token='owner')
        with patch.object(jobs,'fail') as fail,patch.object(ratings,'publish') as publish:
            job_worker.execute(claimed)
        publish.assert_not_called();self.assertEqual(fail.call_args.args[1],'model_version_changed')
