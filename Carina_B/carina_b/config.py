"""Typed, non-executable defaults from the user's Carina_B/run.config file."""
from __future__ import annotations

import configparser
import math
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


CONFIG_FILE = Path(__file__).resolve().parents[1] / 'run.config'


class ConfigError(ValueError):
    """A configuration field cannot be applied safely or unambiguously."""


@dataclass(frozen=True)
class RunConfig:
    backend: str = 'deepseek'
    deepseek_model: str = 'deepseek-flash'
    dmx_model: str = 'claude-sonnet-4-6'
    kimi_model: str = 'kimi-k3'
    thinking: str = 'enabled'
    reasoning_effort: str = 'high'
    max_tokens: int = 32768
    llm_timeout: float = 180.0
    llm_retries: int = 1
    reuse_cache: bool = False
    req_round2_enabled: bool = False
    repair_iterations: int = 3
    cheat: bool = False
    cheat_iterations: int = 2
    verus_timeout: float = 120.0
    verus_command: str = ''
    deepseek_api_url: str = ''
    dmx_api_url: str = ''
    kimi_api_url: str = ''
    refine_enabled: bool = True
    refine_iterations: int = 1
    stage_thinking: bool = False
    stage_models: tuple[tuple[str, str], ...] = ()


_ACTIVE_CONFIG: ContextVar[Optional[RunConfig]] = ContextVar('carina_b_run_config', default=None)


def get_config() -> RunConfig:
    """Use the invocation's frozen settings, or read a fresh standalone value."""
    active = _ACTIVE_CONFIG.get()
    return active if active is not None else load_config()


@contextmanager
def config_scope(settings: RunConfig):
    """Keep one command's configuration stable and restore its caller's state."""
    if not isinstance(settings, RunConfig):
        raise TypeError('config_scope requires RunConfig settings')
    token = _ACTIVE_CONFIG.set(settings)
    try:
        yield settings
    finally:
        _ACTIVE_CONFIG.reset(token)


_FIELDS = {
    'agent1': {'round2_enabled': 'req_round2_enabled'},
    'llm': {
        'backend': 'backend', 'deepseek_model': 'deepseek_model',
        'dmx_model': 'dmx_model', 'kimi_model': 'kimi_model', 'thinking': 'thinking',
        'reasoning_effort': 'reasoning_effort', 'stage_thinking': 'stage_thinking',
        'max_tokens': 'max_tokens', 'timeout': 'llm_timeout', 'retries': 'llm_retries',
        'reuse_cache': 'reuse_cache',
    },
    'repair': {'iterations': 'repair_iterations', 'cheat_enabled': 'cheat',
               'cheat_iterations': 'cheat_iterations',
               'refine_enabled': 'refine_enabled',
               'refine_iterations': 'refine_iterations'},
    'verus': {'timeout': 'verus_timeout', 'command': 'verus_command'},
    'endpoints': {'deepseek': 'deepseek_api_url', 'dmx': 'dmx_api_url', 'kimi': 'kimi_api_url'},
}


def _field_name(value: str) -> str:
    # A malformed section/option could itself contain pasted credentials.
    if re.match(r'(?:sk[-_]|gh[pousr]_|github_pat_|AKIA)', value, re.I):
        return '<无法识别的名称>'
    return value if re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,63}', value) else '<无法识别的名称>'


