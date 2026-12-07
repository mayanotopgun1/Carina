"""DMX routing is exercised with fake credentials and mocked HTTP only."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch
from urllib.error import HTTPError

from Carina_B.carina_b import llm
from Carina_B.carina_b.config import RunConfig, config_scope


SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}},
          "required": ["answer"], "additionalProperties": False}
DMX_KEY = "sk-fake-dmx-credential-do-not-log"
DIRECT_KEY = "sk-fake-direct-deepseek-credential"
DMX_URL = "https://www.dmxapi.cn/v1/chat/completions"
DMX_REQUEST_MODEL = "deepseek-v4.1-flash-1017"


def response(answer="ok", value=None):
    content = {"answer": answer} if value is None else value
    envelope = {
        "id": "chatcmpl-fake", "object": "chat.completion",
        "model": "dmx-reported-deepseek-model",
        "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
        "choices": [{"index": 0, "message": {"role": "assistant",
                     "reasoning_content": "A provider reasoning field.",
                     "content": json.dumps(content)}, "finish_reason": "stop"}],
    }
    return io.BytesIO(json.dumps(envelope).encode("utf-8"))


def http_error(code, message):
    body = json.dumps({"error": {"type": "invalid_request_error", "message": message}})
    return HTTPError(DMX_URL, code, "error", {}, io.BytesIO(body.encode("utf-8")))


class DMXBackendTests(unittest.TestCase):
    def setUp(self):
        settings = config_scope(RunConfig())
        settings.__enter__()
        self.addCleanup(settings.__exit__, None, None, None)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.key_file = self.root / "fake-api.env"
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        key_file_patch = patch.object(llm, "KEY_FILE", self.key_file)
        key_file_patch.start()
        self.addCleanup(key_file_patch.stop)
        network = patch.object(llm, "urlopen", side_effect=AssertionError("Unexpected HTTP request"))
        self.opening = network.start()
        self.addCleanup(network.stop)

    def client(self, **kwargs):
        options = {"out_dir": self.root / "out", "backend": "dmx-deepseek",
                   "key_loader": lambda: DMX_KEY, "retries": 0, "reuse_cache": True}
        options.update(kwargs)
        return llm.LLMClient(**options)

    def invoke(self, client):
        return client.complete_json("test-stage", "sample", "Return JSON.",
                                    {"question": "test"}, schema=SCHEMA)

    def traces(self):
        return [json.loads(line) for path in (self.root / "out" / "llm_traces").glob("*.jsonl")
                for line in path.read_text(encoding="utf-8").splitlines()]

    def test_default_request_uses_dmx_url_key_and_deepseek_generation(self):
        os.environ.update({"DMX_API_KEY": DMX_KEY, "DEEPSEEK_API_KEY": DIRECT_KEY})
        client = llm.LLMClient(out_dir=self.root / "out", backend="dmx-deepseek", retries=0)
        direct = self.client(backend="deepseek")
        self.opening.side_effect = [response()]
        with self.assertLogs(llm.__name__, level="INFO") as logs:
            self.assertEqual(self.invoke(client), {"answer": "ok"})
        request = self.opening.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual(request.full_url, DMX_URL)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer " + DMX_KEY)
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(client.model, "deepseek-flash")
        self.assertEqual(client.request_model, DMX_REQUEST_MODEL)
        self.assertEqual(body["model"], DMX_REQUEST_MODEL)
        self.assertEqual(client.label, "DMX DeepSeek")
        self.assertEqual(client.generation, {**direct.generation, "enable_thinking": True})
        self.assertNotIn("enable_thinking", direct.generation)
        self.assertEqual(client.generation, {
            "temperature": 1, "max_tokens": 32768, "thinking": {"type": "enabled"},
            "reasoning_effort": "high",
            "enable_thinking": True, "response_format": {"type": "json_object"},
        })
        self.assertEqual(body["thinking"], {"type": "enabled"})
        self.assertIs(body["enable_thinking"], True)
        self.assertEqual(body["messages"][0], {"role": "system", "content": "Return JSON."})
        self.assertEqual(json.loads(body["messages"][1]["content"]), {"task": {"question": "test"}})
        self.assertEqual(self.opening.call_args.kwargs["timeout"], client.timeout)
        trace = self.traces()[0]
        self.assertEqual(trace["backend"], "dmx-deepseek")
        self.assertEqual(trace["api_url"], DMX_URL)
        self.assertEqual(trace["model"], "deepseek-flash")
        self.assertEqual(trace["request_model"], DMX_REQUEST_MODEL)
        self.assertEqual(trace["response_model"], "dmx-reported-deepseek-model")
        self.assertEqual(trace["usage"]["total_tokens"], 12)
        self.assertIn("DMX DeepSeek", "\n".join(logs.output))
        self.assertIn("deepseek-flash", "\n".join(logs.output))
        self.assertIn(DMX_REQUEST_MODEL, "\n".join(logs.output))
        self.assertNotIn(DMX_KEY, "\n".join(logs.output))
        self.assertNotIn(DIRECT_KEY, request.data.decode("utf-8"))

    def test_factory_shares_model_configuration_and_keeps_urls_provider_specific(self):
        os.environ.update({
            "CARINA_LLM_BACKEND": "dmx-deepseek", "CARINA_LLM_TIMEOUT": "17",
            "CARINA_LLM_RETRIES": "2", "DEEPSEEK_MODEL": "shared-deepseek-model",
            "DEEPSEEK_API_URL": "https://direct.invalid/chat/completions",
        })
        client = llm.create_client(out_dir=self.root / "out")
        self.assertEqual(client.backend, "dmx-deepseek")
        self.assertEqual(client.model, "shared-deepseek-model")
        self.assertEqual(client.api_url, DMX_URL)
        self.assertEqual(client.timeout, 17)
        self.assertEqual(client.retries, 2)
        os.environ.update({"DMX_DEEPSEEK_MODEL": "dmx-model-override",
                           "DMX_API_URL": "https://dmx.invalid/v1/chat/completions"})
        routed = llm.create_client(out_dir=self.root / "out")
        self.assertEqual(routed.model, "shared-deepseek-model")
        self.assertEqual(routed.api_url, "https://dmx.invalid/v1/chat/completions")
        direct = self.client(backend="deepseek")
        self.assertEqual(direct.model, "shared-deepseek-model")
        self.assertEqual(routed.model, direct.model)
        self.assertEqual(direct.api_url, "https://direct.invalid/chat/completions")
        explicit = llm.create_client(out_dir=self.root / "out", model="explicit-model",
                                     api_url="https://explicit.invalid/chat/completions")
        self.assertEqual(explicit.model, "explicit-model")
        self.assertEqual(explicit.api_url, "https://explicit.invalid/chat/completions")
        self.opening.assert_not_called()

    def test_same_model_url_and_generation_do_not_share_cache_across_backends(self):
        options = {"model": "same-model", "api_url": "https://same.invalid/chat/completions"}
        direct = self.client(backend="deepseek", **options)
        routed = self.client(**options)
        # Align generation to also exercise otherwise equal provider settings.
        direct.generation = dict(routed.generation)
        self.assertEqual(direct.generation, routed.generation)
        self.opening.side_effect = [response("direct"), response("dmx")]
        for client, answer in ((direct, "direct"), (routed, "dmx"),
                               (direct, "direct"), (routed, "dmx")):
            self.assertEqual(self.invoke(client), {"answer": answer})
        self.assertEqual(self.opening.call_count, 2)
        self.assertNotEqual(direct.cache_identity, routed.cache_identity)
        self.assertEqual(len(list(routed.cache_dir.glob("*.json"))), 2)
        trace_files = list(routed.trace_dir.glob("*.jsonl"))
        self.assertEqual(len(trace_files), 2)
        for path in trace_files:
            traces = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len({trace["backend"] for trace in traces}), 1)
            self.assertEqual([trace["status"] for trace in traces], ["ok", "cache-hit"])
        self.assertEqual({trace["backend"] for trace in self.traces()}, {"deepseek", "dmx-deepseek"})

    def test_wire_model_alias_applies_only_to_dmx_canonical_flash(self):
        cases = (
            ("dmx-deepseek", "deepseek-flash", DMX_REQUEST_MODEL),
            ("deepseek", "deepseek-flash", "deepseek-flash"),
            ("kimi", "deepseek-flash", "deepseek-flash"),
            ("dmx-deepseek", DMX_REQUEST_MODEL, DMX_REQUEST_MODEL),
            ("deepseek", DMX_REQUEST_MODEL, DMX_REQUEST_MODEL),
            ("dmx-deepseek", "another-explicit-version", "another-explicit-version"),
        )
        self.opening.side_effect = [response(str(index)) for index in range(len(cases))]
        for index, (backend, model, request_model) in enumerate(cases):
            with self.subTest(backend=backend, model=model):
                client = self.client(backend=backend, model=model)
                self.assertEqual(client.model, model)
                self.assertEqual(client.request_model, request_model)
                self.assertEqual(self.invoke(client), {"answer": str(index)})
                body = json.loads(self.opening.call_args.args[0].data)
                self.assertEqual(body["model"], request_model)
                if backend == "dmx-deepseek":
                    self.assertEqual(client.cache_identity["request_model"], request_model)
                else:
                    self.assertNotIn("request_model", client.cache_identity)
        self.assertEqual(self.opening.call_count, len(cases))

    def test_changed_dmx_wire_alias_cannot_reuse_previous_alias_response(self):
        client = self.client()
        aliases = (DMX_REQUEST_MODEL, "deepseek-v4.1-flash-test-future")
        self.opening.side_effect = [response("first-alias"), response("second-alias")]
        for alias, answer in zip(aliases, ("first-alias", "second-alias")):
            with patch.object(llm.LLMClient, "request_model", new_callable=PropertyMock,
                              return_value=alias):
                self.assertEqual(client.model, "deepseek-flash")
                self.assertEqual(self.invoke(client), {"answer": answer})
                self.assertEqual(self.invoke(client), {"answer": answer})
        self.assertEqual(self.opening.call_count, 2)
        self.assertEqual([json.loads(call.args[0].data)["model"]
                          for call in self.opening.call_args_list], list(aliases))
        self.assertEqual(len(list(client.cache_dir.glob("*.json"))), 2)
        self.assertEqual(len(list(client.trace_dir.glob("*.jsonl"))), 2)
        traces = self.traces()
        self.assertEqual({trace["request_model"] for trace in traces}, set(aliases))
        self.assertEqual({trace["model"] for trace in traces}, {"deepseek-flash"})
        self.assertEqual(sum(trace["status"] == "cache-hit" for trace in traces), 2)

    def test_url_model_and_thinking_each_separate_dmx_cache_and_trace(self):
        clients = [self.client(), self.client(api_url="https://alternate.invalid/chat/completions"),
                   self.client(model="alternate-model")]
        os.environ["DEEPSEEK_THINKING"] = "disabled"
        clients.append(self.client())
        self.opening.side_effect = [response(str(index)) for index in range(len(clients))]
        for index, client in enumerate(clients):
            self.assertEqual(self.invoke(client), {"answer": str(index)})
            self.assertEqual(self.invoke(client), {"answer": str(index)})
        self.assertEqual(self.opening.call_count, 4)
        self.assertEqual(len(list(clients[0].cache_dir.glob("*.json"))), 4)
        self.assertEqual(len(list(clients[0].trace_dir.glob("*.jsonl"))), 4)
        actual = {(trace["api_url"], trace["model"], trace["generation"]["thinking"]["type"])
                  for trace in self.traces()}
        expected = {(client.api_url, client.model, client.generation["thinking"]["type"])
                    for client in clients}
        self.assertEqual(actual, expected)
        self.assertEqual({trace["backend"] for trace in self.traces()}, {"dmx-deepseek"})
        for trace in self.traces():
            self.assertIs(trace["generation"]["enable_thinking"],
                          trace["generation"]["thinking"]["type"] == "enabled")

    def test_key_loader_prefers_environment_without_reading_file_or_mutating_environment(self):
        os.environ.update({"DMX_API_KEY": DMX_KEY, "DEEPSEEK_API_KEY": DIRECT_KEY})
        before = dict(os.environ)
        with patch.object(llm, "KEY_FILE") as key_file:
            key_file.read_text.side_effect = AssertionError("Environment key must take precedence")
            self.assertEqual(llm.load_dmx_key(), DMX_KEY)
            key_file.read_text.assert_not_called()
        self.assertEqual(dict(os.environ), before)

    def test_key_loader_reads_only_dmx_entry_from_fake_env_file(self):
        for quote in ("", "'", '"'):
            with self.subTest(quote=quote):
                self.key_file.write_text(
                    "# local fake credentials\nDEEPSEEK_API_KEY=" + DIRECT_KEY + "\n"
                    "DMX_API_KEY = " + quote + DMX_KEY + quote + "\n", encoding="utf-8")
                self.assertEqual(llm.load_dmx_key(), DMX_KEY)
                self.assertNotIn("DMX_API_KEY", os.environ)
                self.opening.assert_not_called()

    def test_missing_dmx_key_never_uses_direct_key_or_sends_http(self):
        os.environ["DEEPSEEK_API_KEY"] = DIRECT_KEY
        for file_exists in (False, True):
            with self.subTest(file_exists=file_exists):
                if file_exists:
                    self.key_file.write_text("DEEPSEEK_API_KEY=" + DIRECT_KEY + "\n", encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "DMX_API_KEY") as loader_error:
                    llm.load_dmx_key()
                client = llm.LLMClient(out_dir=self.root / "out", backend="dmx-deepseek", retries=2)
                with self.assertRaisesRegex(llm.LLMError, "DMX_API_KEY") as client_error:
                    self.invoke(client)
                self.assertNotIn(DIRECT_KEY, str(loader_error.exception))
                self.assertNotIn(DIRECT_KEY, str(client_error.exception))
                self.opening.assert_not_called()
                self.assertFalse(list(client.cache_dir.glob("*.json")))

    def test_wrong_dmx_key_is_redacted_from_errors_logs_and_artifacts(self):
        client = self.client(retries=2)
        self.opening.side_effect = [http_error(401, "Invalid API key: " + DMX_KEY)]
        with patch.object(llm.time, "sleep") as sleeping, \
                self.assertLogs(llm.__name__, level="INFO") as logs:
            with self.assertRaises(llm.LLMError) as error:
                self.invoke(client)
        self.assertEqual(self.opening.call_count, 1)
        sleeping.assert_not_called()
        self.assertIn("DMX DeepSeek", str(error.exception))
        self.assertIn("401", str(error.exception))
        self.assertNotIn(DMX_KEY, str(error.exception))
        self.assertNotIn(DMX_KEY, "\n".join(logs.output))
        for path in (self.root / "out").rglob("*"):
            if path.is_file():
                self.assertNotIn(DMX_KEY, path.read_text(encoding="utf-8"))
        self.assertEqual(self.traces()[0]["backend"], "dmx-deepseek")
        self.assertFalse(list(client.cache_dir.glob("*.json")))

    def test_dmx_key_fields_and_echoed_credential_are_redacted_in_success(self):
        other_secret = "sk-fake-other-dmx-key"
        client = self.client()
        self.opening.side_effect = [response(value={"answer": DMX_KEY,
            "DMX_API_KEY": other_secret, "nested": {"dmx_api_key": other_secret}})]
        result = client.complete_json("test-stage", "sample", "Return JSON.", {"question": "test"})
        self.assertEqual(result, {"answer": "[REDACTED]", "DMX_API_KEY": "[REDACTED]",
                                  "nested": {"dmx_api_key": "[REDACTED]"}})
        for path in (self.root / "out").rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                self.assertNotIn(DMX_KEY, text)
        cached = list(client.cache_dir.glob("*.json"))
        self.assertEqual(len(cached), 1)
        self.assertEqual(json.loads(cached[0].read_text(encoding="utf-8")), result)

    def test_thinking_rejection_does_not_fall_back_to_another_request_mode(self):
        client = self.client(retries=2)
        self.opening.side_effect = [http_error(400, "Unsupported thinking parameter")]
        with patch.object(llm.time, "sleep") as sleeping:
            with self.assertRaisesRegex(llm.LLMError, "400"):
                self.invoke(client)
        self.assertEqual(self.opening.call_count, 1)
        sleeping.assert_not_called()
        body = json.loads(self.opening.call_args.args[0].data)
        self.assertEqual(body["thinking"], {"type": "enabled"})
        self.assertIs(body["enable_thinking"], True)
        self.assertEqual(client.generation["thinking"], {"type": "enabled"})
        self.assertIs(client.generation["enable_thinking"], True)
        self.assertFalse(list(client.cache_dir.glob("*.json")))

    def test_transient_retry_keeps_dmx_routing_and_explicit_thinking_setting(self):
        os.environ["DEEPSEEK_THINKING"] = "disabled"
        client = self.client(retries=1)
        self.opening.side_effect = [http_error(503, "Temporary overload"), response("retried")]
        with patch.object(llm.time, "sleep"):
            self.assertEqual(self.invoke(client), {"answer": "retried"})
        self.assertEqual(self.opening.call_count, 2)
        for call in self.opening.call_args_list:
            request = call.args[0]
            body = json.loads(request.data)
            self.assertEqual(request.full_url, DMX_URL)
            self.assertEqual(request.get_header("Authorization"), "Bearer " + DMX_KEY)
            self.assertEqual(body["thinking"], {"type": "disabled"})
            self.assertIs(body["enable_thinking"], False)
            self.assertEqual(body["max_tokens"], 32768)
        self.assertEqual(self.traces()[-1]["attempt"], 2)

    def test_stage_models_routes_selected_stages_to_generic_dmx_without_thinking_fields(self):
        cfg = RunConfig(
            backend="dmx-deepseek",
            deepseek_model="deepseek-flash",
            thinking="disabled",
            stage_thinking=False,
            max_tokens=8192,
            stage_models=(
                ("agent2", "claude-sonnet-4-6"),
                ("agent3", "claude-sonnet-4-6"),
                ("agent3-syntax-fix", "gpt-4.1-mini"),
                ("agent7", "claude-sonnet-4-6"),
            ),
        )
        with config_scope(cfg):
            client = self.client()
            self.opening.side_effect = [
                response("req"),
                response("spec"),
                response("syntax"),
                response("ex1"),
                response("refine"),
            ]
            self.assertEqual(client.complete_json("agent1-req-round1", "f", "s", {"q": 1}, schema=SCHEMA), {"answer": "req"})
            self.assertEqual(client.complete_json("agent2-spec-round2", "f", "s", {"q": 2}, schema=SCHEMA), {"answer": "spec"})
            self.assertEqual(client.complete_json("agent3-syntax-fix", "f", "s", {"q": 3}, schema=SCHEMA), {"answer": "syntax"})
            self.assertEqual(client.complete_json("agent3-repair-EX1", "f", "s", {"q": 4}, schema=SCHEMA), {"answer": "ex1"})
            self.assertEqual(client.complete_json("agent7-tighten", "f", "s", {"q": 5}, schema=SCHEMA), {"answer": "refine"})

        bodies = [json.loads(call.args[0].data) for call in self.opening.call_args_list]
        self.assertEqual([b["model"] for b in bodies], [
            DMX_REQUEST_MODEL, "claude-sonnet-4-6", "gpt-4.1-mini", "claude-sonnet-4-6", "claude-sonnet-4-6",
        ])
        # DeepSeek stage has thinking disabled explicitly
        self.assertEqual(bodies[0]["thinking"], {"type": "disabled"})
        self.assertIs(bodies[0]["enable_thinking"], False)
        # Generic DMX stages (Claude / GPT) must not send DeepSeek-only thinking fields
        for body in bodies[1:]:
            self.assertNotIn("thinking", body)
            self.assertNotIn("enable_thinking", body)
            self.assertNotIn("reasoning_effort", body)
            self.assertEqual(body["max_tokens"], 8192)
            self.assertEqual(body["response_format"], {"type": "json_object"})

    def test_extract_json_prefers_fenced_block_when_prose_contains_braces(self):
        raw = '分析：`{{n}}` 绑定到 `n`。\n\n```json\n{"bindings": [{"symbol": "n", "expression": "n"}]}\n```\n'
        parsed = llm.LLMClient._extract_json(raw)
        self.assertEqual(parsed, {"bindings": [{"symbol": "n", "expression": "n"}]})


if __name__ == "__main__":
    unittest.main()
