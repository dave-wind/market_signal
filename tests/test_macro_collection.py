from unittest import TestCase
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from market_signal import macro_collector as collector, macro_assessment as macro, research_controller as controller
from market_signal.api import app


class MacroCollectionTests(TestCase):
    def test_macro_assessment_refresh_does_not_depend_on_snapshot_success(self):
        stop=MagicMock()
        stop.is_set.side_effect=[False,True]
        schedule=collector.Schedule(active_interval_seconds=300,inactive_interval_seconds=300,
                                    policy_interval_seconds=600)
        with patch.object(collector.service,'calendar',return_value={}), \
                patch.object(collector,'scheduled_monitor',return_value={}), \
                patch.object(collector,'update_on_change',side_effect=RuntimeError('source fixture')), \
                patch.object(collector,'assessment') as refresh:
            collector._sample_loop(stop,schedule)
        refresh.assert_called_once_with({})

    def test_get_reads_committed_macro_without_collecting_sources(self):
        model=macro.MacroAssessment(as_of='2026-12-03T15:00:00Z',data_status='partial',indicators=[],
            conditions={},market_state=None,core_pce_3m_annualized_pct=None,gaps=[])
        with patch.object(controller,'latest_resource',return_value=model.model_dump(mode='json')) as read, \
                patch.object(macro,'assessment') as refresh:
            response=TestClient(app).get('/v1/research/macro-assessment')
        self.assertEqual(response.status_code,200)
        read.assert_called_once_with(macro.KEY,macro.MacroAssessment)
        refresh.assert_not_called()
