"""JSON-only DeepSeek, DMX DeepSeek and Kimi clients."""
from __future__ import annotations

import hashlib
import json
import logging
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


KEY_FILE = Path(__file__).resolve().parents[2] / 'API/.env'
logger = logging.getLogger(__name__)
# The official deepseek-flash currently serves V4.1-Flash-1017. DMX lists
# that same version under its full identifier rather than the official alias.
DMX_MODEL_ALIASES = {'deepseek-flash': 'deepseek-v4.1-flash-1017'}


def _load_provider_key(variable: str) -> str:
    """Read a provider-specific key without modifying the process environment."""
    key = os.environ.get(variable)
    if not key:
        try:
            for line in KEY_FILE.read_text(encoding='utf-8').splitlines():
                name, separator, value = line.strip().partition('=')
                if separator and name.strip() == variable:
                    key = value.strip().strip('"').strip("'")
                    break
        except FileNotFoundError:
            pass
    if not key:
        raise RuntimeError('请在环境变量或 API/.env 中配置 ' + variable)
    return key


def load_deepseek_key() -> str:
    return _load_provider_key('DEEPSEEK_API_KEY')


def load_dmx_key() -> str:
    return _load_provider_key('DMX_API_KEY')


class LLMError(RuntimeError):
    """A model request, response, or schema validation failure."""


