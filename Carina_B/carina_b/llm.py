"""JSON-only DeepSeek, DMX DeepSeek and Kimi clients."""
from __future__ import annotations

import hashlib
from http.client import HTTPException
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

from .config import get_config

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
TOKEN_RECOVERY_MAX_TOKENS = 65536
_LOW_THINKING_STAGES = {
    'agent3-syntax-fix', 'agent3-repair-EX1', 'agent7-plan-hunt', 'agent7-tighten',
}
_STAGE_THINKING_POLICY = {
    'agent1-req-round1': ('disabled', None),
    'agent1-req-round2': ('disabled', None),
    'agent4-req-trans': ('disabled', None),
    'agent2-spec-round1': ('enabled', 'low'),
    'agent2-spec-round2': ('enabled', 'low'),
    'agent3-syntax-fix': ('enabled', 'low'),
    'agent3-diagnose': ('enabled', 'low'),
    'agent3-repair-PS1': ('enabled', 'low'),
    'agent3-repair-PS2': ('enabled', 'low'),
    'agent5-drift-check': ('enabled', 'low'),
    'agent6-test-gen': ('enabled', 'low'),
    'agent3-repair-EX1': ('enabled', 'low'),
    'agent3-repair-PS3': ('enabled', 'low'),
    'agent7-plan-hunt': ('enabled', 'low'),
    'agent7-tighten': ('enabled', 'low'),
}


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


