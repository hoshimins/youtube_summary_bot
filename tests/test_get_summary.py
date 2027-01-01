import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from openai import OpenAI

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from utils import get_summary  # noqa: E402


def _completion_body(content):
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "grok-test",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
    }


class SummaryRetryTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.env = {"SUMMARY_PROVIDER": "openai", "OPENAI_API_KEY": "test-openai"}

    def run_summary(self, *responses, wait="2", code=None):
        def send(request, **kwargs):
            self.requests.append(request)
            result = responses[len(self.requests) - 1]
            if result == "timeout":
                raise httpx.ReadTimeout("private response", request=request)
            if result == 200:
                return httpx.Response(200, json=_completion_body("要約結果"), request=request)
            return httpx.Response(result, request=request, headers={"retry-after": wait},
                                  json={"error": {"message": "private response", "code": code}})

        with patch.dict(os.environ, self.env, clear=True), patch.object(
            httpx.Client, "send", side_effect=send
        ), patch("time.sleep") as sleep:
            self.sleep = sleep
            return get_summary.get_summary("字幕テキスト")

    def models(self):
        return [json.loads(r.content)["model"] for r in self.requests]

    def test_rate_limit_uses_smaller_model_and_respects_retry_after(self):
        self.assertEqual(self.run_summary(429, 200), "要約結果")
        self.assertEqual(self.models(), ["gpt-4o", "gpt-4o-mini"])
        self.sleep.assert_called_once_with(2)
        self.assertTrue(all(r.url.host == "api.openai.com" for r in self.requests))

    def test_rate_limit_budget_includes_sdk_and_fallback(self):
        with self.assertRaisesRegex(RuntimeError, "429"):
            self.run_summary(429, 429, 429)
        self.assertEqual(self.models(), ["gpt-4o", "gpt-4o-mini", "gpt-4o-mini"])
        self.assertEqual(self.sleep.call_count, 2)

    def test_timeout_does_not_repeat_an_ambiguous_request(self):
        with self.assertRaisesRegex(RuntimeError, "タイムアウト"):
            self.run_summary("timeout", "timeout", "timeout")
        self.assertEqual(len(self.requests), 1)
        self.sleep.assert_not_called()

    def test_auth_error_is_safe_for_notifications(self):
        with self.assertRaisesRegex(RuntimeError, "401") as error:
            self.run_summary(401)
        self.assertNotIn("private response", str(error.exception))
        self.assertEqual(len(self.requests), 1)

    def test_long_wait_is_deferred(self):
        with self.assertRaisesRegex(RuntimeError, "429"):
            self.run_summary(429, wait="120")
        self.assertEqual(len(self.requests), 1)
        self.sleep.assert_not_called()

    def test_exhausted_quota_is_not_transient(self):
        with self.assertRaisesRegex(RuntimeError, "429"):
            self.run_summary(429, code="insufficient_quota")
        self.assertEqual(len(self.requests), 1)
        self.sleep.assert_not_called()

    def test_lmstudio_stays_local(self):
        self.env.update(SUMMARY_PROVIDER="LMStudio", LM_STUDIO_MODEL="custom")
        self.assertEqual(self.run_summary(200), "要約結果")
        self.assertEqual(self.requests[0].url.host, "localhost")
        self.assertEqual(self.models(), ["custom"])

    def test_deftrouter_keeps_both_attempts_on_its_own_endpoint(self):
        self.env.update(SUMMARY_PROVIDER="deftrouter", DEFTROUTER_API_KEY="other")
        self.assertEqual(self.run_summary(429, 200), "要約結果")
        self.assertEqual(self.models(), ["openai-gpt-5-4-mini", "openai-gpt-5-4-nano"])
        for request in self.requests:
            self.assertEqual(str(request.url), "https://api.deftrouter.com/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer other")
            self.assertIn("字幕テキスト", json.loads(request.content)["messages"][0]["content"])

    def test_deftrouter_requires_separate_key(self):
        self.env["SUMMARY_PROVIDER"] = "deftrouter"
        with self.assertRaisesRegex(RuntimeError, "DEFTROUTER_API_KEY"):
            self.run_summary(200)
        self.assertFalse(self.requests)

    def test_custom_model_does_not_silently_switch(self):
        self.env.update(SUMMARY_PROVIDER="deftrouter", DEFTROUTER_API_KEY="other",
                        DEFTROUTER_MODEL="custom")
        with self.assertRaisesRegex(RuntimeError, "429"):
            self.run_summary(429, 429, 429)
        self.assertEqual(self.models(), ["custom"] * 3)


