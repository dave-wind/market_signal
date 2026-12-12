from unittest import TestCase
from unittest.mock import Mock, patch

import httpx

from market_signal.macro_commentary import Agent, chat_json
from market_signal.resource_store import ResourceUnavailable
from market_signal.analysis_control import Settings


class ModelTransportTests(TestCase):
    def setUp(self):
        mode=patch('market_signal.analysis_control.settings',return_value=Settings(mode='deepseek'))
        mode.start();self.addCleanup(mode.stop)

    def agent(self):
        return Agent(model="deepseek-flash",api_key="test-only",base_url="https://api.deepseek.com")

    def response(self,status=200):
        result=Mock(status_code=status)
        result.json.return_value={"model":"deepseek-flash","choices":[{"finish_reason":"stop","message":{"content":"{}"}}]}
        return result

    def test_one_transport_retry_discards_truncated_response(self):
        with (patch("market_signal.macro_commentary.httpx.post",
                    side_effect=[httpx.RemoteProtocolError("truncated"),self.response()]) as post,
              patch("market_signal.macro_commentary.sleep")):
            self.assertEqual(chat_json(self.agent(),"rules","{}",100),("deepseek-flash","{}"))
            self.assertEqual(post.call_count,2)

    def test_failed_retry_becomes_data_unavailable(self):
        with (patch("market_signal.macro_commentary.httpx.post",side_effect=httpx.ReadTimeout("timeout")),
              patch("market_signal.macro_commentary.sleep")):
            with self.assertRaisesRegex(ResourceUnavailable,"ReadTimeout"):
                chat_json(self.agent(),"rules","{}",100)

    def test_authentication_failure_does_not_trigger_retry(self):
        with patch("market_signal.macro_commentary.httpx.post",return_value=self.response(401)) as post:
            with self.assertRaisesRegex(ResourceUnavailable,"401"):
                chat_json(self.agent(),"rules","{}",100)
            self.assertEqual(post.call_count,1)
