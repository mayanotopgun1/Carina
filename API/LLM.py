#!/usr/bin/env python3
"""安全地调用 Kimi Chat Completions API。

API 密钥按以下顺序读取：
1. 环境变量 MOONSHOT_API_KEY；
2. 与本程序同目录的 .env 文件。

密钥不会写进源代码，也不会出现在程序输出中。
"""

import argparse
from http.client import RemoteDisconnected
import json
import os
import sys
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


API_URL = os.environ.get(
    "MOONSHOT_API_URL",
    "https://api.moonshot.cn/v1/chat/completions",
)
KEY_FILE = Path(__file__).resolve().with_name(".env")
DEFAULT_MODEL = "kimi-k3"
SYSTEM_PROMPT = (
    "你是 Kimi，由 Moonshot AI 提供的人工智能助手。"
    "请使用清晰、准确的中文回答用户。"
)


def _read_key_file(path: Path) -> Optional[str]:
    """从简单的 KEY=VALUE 文件中读取密钥。"""
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            if name.strip() == "MOONSHOT_API_KEY":
                return value.strip().strip('"').strip("'") or None
    except FileNotFoundError:
        return None
    return None


def load_api_key() -> str:
    """读取 API 密钥；缺失时给出安全的配置提示。"""
    key = os.environ.get("MOONSHOT_API_KEY") or _read_key_file(KEY_FILE)
    if not key:
        raise RuntimeError(
            "尚未配置 Kimi API Key。请打开 "
            f"{KEY_FILE}，在 MOONSHOT_API_KEY= 后粘贴密钥。"
        )
    return key


def ask_kimi(prompt: str, model: str = DEFAULT_MODEL) -> str:
    """向 Kimi 发送一轮对话并返回文本回答。"""
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    }
    request = Request(
        API_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {load_api_key()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=120) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Kimi API 返回 HTTP {exc.code}：{detail}") from exc
    except (URLError, RemoteDisconnected, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", str(exc))
        raise RuntimeError(f"无法连接 Kimi API：{reason}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("Kimi API 返回了无法解析的 JSON。") from exc

    try:
        content = result["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"Kimi API 返回格式异常：{result}") from exc

    if not isinstance(content, str):
        raise RuntimeError("Kimi API 的回答不是文本内容。")
    return content


def main() -> int:
    parser = argparse.ArgumentParser(description="调用 Kimi API")
    parser.add_argument("prompt", nargs="*", help="要发送给 Kimi 的问题")
    parser.add_argument(
        "--model",
        default=os.environ.get("KIMI_MODEL", DEFAULT_MODEL),
        help=f"模型名称（默认：{DEFAULT_MODEL}）",
    )
    args = parser.parse_args()

    prompt = " ".join(args.prompt).strip()
    if not prompt:
        prompt = input("你：").strip()
    if not prompt:
        print("问题不能为空。", file=sys.stderr)
        return 2

    try:
        print(ask_kimi(prompt, args.model))
    except RuntimeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