class LLMTokenLimitError(LLMError):
    """Generation exhausted its budget before a usable response completed."""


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
        reuse_cache: Optional[bool] = None,
    ) -> None:
        settings = get_config()
        self.reuse_cache = settings.reuse_cache if reuse_cache is None else reuse_cache
        if type(self.reuse_cache) is not bool:
            raise LLMError('reuse_cache 必须是布尔值')
        self.backend = (backend or os.environ.get('CARINA_LLM_BACKEND', settings.backend)).strip().lower()
        if self.backend not in {'deepseek', 'dmx-deepseek', 'dmx', 'kimi'}:
            raise LLMError('CARINA_LLM_BACKEND 必须是 deepseek、dmx-deepseek、dmx 或 kimi')
        if self.backend in {'deepseek', 'dmx-deepseek', 'dmx'}:
            try:
                configured_max_tokens = int(os.environ.get('DEEPSEEK_MAX_TOKENS', str(settings.max_tokens)))
            except ValueError:
                raise LLMError('DEEPSEEK_MAX_TOKENS 必须是正整数') from None
            if configured_max_tokens <= 0:
                raise LLMError('DEEPSEEK_MAX_TOKENS 必须是正整数')
            self._max_tokens = configured_max_tokens
        else:
            self._max_tokens = settings.max_tokens
        self._dmx_api_url = api_url or os.environ.get('DMX_API_URL', settings.dmx_api_url or 'https://www.dmxapi.cn/v1/chat/completions')
        self._deepseek_api_url = os.environ.get('DEEPSEEK_API_URL', settings.deepseek_api_url or 'https://api.deepseek.com/chat/completions')
        self._kimi_api_url = os.environ.get('MOONSHOT_API_URL', settings.kimi_api_url or API_URL)
        self._dmx_key_loader = key_loader or load_dmx_key
        self._stage_models = tuple(getattr(settings, 'stage_models', ()) or ())
        if self.backend in {'deepseek', 'dmx-deepseek'}:
            self.model = model or os.environ.get('DEEPSEEK_MODEL', settings.deepseek_model)
            if self.backend == 'dmx-deepseek':
                self.label = 'DMX DeepSeek'
                self.api_url = self._dmx_api_url
                self._key_loader = self._dmx_key_loader
            else:
                self.label = 'DeepSeek'
                self.api_url = api_url or self._deepseek_api_url
                self._key_loader = key_loader or load_deepseek_key
            thinking = os.environ.get('DEEPSEEK_THINKING', settings.thinking).strip().lower()
            if thinking not in {'enabled', 'disabled'}:
                raise LLMError('DEEPSEEK_THINKING 必须是 enabled 或 disabled')
            reasoning_effort = os.environ.get('DEEPSEEK_REASONING_EFFORT', settings.reasoning_effort).strip().lower()
            if reasoning_effort not in {'low', 'high', 'max'}:
                raise LLMError('DEEPSEEK_REASONING_EFFORT 必须是 low、high 或 max')
            self.generation = {'temperature': 1, 'max_tokens': configured_max_tokens,
                               'thinking': {'type': thinking},
                               'response_format': {'type': 'json_object'}}
            if thinking == 'enabled':
                self.generation['reasoning_effort'] = reasoning_effort
            if self.backend == 'dmx-deepseek':
                # DMX documents this switch for its Flash routes. Keep the
                # native switch in sync for routes accepting DeepSeek format.
                self.generation['enable_thinking'] = thinking == 'enabled'
            self._stage_thinking_active = (
                bool(getattr(settings, 'stage_thinking', False))
                and 'DEEPSEEK_THINKING' not in os.environ
                and 'DEEPSEEK_REASONING_EFFORT' not in os.environ
            )
        elif self.backend == 'dmx':
            self.label = 'DMX'
            self.model = model or os.environ.get('DMX_MODEL', settings.dmx_model)
            self.api_url = self._dmx_api_url
            self._key_loader = self._dmx_key_loader
            self.generation = {'max_tokens': configured_max_tokens,
                               'response_format': {'type': 'json_object'}}
            self._stage_thinking_active = False
        else:
            self.label = 'Kimi'
            self.model = model or os.environ.get('KIMI_MODEL', settings.kimi_model)
            self.api_url = api_url or self._kimi_api_url
            self._key_loader = key_loader or load_api_key
            self.generation = {'temperature': 1, 'response_format': {'type': 'json_object'}}
            self._stage_thinking_active = False
        fallback_timeout = os.environ.get('CARINA_KIMI_TIMEOUT', str(settings.llm_timeout)) if self.backend == 'kimi' else str(settings.llm_timeout)
        fallback_retries = os.environ.get('CARINA_KIMI_RETRIES', str(settings.llm_retries)) if self.backend == 'kimi' else str(settings.llm_retries)
        self.timeout = max(1.0, float(timeout if timeout is not None else os.environ.get('CARINA_LLM_TIMEOUT', fallback_timeout)))
        self.retries = max(0, min(5, int(retries if retries is not None else os.environ.get('CARINA_LLM_RETRIES', fallback_retries))))
        root = Path(out_dir or Path.cwd())
        self.trace_dir = root / "llm_traces"
        self.cache_dir = Path(cache_dir) if cache_dir else root / "llm_cache"
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        if self.reuse_cache:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    @property
    def request_model(self) -> str:
        """Translate a shared model name to this provider's wire identifier."""
        if self.backend in {'dmx-deepseek', 'dmx'}:
            return DMX_MODEL_ALIASES.get(self.model, self.model)
        return self.model

    @property
    def cache_identity(self) -> Dict[str, Any]:
        identity = {'backend': self.backend, 'api_url': self.api_url, 'model': self.model,
                    'generation': self.generation, 'request_format': 'prompt-and-task-v1'}
        if self.backend in {'dmx-deepseek', 'dmx'}:
            identity['request_model'] = self.request_model
        return identity

    def _resolve_stage(self, stage: str) -> Dict[str, Any]:
        """Resolve backend, endpoint, model, and generation params for a stage."""
        key_vars = {'deepseek': 'DEEPSEEK_API_KEY', 'dmx-deepseek': 'DMX_API_KEY',
                    'dmx': 'DMX_API_KEY', 'kimi': 'MOONSHOT_API_KEY'}
        stage_lower = (stage or '').strip().lower()
        best_match = None
        for prefix, spec in self._stage_models:
            prefix_lower = prefix.strip().lower()
            if stage_lower == prefix_lower or stage_lower.startswith(prefix_lower + '-'):
                if best_match is None or len(prefix_lower) > len(best_match[0]):
                    best_match = (prefix_lower, spec.strip())
        if best_match is None:
            return {
                'backend': self.backend,
                'label': self.label,
                'api_url': self.api_url,
                'key_loader': self._key_loader,
                'key_var': key_vars[self.backend],
                'model': self.model,
                'request_model': self.request_model,
                'generation': self._generation_for_stage(stage),
            }
        spec = best_match[1]
        override_backend = 'dmx'
        override_model = spec
        if ':' in spec:
            maybe_backend, _, maybe_model = spec.partition(':')
            if maybe_backend.strip().lower() in {'dmx', 'dmx-deepseek', 'deepseek', 'kimi'} and maybe_model.strip():
                override_backend = maybe_backend.strip().lower()
                override_model = maybe_model.strip()
        if override_backend == 'dmx':
            return {
                'backend': 'dmx',
                'label': 'DMX',
                'api_url': self._dmx_api_url,
                'key_loader': self._dmx_key_loader,
                'key_var': 'DMX_API_KEY',
                'model': override_model,
                'request_model': DMX_MODEL_ALIASES.get(override_model, override_model),
                'generation': {'max_tokens': self._max_tokens, 'response_format': {'type': 'json_object'}},
            }
        if override_backend == 'dmx-deepseek':
            return {
                'backend': 'dmx-deepseek',
                'label': 'DMX DeepSeek',
                'api_url': self._dmx_api_url,
                'key_loader': self._dmx_key_loader,
                'key_var': 'DMX_API_KEY',
                'model': override_model,
                'request_model': DMX_MODEL_ALIASES.get(override_model, override_model),
                'generation': {'temperature': 1, 'max_tokens': self._max_tokens,
                               'thinking': {'type': 'disabled'}, 'enable_thinking': False,
                               'response_format': {'type': 'json_object'}},
            }
        if override_backend == 'deepseek':
            return {
                'backend': 'deepseek',
                'label': 'DeepSeek',
                'api_url': self._deepseek_api_url,
                'key_loader': load_deepseek_key,
                'key_var': 'DEEPSEEK_API_KEY',
                'model': override_model,
                'request_model': override_model,
                'generation': {'temperature': 1, 'max_tokens': self._max_tokens,
                               'thinking': {'type': 'disabled'},
                               'response_format': {'type': 'json_object'}},
            }
        return {
            'backend': 'kimi',
            'label': 'Kimi',
            'api_url': self._kimi_api_url,
            'key_loader': load_api_key,
            'key_var': 'MOONSHOT_API_KEY',
            'model': override_model,
            'request_model': override_model,
            'generation': {'temperature': 1, 'response_format': {'type': 'json_object'}},
        }

    def cache_identity_for_stage(self, stage: str) -> Dict[str, Any]:
        target = self._resolve_stage(stage)
        identity = {
            'backend': target['backend'],
            'api_url': target['api_url'],
            'model': target['model'],
            'generation': target['generation'],
            'request_format': 'prompt-and-task-v1',
        }
        if target['backend'] in {'dmx-deepseek', 'dmx'}:
            identity['request_model'] = target['request_model']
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
        allowed = kind if isinstance(kind, list) else [kind]
        recognized = [item for item in allowed if isinstance(item, str) and item in kinds]
        if recognized and not any(isinstance(value, kinds[item])
                                  and not (item in {"integer", "number"} and isinstance(value, bool))
                                  for item in recognized):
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

    def _token_limit_message(self, usage: Any, content: str, limit: Any = None,
                             label: Optional[str] = None, backend: Optional[str] = None) -> str:
        active_label = label or self.label
        active_backend = backend or self.backend
        details = usage if isinstance(usage, dict) else {}
        tokens = details.get('completion_tokens')
        breakdown = details.get('completion_tokens_details')
        reasoning = breakdown.get('reasoning_tokens') if isinstance(breakdown, dict) else None
        parts = [f'{active_label} 生成达到 token 上限 {limit if limit is not None else self.generation.get("max_tokens", "供应商配置")}']
        if type(tokens) is int:
            parts.append(f'生成 {tokens} tokens')
        if type(reasoning) is int:
            parts.append(f'其中思考 {reasoning} tokens')
        if not content.strip():
            if type(tokens) is int and type(reasoning) is int and tokens == reasoning and tokens > 0:
                parts.append('报告的生成额度全部用于思考，未收到 JSON 正文')
            else:
                parts.append('未收到 JSON 正文')
        else:
            parts.append(f'返回正文被截断（{len(content)} 字符），未采用为有效结果')
        parts.append('停止相同预算的自动重试')
        if active_backend in {'deepseek', 'dmx-deepseek', 'dmx'}:
            parts.append('可通过 DEEPSEEK_MAX_TOKENS 调整上限')
        return '；'.join(parts)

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

    def _generation_for_stage(self, stage: str) -> Dict[str, Any]:
        gen = dict(self.generation)
        if not getattr(self, '_stage_thinking_active', False):
            return gen
        if gen['thinking']['type'] == 'disabled' and stage not in _LOW_THINKING_STAGES:
            return gen
        policy = _STAGE_THINKING_POLICY.get(stage)
        if policy is None:
            return gen
        mode, effort = policy
        gen['thinking'] = {'type': mode}
        if mode == 'enabled' and effort:
            gen['reasoning_effort'] = effort
        else:
            gen.pop('reasoning_effort', None)
        if self.backend == 'dmx-deepseek':
            gen['enable_thinking'] = (mode == 'enabled')
        return gen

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
        target = self._resolve_stage(stage)
        stage_backend = target['backend']
        stage_label = target['label']
        stage_api_url = target['api_url']
        stage_model = target['model']
        stage_request_model = target['request_model']
        base_identity = self.cache_identity_for_stage(stage)
        base_generation = base_identity['generation']

        def material(generation):
            identity = {**base_identity, 'generation': dict(generation)}
            digest = self._digest(stage, function_id, system, payload, stage_model, identity, schema)
            trace = {**identity, "stage": stage, "function_id": function_id,
                     "digest": digest, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            if generation != base_generation:
                trace['requested_generation'] = dict(base_generation)
            return self.cache_dir / f"{digest}.json", trace

        cache_path, trace_base = material(base_generation)
        recovery_path = cache_path.with_suffix('.recovery')
        allowed_budgets = []
        budget = base_generation.get('max_tokens')
        if stage_backend in {'deepseek', 'dmx-deepseek', 'dmx'} and isinstance(budget, int):
            for _ in range(self.retries):
                if budget >= TOKEN_RECOVERY_MAX_TOKENS:
                    break
                budget = min(budget * 2, TOKEN_RECOVERY_MAX_TOKENS)
                allowed_budgets.append(budget)
        candidates = [(cache_path, trace_base)] if self.reuse_cache else []
        if self.reuse_cache and allowed_budgets and recovery_path.is_file():
            try:
                recovered_budget = json.loads(recovery_path.read_text(encoding='utf-8')).get('max_tokens')
                if recovered_budget in allowed_budgets:
                    candidates.append(material({**base_generation, 'max_tokens': recovered_budget}))
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        for candidate_path, candidate_trace in candidates:
            if candidate_path.exists():
                try:
                    result = self._validate(json.loads(candidate_path.read_text(encoding="utf-8")), validator, schema)
                    self._write_trace({**candidate_trace, "status": "cache-hit", "cache": str(candidate_path)})
                    logger.info('复用模型响应缓存：%s/%s（本次未发送 API 请求）', stage, function_id)
                    return result
                except (OSError, json.JSONDecodeError, LLMError):
                    candidate_path.unlink(missing_ok=True)

        # Key loading happens only immediately before request, and key is never logged.
        try:
            key = target['key_loader']()
        except Exception:
            variable = target['key_var']
            raise LLMError(f"{stage_label} API Key 不可用，请在环境变量或 API/.env 中配置 {variable}") from None
        if not isinstance(key, str) or not key.strip():
            raise LLMError(f'{stage_label} API Key 为空')
        original_messages = [{"role": "system", "content": system},
                             {"role": "user", "content": json.dumps({"task": payload}, ensure_ascii=False, indent=2)}]
        request_body = {
            "model": stage_request_model,
            **base_generation,
            "messages": list(original_messages),
        }
        last: Optional[Exception] = None
        started = time.monotonic()
        attempts_made = 0
        for attempt in range(self.retries + 1):
            attempts_made = attempt + 1
            generation = {k: request_body[k] for k in base_generation if k in request_body}
            cache_path, trace_base = material(generation)
            req = Request(stage_api_url, data=json.dumps(request_body, ensure_ascii=False).encode("utf-8"), headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, method="POST")
            try:
                model_label = stage_model if stage_request_model == stage_model else stage_model + ' → ' + stage_request_model
                logger.info('正在请求 %s / %s：%s/%s（第 %s 次）',
                            stage_label, model_label, stage, function_id, attempts_made)
                with urlopen(req, timeout=self.timeout) as response:
                    raw = response.read().decode("utf-8")
                envelope = json.loads(raw)
                choice = envelope["choices"][0]
                content = choice["message"]["content"]
                if not isinstance(content, str):
                    raise LLMError(f"{stage_label} message.content 不是文本。")
                usage = envelope.get("usage") if isinstance(envelope, dict) else None
                finish_reason = choice.get('finish_reason')
                if finish_reason == 'length':
                    failure = LLMTokenLimitError(self._token_limit_message(usage, content, request_body.get('max_tokens'), label=stage_label, backend=stage_backend))
                    self._write_trace(self._sanitize({**trace_base,
                        'response_model': envelope.get('model'), 'status': 'token-limit',
                        'attempt': attempts_made, 'finish_reason': finish_reason,
                        'elapsed_ms': round((time.monotonic() - started) * 1000),
                        'request': request_body, 'raw_response': content, 'usage': usage,
                        'error': str(failure)}, key))
                    raise failure
                try:
                    parsed = self._extract_json(content)
                    result = self._validate(parsed, validator, schema)
                except LLMError as validation_error:
                    safe_error = str(self._sanitize(str(validation_error), key))
                    self._write_trace(self._sanitize({**trace_base, "response_model": envelope.get('model'), "status": "invalid-response", "attempt": attempts_made, "finish_reason": finish_reason, "request": request_body, "raw_response": content, "usage": usage, "validation_error": safe_error}, key))
                    # Give the next request the actual failed answer and the
                    # concrete validation feedback. Repeating an unchanged
                    # prompt cannot reliably correct malformed stage output.
                    request_body["messages"].append({"role": "assistant", "content": content})
                    request_body["messages"].append({"role": "user", "content": json.dumps({"validation_error": safe_error}, ensure_ascii=False)})
                    raise
                safe_result = self._sanitize(result, key)
                if self.reuse_cache:
                    cache_path.write_text(json.dumps(safe_result, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
                    if generation.get('max_tokens', 0) > base_generation.get('max_tokens', 0):
                        recovery_path.write_text(json.dumps({'max_tokens': generation['max_tokens']}), encoding='utf-8')
                self._write_trace(self._sanitize({**trace_base, "response_model": envelope.get('model'), "status": "ok", "attempt": attempts_made, "finish_reason": finish_reason, "elapsed_ms": round((time.monotonic() - started) * 1000), "request": request_body, "raw_response": content, "usage": usage, "cache": str(cache_path) if self.reuse_cache else None, 'cache_reuse': self.reuse_cache}, key))
                logger.info('%s 响应已通过格式校验：%s/%s', stage_label, stage, function_id)
                return safe_result
            except LLMTokenLimitError as exc:
                last = exc
                current_budget = request_body.get('max_tokens')
                if (stage_backend not in {'deepseek', 'dmx-deepseek', 'dmx'}
                        or not isinstance(current_budget, int)
                        or attempt >= self.retries or current_budget >= TOKEN_RECOVERY_MAX_TOKENS):
                    break
                request_body['max_tokens'] = min(current_budget * 2, TOKEN_RECOVERY_MAX_TOKENS)
                # Regenerate the complete answer from the original task. A
                # truncated response never becomes a continuation or a patch.
                request_body['messages'] = list(original_messages)
                logger.warning('%s 达到 token 上限；剩余重试将预算从 %s 提高至 %s，重新生成完整 JSON',
                               stage_label, current_budget, request_body['max_tokens'])
            except HTTPError as exc:
                body = exc.read(1024).decode("utf-8", errors="replace")
                last = LLMError(f"{stage_label} HTTP {exc.code}: {self._sanitize(body, key)[:300]}")
                permanent_quota = any(reason in body.lower() for reason in
                                      ('exceeded_current_quota_error', 'insufficient_quota',
                                       'insufficient balance', 'insufficient_balance'))
                if permanent_quota or exc.code < 500 and exc.code not in (408, 429):
                    break
            except (URLError, HTTPException, TimeoutError, OSError, json.JSONDecodeError, KeyError, IndexError, TypeError, LLMError) as exc:
                detail = str(exc) if isinstance(exc, LLMError) else f"{stage_label} 请求失败：{exc}"
                last = LLMError(str(self._sanitize(detail, key)))
            if attempt < self.retries:
                time.sleep(min(2.0 * (2 ** attempt) + random.random() * 0.2, 8.0))
        self._write_trace({**trace_base, "status": "error", "attempts": attempts_made, "error": str(self._sanitize(str(last), key))[:500], "elapsed_ms": round((time.monotonic() - started) * 1000)})
        error_type = LLMTokenLimitError if isinstance(last, LLMTokenLimitError) else LLMError
        raise error_type(f"{stage_label} 阶段 {stage}/{function_id} 未完成：{self._sanitize(str(last), key)}") from None

    @staticmethod
    def _extract_json(content: str) -> Dict[str, Any]:
        text = content.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
            text = re.sub(r"\s*```$", "", text)
        value = None
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.I | re.S)
            for block in reversed(fenced):
                try:
                    value = json.loads(block)
                    break
                except json.JSONDecodeError:
                    continue
            if value is None:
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