def load_config(path: Optional[Path] = None) -> RunConfig:
    """Read settings afresh; callers apply CLI/environment overrides afterwards.

    Missing or empty files retain built-in defaults. Values are parsed as data;
    neither environment interpolation nor Python/shell execution is supported.
    """
    path = Path(path) if path is not None else CONFIG_FILE
    try:
        text = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return RunConfig()
    except (OSError, UnicodeError):
        raise ConfigError(f'{path}: 无法读取配置，请检查路径、读取权限和 UTF-8 编码') from None
    if not text.strip():
        return RunConfig()

    parser = configparser.ConfigParser(interpolation=None, strict=True,
                                       inline_comment_prefixes=('#', ';'))
    try:
        parser.read_string(text, source=str(path))
    except configparser.Error as exc:
        line = getattr(exc, 'lineno', None)
        if line is None and getattr(exc, 'errors', None):
            line = exc.errors[0][0]
        location = f'{path}' + (f':{line}' if line is not None else '')
        if isinstance(exc, configparser.DuplicateOptionError):
            label = f'[{_field_name(exc.section)}] {_field_name(exc.option)}'
            message = label + ' 重复定义；每个字段只保留一项'
        elif isinstance(exc, configparser.DuplicateSectionError):
            message = '[' + _field_name(exc.section) + '] 重复定义；每个分组只保留一项'
        else:
            message = '配置格式错误；请使用 [llm]、[agent1]、[repair]、[verus]、[endpoints] 分组及 name = value 写法'
        raise ConfigError(location + ': ' + message) from None

    if parser.defaults() or re.search(r'^\s*\[DEFAULT\]\s*(?:[#;].*)?$', text, re.M):
        raise ConfigError(f'{path}: [DEFAULT] 不支持；请把字段写在 [llm]、[agent1]、[repair]、[verus] 或 [endpoints] 中')

    values = {}

    def fail(section: str, option: str, explanation: str):
        raise ConfigError(f'{path}: [{section}] {option} {explanation}')

    for section in parser.sections():
        if section == 'stage_models':
            routes = []
            for option, raw in parser.items(section):
                stage_key = option.strip()
                if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', stage_key) or re.match(r'(?:sk[-_]|gh[pousr]_|github_pat_|AKIA)', stage_key, re.I):
                    raise ConfigError(f'{path}: [stage_models] 阶段名格式无效：{_field_name(option)}')
                model_spec = raw.strip()
                if model_spec:
                    routes.append((stage_key, model_spec))
            values['stage_models'] = tuple(routes)
            continue
        if section not in _FIELDS:
            raise ConfigError(f'{path}: 未知分组 [{_field_name(section)}]；可用分组为 llm、stage_models、agent1、repair、verus、endpoints')
        options = _FIELDS[section]
        for option, raw in parser.items(section):
            if option not in options:
                allowed = '、'.join(options)
                raise ConfigError(f'{path}: [{section}] 未知字段 {_field_name(option)}；可用字段为 {allowed}')
            value = raw.strip()
            field = options[option]
            if field in {'backend', 'thinking', 'reasoning_effort'}:
                value = value.lower()
                allowed = {
                    'backend': ('deepseek', 'dmx-deepseek', 'dmx', 'kimi'),
                    'thinking': ('enabled', 'disabled'),
                    'reasoning_effort': ('low', 'high', 'max'),
                }[field]
                if value not in allowed:
                    fail(section, option, '请选择 ' + '、'.join(allowed))
            elif field in {'deepseek_model', 'dmx_model', 'kimi_model'}:
                if not value:
                    example = {'deepseek_model': 'deepseek-flash',
                               'dmx_model': 'claude-sonnet-4-6',
                               'kimi_model': 'kimi-k3'}[field]
                    fail(section, option, '不能为空，例如 ' + example)
            elif field in {'max_tokens', 'llm_retries', 'repair_iterations', 'cheat_iterations', 'refine_iterations'}:
                try:
                    value = int(value)
                except ValueError:
                    fail(section, option, '必须填写整数')
                if field == 'max_tokens' and value <= 0:
                    fail(section, option, '必须为正整数，例如 32768 或 65536')
                if field in {'repair_iterations', 'cheat_iterations', 'refine_iterations'} and value < 0:
                    fail(section, option, '必须为非负整数；0 表示跳过对应修复')
                if field == 'llm_retries' and not 0 <= value <= 5:
                    fail(section, option, '必须为 0 到 5 的整数；0 表示请求失败后不重试')
            elif field in {'llm_timeout', 'verus_timeout'}:
                try:
                    value = float(value)
                except ValueError:
                    fail(section, option, '必须填写正数，单位为秒')
                if not math.isfinite(value) or value <= 0:
                    fail(section, option, '必须为有限正数，单位为秒')
            elif field in {'cheat', 'req_round2_enabled', 'reuse_cache', 'refine_enabled', 'stage_thinking'}:
                lowered = value.lower()
                if lowered not in configparser.ConfigParser.BOOLEAN_STATES:
                    fail(section, option, '请填写 true 或 false')
                value = configparser.ConfigParser.BOOLEAN_STATES[lowered]
            values[field] = value
    return RunConfig(**values)