class GrokProviderTests(unittest.TestCase):
    """xAI API への HTTP 通信を httpx.MockTransport で差し替えて検証する"""

    def setUp(self):
        self.requests = []
        self.handler = lambda request: httpx.Response(200, json=_completion_body("要約結果"))

    def _run(self, env):
        def transport_handler(request):
            self.requests.append(request)
            return self.handler(request)

        def client_factory(**kwargs):
            return OpenAI(
                **kwargs,
                max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(transport_handler)),
            )

        base_env = {"SUMMARY_PROVIDER": "grok", "XAI_API_KEY": "xai-test-key"}
        base_env.update(env)
        unset_keys = [key for key, value in base_env.items() if value is None]
        set_env = {key: value for key, value in base_env.items() if value is not None}
        with patch.dict(os.environ, set_env), patch.object(
            get_summary, "OpenAI", side_effect=client_factory
        ):
            for key in unset_keys:
                os.environ.pop(key, None)
            return get_summary.get_summary("字幕テキスト")

    def test_calls_xai_chat_completions_with_default_model(self):
        result = self._run({"GROK_MODEL": ""})

        self.assertEqual(result, "要約結果")
        self.assertEqual(len(self.requests), 1)
        request = self.requests[0]
        self.assertEqual(str(request.url), "https://api.x.ai/v1/chat/completions")
        self.assertEqual(request.headers["authorization"], "Bearer xai-test-key")
        payload = json.loads(request.content)
        self.assertEqual(payload["model"], get_summary.DEFAULT_GROK_MODEL)
        self.assertIn("字幕テキスト", payload["messages"][0]["content"])

    def test_uses_grok_model_env(self):
        self._run({"GROK_MODEL": "grok-custom"})

        payload = json.loads(self.requests[0].content)
        self.assertEqual(payload["model"], "grok-custom")

    def test_missing_api_key_raises_without_request(self):
        with self.assertRaisesRegex(RuntimeError, "XAI_API_KEY"):
            self._run({"XAI_API_KEY": None})
        self.assertEqual(self.requests, [])

    def test_http_error_raises_runtime_error(self):
        self.handler = lambda request: httpx.Response(500, json={"error": "boom"})

        with self.assertRaisesRegex(RuntimeError, "Grok 要約に失敗しました"):
            self._run({})

    def test_timeout_raises_runtime_error(self):
        def raise_timeout(request):
            raise httpx.ReadTimeout("timed out", request=request)

        self.handler = raise_timeout

        with self.assertRaisesRegex(RuntimeError, "Grok 要約に失敗しました"):
            self._run({"GROK_TIMEOUT": "5"})

    def test_empty_response_raises_runtime_error(self):
        self.handler = lambda request: httpx.Response(200, json=_completion_body(""))

        with self.assertRaisesRegex(RuntimeError, "空"):
            self._run({})


class ProviderSelectionTests(unittest.TestCase):
    def test_unknown_provider_lists_grok(self):
        with patch.dict(os.environ, {"SUMMARY_PROVIDER": "unknown"}):
            with self.assertRaisesRegex(ValueError, "grok"):
                get_summary.get_summary("字幕")


if __name__ == "__main__":
    unittest.main()