class LLMClient:
    """Bounded JSON client with an explicit provider and separate cache identity."""

    def __init__(
        self,
        out_dir: Optional[Path] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
        cache_dir: Optional[Path] = None,
        api_url: Optional[str] = None,
        key_loader: Optional[Callable[[], str]] = None,
        backend: Optional[str] = None,
    ) -> None:
        self.backend = (backend or os.environ.get('CARINA_LLM_BACKEND', 'deepseek')).strip().lower()
        if self.backend not in {'deepseek', 'dmx-deepseek', 'kimi'}:
            raise LLMError('CARINA_LLM_BACKEND 必须是 deepseek、dmx-deepseek 或 kimi')
        if self.backend in {'deepseek', 'dmx-deepseek'}:
            self.model = model or os.environ.get('DEEPSEEK_MODEL', 'deepseek-flash')
            if self.backend == 'dmx-deepseek':
                self.label = 'DMX DeepSeek'
                self.api_url = api_url or os.environ.get('DMX_API_URL', 'https://www.dmxapi.cn/v1/chat/completions')
                self._key_loader = key_loader or load_dmx_key
            else:
                self.label = 'DeepSeek'
                self.api_url = api_url or os.environ.get('DEEPSEEK_API_URL', 'https://api.deepseek.com/chat/completions')
                self._key_loader = key_loader or load_deepseek_key
            thinking = os.environ.get('DEEPSEEK_THINKING', 'enabled').strip().lower()
            if thinking not in {'enabled', 'disabled'}:
                raise LLMError('DEEPSEEK_THINKING 必须是 enabled 或 disabled')
            self.generation = {'temperature': 1, 'max_tokens': 8192,
                               'thinking': {'type': thinking},
                               'response_format': {'type': 'json_object'}}
            if self.backend == 'dmx-deepseek':
                # DMX documents this switch for its Flash routes. Keep the
                # native switch in sync for routes accepting DeepSeek format.
                self.generation['enable_thinking'] = thinking == 'enabled'
        else:
            self.label = 'Kimi'
            self.model = model or os.environ.get('KIMI_MODEL', DEFAULT_MODEL)
            self.api_url = api_url or os.environ.get('MOONSHOT_API_URL', API_URL)
            self._key_loader = key_loader or load_api_key
            self.generation = {'temperature': 1, 'response_format': {'type': 'json_object'}}
        fallback_timeout = os.environ.get('CARINA_KIMI_TIMEOUT', '180') if self.backend == 'kimi' else '180'
        fallback_retries = os.environ.get('CARINA_KIMI_RETRIES', '1') if self.backend == 'kimi' else '1'
        self.timeout = max(1.0, float(timeout if timeout is not None else os.environ.get('CARINA_LLM_TIMEOUT', fallback_timeout)))
        self.retries = max(0, min(5, int(retries if retries is not None else os.environ.get('CARINA_LLM_RETRIES', fallback_retries))))
        root = Path(out_dir or Path.cwd())
        self.trace_dir = root / "llm_traces"
        self.cache_dir = Path(cache_dir) if cache_dir else root / "llm_cache"
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    @property
    def request_model(self) -> str:
        """Translate a shared model name to this provider's wire identifier."""
        if self.backend == 'dmx-deepseek':
            return DMX_MODEL_ALIASES.get(self.model, self.model)
        return self.model

    @property
    def cache_identity(self) -> Dict[str, Any]:
        identity = {'backend': self.backend, 'api_url': self.api_url, 'model': self.model,
                    'generation': self.generation, 'request_format': 'prompt-and-task-v1'}
        if self.backend == 'dmx-deepseek':
            identity['request_model'] = self.request_model
        return identity

    @staticmethod
    def _digest(stage: str, function_id: str, system: str, payload: Mapping[str, Any], model: str,
                config: Optional[Mapping[str, Any]] = None, schema: Optional[Mapping[str, Any]] = None) -> str:
        value = json.dumps({"stage": stage, "function_id": function_id, "system": system, "payload": payload, "model": model,
                            'config': config, 'schema': schema}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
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
                    LLMClient._schema_check(value[name], child, f"{at}.{name}")
        if isinstance(value, list):
            if len(value) < int(schema.get("minItems", 0)):
                raise LLMError(f"{at}: too few items")
            if schema.get("items"):
                for i, child in enumerate(value):
                    LLMClient._schema_check(child, schema["items"], f"{at}[{i}]")
        if isinstance(value, str) and len(value) < int(schema.get("minLength", 0)):
            raise LLMError(f"{at}: string is too short")

    def _validate(self, value: Any, validator: Optional[Callable[[Any], None]], schema: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        if not isinstance(value, dict):
            raise LLMError(f"{self.label} JSON 顶层必须是对象。")
        if schema:
            self._schema_check(value, schema)
        if validator:
            try:
                validator(value)
            except Exception as exc:
                raise LLMError(f"{self.label} JSON validation failed: {exc}") from exc
        return value

    @staticmethod
    def _sanitize(value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            return {str(k): "[REDACTED]" if str(k).lower() in {"authorization", "api_key", "moonshot_api_key", "deepseek_api_key", "dmx_api_key"} else LLMClient._sanitize(v, key) for k, v in value.items()}
        if isinstance(value, list):
            return [LLMClient._sanitize(v, key) for v in value]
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
        """Send prompt and task data; validate responses against the local schema."""
        digest = self._digest(stage, function_id, system, payload, self.model, self.cache_identity, schema)
        cache_path = self.cache_dir / f"{digest}.json"
        trace_base = {**self.cache_identity, "stage": stage, "function_id": function_id,
                      "digest": digest, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if cache_path.exists():
            try:
                result = self._validate(json.loads(cache_path.read_text(encoding="utf-8")), validator, schema)
                self._write_trace({**trace_base, "status": "cache-hit", "cache": str(cache_path)})
                logger.info('复用模型响应缓存：%s/%s（本次未发送 API 请求）', stage, function_id)
                return result
            except (OSError, json.JSONDecodeError, LLMError):
                cache_path.unlink(missing_ok=True)

        # Key loading happens only immediately before request, and key is never logged.
        try:
            key = self._key_loader()
        except Exception:
            variable = {'deepseek': 'DEEPSEEK_API_KEY', 'dmx-deepseek': 'DMX_API_KEY',
                        'kimi': 'MOONSHOT_API_KEY'}[self.backend]
            raise LLMError(f"{self.label} API Key 不可用，请在环境变量或 API/.env 中配置 {variable}") from None
        if not isinstance(key, str) or not key.strip():
            raise LLMError(f'{self.label} API Key 为空')
        request_body = {
            "model": self.request_model,
            **self.generation,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": json.dumps({"task": payload}, ensure_ascii=False, indent=2)}],
        }
        last: Optional[Exception] = None
        started = time.monotonic()
        attempts_made = 0
        for attempt in range(self.retries + 1):
            attempts_made = attempt + 1
            req = Request(self.api_url, data=json.dumps(request_body, ensure_ascii=False).encode("utf-8"), headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, method="POST")
            try:
                model_label = self.model if self.request_model == self.model else self.model + ' → ' + self.request_model
                logger.info('正在请求 %s / %s：%s/%s（第 %s 次）',
                            self.label, model_label, stage, function_id, attempts_made)
                with urlopen(req, timeout=self.timeout) as response:
                    raw = response.read().decode("utf-8")
                envelope = json.loads(raw)
                choice = envelope["choices"][0]
                content = choice["message"]["content"]
                if not isinstance(content, str):
                    raise LLMError(f"{self.label} message.content 不是文本。")
                usage = envelope.get("usage") if isinstance(envelope, dict) else None
                try:
                    if choice.get('finish_reason') == 'length':
                        raise LLMError(f'{self.label} 输出达到 token 上限，JSON 未完成')
                    parsed = self._extract_json(content)
                    result = self._validate(parsed, validator, schema)
                except LLMError as validation_error:
                    safe_error = str(self._sanitize(str(validation_error), key))
                    self._write_trace(self._sanitize({**trace_base, "response_model": envelope.get('model'), "status": "invalid-response", "attempt": attempts_made, "request": request_body, "raw_response": content, "usage": usage, "validation_error": safe_error}, key))
                    # Give the next request the actual failed answer and the
                    # concrete validation feedback. Repeating an unchanged
                    # prompt cannot reliably correct malformed stage output.
                    request_body["messages"].append({"role": "assistant", "content": content})
                    request_body["messages"].append({"role": "user", "content": json.dumps({"validation_error": safe_error}, ensure_ascii=False)})
                    raise
                safe_result = self._sanitize(result, key)
                cache_path.write_text(json.dumps(safe_result, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
                self._write_trace(self._sanitize({**trace_base, "response_model": envelope.get('model'), "status": "ok", "attempt": attempts_made, "elapsed_ms": round((time.monotonic() - started) * 1000), "request": request_body, "raw_response": content, "usage": usage, "cache": str(cache_path)}, key))
                logger.info('%s 响应已通过格式校验：%s/%s', self.label, stage, function_id)
                return safe_result
            except HTTPError as exc:
                body = exc.read(1024).decode("utf-8", errors="replace")
                last = LLMError(f"{self.label} HTTP {exc.code}: {self._sanitize(body, key)[:300]}")
                permanent_quota = any(reason in body.lower() for reason in
                                      ('exceeded_current_quota_error', 'insufficient_quota',
                                       'insufficient balance', 'insufficient_balance'))
                if permanent_quota or exc.code < 500 and exc.code not in (408, 429):
                    break
            except (URLError, TimeoutError, OSError, json.JSONDecodeError, KeyError, IndexError, TypeError, LLMError) as exc:
                detail = str(exc) if isinstance(exc, LLMError) else f"{self.label} 请求失败：{exc}"
                last = LLMError(str(self._sanitize(detail, key)))
            if attempt < self.retries:
                time.sleep(min(2.0 * (2 ** attempt) + random.random() * 0.2, 8.0))
        self._write_trace({**trace_base, "status": "error", "attempts": attempts_made, "error": str(self._sanitize(str(last), key))[:500], "elapsed_ms": round((time.monotonic() - started) * 1000)})
        raise LLMError(f"{self.label} 阶段 {stage}/{function_id} 未完成：{self._sanitize(str(last), key)}") from None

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
                raise LLMError("LLM 回答未包含 JSON 对象。")
            try:
                value = json.loads(match.group(0))
            except json.JSONDecodeError as exc:
                raise LLMError(f"LLM JSON 无法解析：{exc}") from exc
        if not isinstance(value, dict):
            raise LLMError("LLM JSON 顶层必须为对象。")
        return value

    def _write_trace(self, data: Dict[str, Any]) -> None:
        digest = str(data.get("digest", "trace"))
        path = self.trace_dir / f"{digest}.jsonl"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")


class KimiClient(LLMClient):
    """Explicit Kimi client retained for existing callers."""

    def __init__(self, *args, **kwargs) -> None:
        kwargs['backend'] = 'kimi'
        super().__init__(*args, **kwargs)


def create_client(out_dir: Optional[Path] = None, **kwargs) -> LLMClient:
    """Create the configured backend; DeepSeek is the default."""
    return LLMClient(out_dir=out_dir, **kwargs)
