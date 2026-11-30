import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from Carina_B.carina_b.config import RunConfig, config_scope
from Carina_B.carina_b.llm import KimiClient, LLMClient, LLMError, create_client


SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}},
          "required": ["answer"], "additionalProperties": False}
TEST_KEY = "sk-local-test-credential-do-not-log"


def response(answer="ok"):
    envelope = {"model": "reported-model", "usage": {"total_tokens": 12},
                "choices": [{"message": {"content": json.dumps({"answer": answer})},
                             "finish_reason": "stop"}]}
    return io.BytesIO(json.dumps(envelope).encode())


def http_error(code, kind, message="temporary failure"):
    body = json.dumps({"error": {"type": kind, "message": message}}).encode()
    return HTTPError("https://example.invalid/chat/completions", code, "error", {}, io.BytesIO(body))


class LLMBackendTests(unittest.TestCase):
    def setUp(self):
        settings = config_scope(RunConfig())
        settings.__enter__()
        self.addCleanup(settings.__exit__, None, None, None)

    def invoke(self, client):
        return client.complete_json("test-stage", "sample", "Return JSON.", {"question": "test"}, schema=SCHEMA)

    def traces(self, root):
        return [json.loads(line) for path in (root / "llm_traces").glob("*.jsonl")
                for line in path.read_text().splitlines()]

    def test_same_request_calls_each_provider_again_by_default(self):
        for backend in ("deepseek", "dmx-deepseek", "kimi"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, {}, clear=True):
                root = Path(tmp)
                client = LLMClient(out_dir=root, backend=backend,
                                   key_loader=lambda: TEST_KEY, retries=0)
                self.assertFalse(client.reuse_cache)
                with patch("Carina_B.carina_b.llm.urlopen", side_effect=[
                    response("first-generation"), response("second-generation")
                ]) as opening:
                    self.assertEqual(self.invoke(client), {"answer": "first-generation"})
                    self.assertEqual(self.invoke(client), {"answer": "second-generation"})
                self.assertEqual(opening.call_count, 2)
                self.assertEqual(opening.call_args_list[0].args[0].data,
                                 opening.call_args_list[1].args[0].data)
                self.assertFalse(client.cache_dir.exists())
                traces = self.traces(root)
                self.assertEqual([trace["status"] for trace in traces], ["ok", "ok"])
                self.assertTrue(all(trace["cache"] is None for trace in traces))
                self.assertTrue(all(trace["cache_reuse"] is False for trace in traces))

    def test_default_request_ignores_existing_cache_and_reports_http_failure(self):
        for backend in ("deepseek", "dmx-deepseek", "kimi"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, {}, clear=True):
                root = Path(tmp)
                options = {"out_dir": root, "backend": backend,
                           "key_loader": lambda: TEST_KEY, "retries": 0}
                cached = LLMClient(**options, reuse_cache=True)
                with patch("Carina_B.carina_b.llm.urlopen", return_value=response("old-generation")):
                    self.invoke(cached)
                before = {path.name: path.read_bytes() for path in cached.cache_dir.iterdir()}
                fresh = LLMClient(**options)
                with patch("Carina_B.carina_b.llm.urlopen", return_value=response("new-generation")) as opening:
                    self.assertEqual(self.invoke(fresh), {"answer": "new-generation"})
                opening.assert_called_once()
                with patch("Carina_B.carina_b.llm.urlopen", side_effect=http_error(
                        401, "authentication_error")) as failed:
                    with self.assertRaisesRegex(LLMError, "401"):
                        self.invoke(fresh)
                failed.assert_called_once()
                self.assertEqual({path.name: path.read_bytes() for path in cached.cache_dir.iterdir()}, before)
                self.assertNotIn("cache-hit", [trace["status"] for trace in self.traces(root)])

    def test_deepseek_uses_bounded_thinking_json_request_by_default(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp)
            client = LLMClient(out_dir=root, key_loader=lambda: TEST_KEY, retries=0)
            with patch("Carina_B.carina_b.llm.urlopen", return_value=response()) as opening:
                self.assertEqual(self.invoke(client), {"answer": "ok"})
            request = opening.call_args[0][0]
            body = json.loads(request.data)
            self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
            self.assertEqual(body["model"], "deepseek-flash")
            self.assertEqual(body["response_format"], {"type": "json_object"})
            self.assertEqual(body["thinking"], {"type": "enabled"})
            self.assertEqual(body["max_tokens"], 32768)
            trace = self.traces(root)[-1]
            self.assertEqual(trace["backend"], "deepseek")
            self.assertEqual(trace["response_model"], "reported-model")
            self.assertEqual(trace["usage"], {"total_tokens": 12})

    def test_shared_deepseek_token_limit_override_reaches_both_backends(self):
        for backend in ("deepseek", "dmx-deepseek"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, {"DEEPSEEK_MAX_TOKENS": "65536"}, clear=True):
                root = Path(tmp)
                client = LLMClient(out_dir=root, backend=backend, key_loader=lambda: TEST_KEY, retries=0)
                with patch("Carina_B.carina_b.llm.urlopen", return_value=response()) as opening:
                    self.assertEqual(self.invoke(client), {"answer": "ok"})
                body = json.loads(opening.call_args.args[0].data)
                self.assertEqual(client.generation["max_tokens"], 65536)
                self.assertEqual(body["max_tokens"], 65536)
                self.assertEqual(body["thinking"], {"type": "enabled"})
                self.assertEqual(client.model, "deepseek-flash")
                self.assertEqual(self.traces(root)[0]["generation"]["max_tokens"], 65536)

    def test_invalid_deepseek_token_limits_fail_before_http(self):
        for backend in ("deepseek", "dmx-deepseek"):
            for limit in ("0", "-1", "not-an-integer", "1.5"):
                with self.subTest(backend=backend, limit=limit), tempfile.TemporaryDirectory() as tmp, \
                        patch.dict(os.environ, {"DEEPSEEK_MAX_TOKENS": limit}, clear=True), \
                        patch("Carina_B.carina_b.llm.urlopen") as opening:
                    with self.assertRaisesRegex(LLMError, "DEEPSEEK_MAX_TOKENS"):
                        LLMClient(out_dir=Path(tmp), backend=backend, key_loader=lambda: TEST_KEY, retries=0)
                    opening.assert_not_called()

    def test_kimi_ignores_deepseek_token_limit_even_when_invalid(self):
        for limit in ("65536", "not-an-integer"):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, {"DEEPSEEK_MAX_TOKENS": limit}, clear=True):
                root = Path(tmp)
                client = KimiClient(out_dir=root, key_loader=lambda: TEST_KEY, retries=0)
                with patch("Carina_B.carina_b.llm.urlopen", return_value=response()) as opening:
                    self.assertEqual(self.invoke(client), {"answer": "ok"})
                body = json.loads(opening.call_args.args[0].data)
                self.assertNotIn("max_tokens", body)
                self.assertNotIn("max_tokens", client.generation)
                self.assertNotIn("max_tokens", self.traces(root)[0]["generation"])

    def test_changed_token_budget_separates_cache_for_each_deepseek_backend(self):
        for backend in ("deepseek", "dmx-deepseek"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as tmp, \
                    patch.dict(os.environ, {}, clear=True):
                root = Path(tmp)
                options = {"out_dir": root, "backend": backend,
                           "key_loader": lambda: TEST_KEY, "retries": 0, "reuse_cache": True}
                default = LLMClient(**options)
                with patch.dict(os.environ, {"DEEPSEEK_MAX_TOKENS": "65536"}):
                    larger = LLMClient(**options)
                self.assertNotEqual(default.cache_identity, larger.cache_identity)
                with patch("Carina_B.carina_b.llm.urlopen", side_effect=[
                    response("default-budget"), response("larger-budget")
                ]) as opening:
                    for client, answer in ((default, "default-budget"), (larger, "larger-budget"),
                                           (default, "default-budget"), (larger, "larger-budget")):
                        self.assertEqual(self.invoke(client), {"answer": answer})
                self.assertEqual(opening.call_count, 2)
                self.assertEqual([json.loads(call.args[0].data)["max_tokens"]
                                  for call in opening.call_args_list], [32768, 65536])
                self.assertEqual(len(list(default.cache_dir.glob("*.json"))), 2)
                self.assertEqual(len(list(default.trace_dir.glob("*.jsonl"))), 2)
                traces = self.traces(root)
                self.assertEqual({trace["generation"]["max_tokens"] for trace in traces}, {32768, 65536})
                self.assertEqual(sum(trace["status"] == "cache-hit" for trace in traces), 2)

    def test_logs_distinguish_http_request_from_cached_model_response(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp)
            client = LLMClient(out_dir=root, key_loader=lambda: TEST_KEY, retries=0,
                               reuse_cache=True)
            with patch("Carina_B.carina_b.llm.urlopen", return_value=response()) as opening:
                with self.assertLogs("Carina_B.carina_b.llm", level="INFO") as requested:
                    self.assertEqual(self.invoke(client), {"answer": "ok"})
                self.assertEqual(opening.call_count, 1)
                self.assertEqual([record.getMessage() for record in requested.records], [
                    "正在请求 DeepSeek / deepseek-flash：test-stage/sample（第 1 次）",
                    "DeepSeek 响应已通过格式校验：test-stage/sample",
                ])
                with self.assertLogs("Carina_B.carina_b.llm", level="INFO") as cached:
                    self.assertEqual(self.invoke(client), {"answer": "ok"})
                self.assertEqual(opening.call_count, 1)
                self.assertEqual([record.getMessage() for record in cached.records], [
                    "复用模型响应缓存：test-stage/sample（本次未发送 API 请求）",
                ])
            self.assertEqual([trace["status"] for trace in self.traces(root)], ["ok", "cache-hit"])
            self.assertNotIn(TEST_KEY, "\n".join(requested.output + cached.output))

    def test_schema_stays_local_in_initial_and_validation_retry_requests(self):
        sentinel = "local-only-schema-description"
        schema = {**SCHEMA, "description": sentinel}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = LLMClient(out_dir=root, key_loader=lambda: TEST_KEY, retries=1)
            with patch("Carina_B.carina_b.llm.urlopen", side_effect=[
                response(42), response("corrected")
            ]) as opening, patch("Carina_B.carina_b.llm.time.sleep"):
                result = client.complete_json("test-stage", "sample", "Return JSON with an answer string.",
                                              {"question": "test"}, schema=schema)
            self.assertEqual(result, {"answer": "corrected"})
            self.assertEqual(opening.call_count, 2)
            bodies = [json.loads(call[0][0].data) for call in opening.call_args_list]
            self.assertEqual(json.loads(bodies[0]["messages"][1]["content"]),
                             {"task": {"question": "test"}})
            feedback = json.loads(bodies[1]["messages"][-1]["content"])
            self.assertEqual(set(feedback), {"validation_error"})
            self.assertIn("expected string", feedback["validation_error"])
            self.assertEqual(bodies[1]["messages"][0], bodies[0]["messages"][0])
            self.assertEqual(bodies[1]["messages"][1], bodies[0]["messages"][1])
            for body in bodies:
                serialized = json.dumps(body)
                self.assertNotIn("response_schema", serialized)
                self.assertNotIn("required_schema", serialized)
                self.assertNotIn(sentinel, serialized)
            self.assertEqual([trace["status"] for trace in self.traces(root)],
                             ["invalid-response", "ok"])

    def test_record_identifier_stays_in_local_trace_not_model_request(self):
        local_id = "local-record-identifier-only"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = LLMClient(out_dir=root, key_loader=lambda: TEST_KEY, retries=0)
            with patch("Carina_B.carina_b.llm.urlopen", return_value=response()) as opening:
                result = client.complete_json("test-stage", local_id, "Return JSON.",
                                              {"description": "Read two integers."}, schema=SCHEMA)
            self.assertEqual(result, {"answer": "ok"})
            body = opening.call_args[0][0].data.decode()
            self.assertNotIn(local_id, body)
            self.assertNotIn("sample_id", body)
            self.assertEqual(json.loads(json.loads(body)["messages"][1]["content"]),
                             {"task": {"description": "Read two integers."}})
            self.assertEqual(self.traces(root)[-1]["function_id"], local_id)

    def test_schema_type_error_without_retry_is_not_cached_as_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = LLMClient(out_dir=root, key_loader=lambda: TEST_KEY, retries=0)
            with patch("Carina_B.carina_b.llm.urlopen", return_value=response(42)) as opening:
                with self.assertRaisesRegex(LLMError, "expected string"):
                    self.invoke(client)
            self.assertEqual(opening.call_count, 1)
            self.assertFalse(list((root / "llm_cache").glob("*.json")))
            self.assertEqual([trace["status"] for trace in self.traces(root)],
                             ["invalid-response", "error"])

    def test_thinking_mode_can_be_disabled_without_reusing_enabled_cache(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp)
            options = dict(out_dir=root, key_loader=lambda: TEST_KEY, retries=0, reuse_cache=True)
            enabled = LLMClient(**options)
            kimi_enabled = KimiClient(**options)
            with patch.dict(os.environ, {"DEEPSEEK_THINKING": "disabled"}):
                disabled = LLMClient(**options)
                kimi_disabled = KimiClient(**options)
            with patch("Carina_B.carina_b.llm.urlopen", side_effect=[
                response("with-thinking"), response("without-thinking")
            ]) as opening:
                self.assertEqual(self.invoke(enabled)["answer"], "with-thinking")
                self.assertEqual(self.invoke(disabled)["answer"], "without-thinking")
                self.assertEqual(self.invoke(enabled)["answer"], "with-thinking")
                self.assertEqual(self.invoke(disabled)["answer"], "without-thinking")
                self.assertEqual(opening.call_count, 2)
                bodies = [json.loads(call[0][0].data) for call in opening.call_args_list]
            self.assertEqual([body["thinking"] for body in bodies],
                             [{"type": "enabled"}, {"type": "disabled"}])
            self.assertNotEqual(enabled.cache_identity, disabled.cache_identity)
            self.assertEqual(len(list((root / "llm_cache").glob("*.json"))), 2)
            self.assertEqual({trace["generation"]["thinking"]["type"]
                              for trace in self.traces(root)}, {"enabled", "disabled"})
            self.assertEqual(kimi_enabled.cache_identity, kimi_disabled.cache_identity)
            self.assertNotIn("thinking", kimi_enabled.generation)

    def test_kimi_preserves_original_request_and_separate_cached_answers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp)
            # Equal URL/model must still not make one provider reuse the other's answer.
            options = dict(out_dir=root, model="same-name", api_url="https://example.invalid/chat/completions",
                           key_loader=lambda: TEST_KEY, retries=0, reuse_cache=True)
            deepseek = LLMClient(**options)
            kimi = KimiClient(**options)
            with patch("Carina_B.carina_b.llm.urlopen", side_effect=[response("deepseek"), response("kimi")]) as opening:
                self.assertEqual(self.invoke(deepseek)["answer"], "deepseek")
                self.assertEqual(self.invoke(kimi)["answer"], "kimi")
                self.assertEqual(self.invoke(deepseek)["answer"], "deepseek")
                self.assertEqual(self.invoke(kimi)["answer"], "kimi")
                self.assertEqual(opening.call_count, 2)
                kimi_body = json.loads(opening.call_args_list[1][0][0].data)
            self.assertNotIn("thinking", kimi_body)
            self.assertEqual(kimi_body["temperature"], 1)
            self.assertNotEqual(deepseek.cache_identity, kimi.cache_identity)
            self.assertEqual(len(list((root / "llm_cache").glob("*.json"))), 2)
            self.assertEqual({trace["backend"] for trace in self.traces(root)}, {"deepseek", "kimi"})

    def test_factory_selects_provider_and_uses_general_timeout_over_legacy(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "CARINA_LLM_BACKEND": "kimi", "CARINA_LLM_TIMEOUT": "11",
            "CARINA_KIMI_TIMEOUT": "33", "CARINA_LLM_RETRIES": "0",
        }, clear=True):
            client = create_client(out_dir=Path(tmp))
            self.assertEqual(client.backend, "kimi")
            self.assertEqual(client.timeout, 11)
            self.assertEqual(client.retries, 0)
            os.environ["CARINA_LLM_BACKEND"] = "deepseek"
            self.assertEqual(create_client(out_dir=Path(tmp)).backend, "deepseek")

    def test_auth_and_balance_failures_stop_without_retry_and_redact_key(self):
        for code, kind in ((401, "authentication_error"), (402, "insufficient_balance"),
                           (429, "exceeded_current_quota_error")):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                client = LLMClient(out_dir=root, key_loader=lambda: TEST_KEY, retries=2)
                error = http_error(code, kind, "credential " + TEST_KEY + " has insufficient balance")
                with patch("Carina_B.carina_b.llm.urlopen", side_effect=error) as opening, \
                        patch("Carina_B.carina_b.llm.time.sleep") as sleeping:
                    with self.assertRaises(LLMError) as raised:
                        self.invoke(client)
                self.assertEqual(opening.call_count, 1)
                sleeping.assert_not_called()
                self.assertNotIn(TEST_KEY, str(raised.exception))
                for path in root.rglob("*"):
                    if path.is_file():
                        self.assertNotIn(TEST_KEY, path.read_text())
                self.assertFalse(list((root / "llm_cache").glob("*.json")))

    def test_overload_retries_then_keeps_only_sanitized_response_and_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = LLMClient(out_dir=root, key_loader=lambda: TEST_KEY, retries=1)
            with patch("Carina_B.carina_b.llm.urlopen", side_effect=[
                http_error(429, "engine_overloaded_error"), response(TEST_KEY)
            ]) as opening, patch("Carina_B.carina_b.llm.time.sleep"):
                self.assertEqual(self.invoke(client), {"answer": "[REDACTED]"})
                self.assertEqual(opening.call_count, 2)
            for path in root.rglob("*"):
                if path.is_file():
                    self.assertNotIn(TEST_KEY, path.read_text())
            self.assertEqual(self.traces(root)[-1]["attempt"], 2)


if __name__ == "__main__":
    unittest.main()
