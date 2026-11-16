"""Kimi multi-agent client for Carina_A.

This module intentionally has no heuristic/offline response path.  If Kimi is
requested and cannot answer, :class:`LLMError` is raised and the caller must
report the blocked stage.  API keys are read by ``API/LLM.py`` and are never
included in traces, cache keys, exceptions, or log output.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

try:
    from API.LLM import API_URL, DEFAULT_MODEL, load_api_key
except Exception:  # direct package/script use
    import sys
    _api = Path(__file__).resolve().parents[2] / "API"
    if str(_api) not in sys.path:
        sys.path.insert(0, str(_api))
    from LLM import API_URL, DEFAULT_MODEL, load_api_key


class LLMError(RuntimeError):
    """A Kimi request, response, or schema validation failure."""


class KimiClient:
    """Bounded, JSON-only Kimi client with deterministic content-addressed cache."""

    def __init__(
        self,
        out_dir: Optional[Path] = None,
        model: Optional[str] = None,
        timeout: float = 120.0,
        retries: int = 2,
        cache_dir: Optional[Path] = None,
        api_url: Optional[str] = None,
        key_loader: Callable[[], str] = load_api_key,
    ) -> None:
        self.model = model or os.environ.get("KIMI_MODEL", DEFAULT_MODEL)
        self.timeout = max(1.0, float(timeout))
        self.retries = max(0, min(5, int(retries)))
        self.api_url = api_url or os.environ.get("MOONSHOT_API_URL", API_URL)
        self._key_loader = key_loader
        root = Path(out_dir or Path.cwd())
        self.trace_dir = root / "llm_traces"
        self.cache_dir = Path(cache_dir) if cache_dir else root / "llm_cache"
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _digest(stage: str, function_id: str, system: str, payload: Mapping[str, Any], model: str) -> str:
        value = json.dumps({"stage": stage, "function_id": function_id, "system": system, "payload": payload, "model": model}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _schema_check(value: Any, schema: Mapping[str, Any], at: str = "$" ) -> None:
        kind = schema.get("type")
        kinds = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int, "number": (int, float), "null": type(None)}
        if kind in kinds and (not isinstance(value, kinds[kind]) or kind in {"integer", "number"} and isinstance(value, bool)):
            raise LLMError(f"{at}: expected {kind}")
        if "enum" in schema and value not in schema["enum"]:
            raise LLMError(f"{at}: value must be one of {schema['enum']}")
        if isinstance(value, dict):
            missing = [x for x in schema.get("required", []) if x not in value]
            if missing:
                raise LLMError(f"{at}: missing fields {', '.join(missing)}")
            properties = schema.get("properties", {})
            if schema.get("additionalProperties") is False:
                extra = set(value) - set(properties)
                if extra:
                    raise LLMError(f"{at}: unexpected fields {', '.join(sorted(extra))}")
            for name, child in properties.items():
                if name in value:
                    KimiClient._schema_check(value[name], child, f"{at}.{name}")
        if isinstance(value, list):
            if len(value) < int(schema.get("minItems", 0)):
                raise LLMError(f"{at}: too few items")
            if schema.get("items"):
                for i, child in enumerate(value):
                    KimiClient._schema_check(child, schema["items"], f"{at}[{i}]")
        if isinstance(value, str) and len(value) < int(schema.get("minLength", 0)):
            raise LLMError(f"{at}: string is too short")

    def _validate(self, value: Any, validator: Optional[Callable[[Any], None]], schema: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        if not isinstance(value, dict):
            raise LLMError("Kimi JSON 顶层必须是对象。")
        if schema:
            self._schema_check(value, schema)
        if validator:
            try:
                validator(value)
            except Exception as exc:
                raise LLMError(f"Kimi JSON validation failed: {exc}") from exc
        return value

    @staticmethod
    def _sanitize(value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {str(k): "[REDACTED]" if str(k).lower() in {"authorization", "api_key", "moonshot_api_key"} else KimiClient._sanitize(v, key) for k, v in value.items()}
        if isinstance(value, list):
            return [KimiClient._sanitize(v, key) for v in value]
        if isinstance(value, str):
            if key:
                value = value.replace(key, "[REDACTED]")
            value = re.sub(r"(?i)Bearer\s+[A-Za-z0-9_.-]+", "Bearer [REDACTED]", value)
            return value
        return value

    def complete_json(
        self,
        stage: str,
        function_id: str,
        system: str,
        payload: Mapping[str, Any],
        validator: Optional[Callable[[Dict[str, Any]], None]] = None,
        schema: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Call Kimi and parse one JSON object. Cache hits are schema-validated."""
        digest = self._digest(stage, function_id, system, payload, self.model)
        cache_path = self.cache_dir / f"{digest}.json"
        trace_base = {"stage": stage, "function_id": function_id, "model": self.model, "digest": digest, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if cache_path.exists():
            try:
                result = self._validate(json.loads(cache_path.read_text(encoding="utf-8")), validator, schema)
                self._write_trace({**trace_base, "status": "cache-hit", "cache": str(cache_path)})
                return result
            except (OSError, json.JSONDecodeError, LLMError):
                cache_path.unlink(missing_ok=True)

        # Key loading happens only immediately before request, and key is never logged.
        try:
            key = self._key_loader()
        except Exception as exc:
            raise LLMError(f"Kimi API Key 不可用：{exc}") from exc
        request_body = {
            "model": self.model,
            # kimi-k3 currently accepts only temperature=1.  Responses remain
            # reproducible for a run through content-addressed caching below.
            "temperature": 1,
            "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": json.dumps({"task": payload, "response_schema": schema} if schema else payload, ensure_ascii=False, indent=2)}],
        }
        last: Optional[Exception] = None
        started = time.monotonic()
        attempts_made = 0
        for attempt in range(self.retries + 1):
            attempts_made = attempt + 1
            req = Request(self.api_url, data=json.dumps(request_body, ensure_ascii=False).encode("utf-8"), headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, method="POST")
            try:
                with urlopen(req, timeout=self.timeout) as response:
                    raw = response.read().decode("utf-8")
                envelope = json.loads(raw)
                content = envelope["choices"][0]["message"]["content"]
                if not isinstance(content, str):
                    raise LLMError("Kimi message.content 不是文本。")
                usage = envelope.get("usage") if isinstance(envelope, dict) else None
                try:
                    parsed = self._extract_json(content)
                    result = self._validate(parsed, validator, schema)
                except LLMError as validation_error:
                    safe_error = str(self._sanitize(str(validation_error), key))
                    self._write_trace(self._sanitize({**trace_base, "status": "invalid-response", "attempt": attempts_made, "request": request_body, "raw_response": content, "usage": usage, "validation_error": safe_error}, key))
                    # Give the next request the actual failed answer and the
                    # concrete validation feedback. Repeating an unchanged
                    # prompt cannot reliably correct malformed stage output.
                    request_body["messages"].append({"role": "assistant", "content": content})
                    request_body["messages"].append({"role": "user", "content": json.dumps({"validation_error": safe_error, "required_schema": schema, "instruction": "Correct the prior JSON response to satisfy this schema and validation error. Preserve fields whose values already satisfy the validator. Return only the corrected JSON object."}, ensure_ascii=False)})
                    raise
                safe_result = self._sanitize(result, key)
                cache_path.write_text(json.dumps(safe_result, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
                self._write_trace(self._sanitize({**trace_base, "status": "ok", "attempt": attempts_made, "elapsed_ms": round((time.monotonic() - started) * 1000), "request": request_body, "raw_response": content, "usage": usage, "cache": str(cache_path)}, key))
                return result
            except HTTPError as exc:
                body = exc.read(1024).decode("utf-8", errors="replace")
                last = LLMError(f"Kimi HTTP {exc.code}: {self._sanitize(body[:300], key)}")
                if exc.code < 500 and exc.code not in (408, 429):
                    break
            except (URLError, TimeoutError, OSError, json.JSONDecodeError, KeyError, IndexError, TypeError, LLMError) as exc:
                last = exc if isinstance(exc, LLMError) else LLMError(f"Kimi 请求失败：{exc}")
            if attempt < self.retries:
                time.sleep(min(2.0 * (2 ** attempt) + random.random() * 0.2, 8.0))
        self._write_trace({**trace_base, "status": "error", "attempts": attempts_made, "error": str(self._sanitize(str(last), key))[:500], "elapsed_ms": round((time.monotonic() - started) * 1000)})
        raise LLMError(f"Kimi 阶段 {stage}/{function_id} 未完成：{self._sanitize(str(last), key)}") from last

    @staticmethod
    def _extract_json(content: str) -> Dict[str, Any]:
        text = content.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
            text = re.sub(r"\s*```$", "", text)
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", text, flags=re.S)
            if not match:
                raise LLMError("Kimi 回答未包含 JSON 对象。")
            try:
                value = json.loads(match.group(0))
            except json.JSONDecodeError as exc:
                raise LLMError(f"Kimi JSON 无法解析：{exc}") from exc
        if not isinstance(value, dict):
            raise LLMError("Kimi JSON 顶层必须为对象。")
        return value

    def _write_trace(self, data: Dict[str, Any]) -> None:
        digest = str(data.get("digest", "trace"))
        path = self.trace_dir / f"{digest}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")
