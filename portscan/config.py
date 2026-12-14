"""配置层：读取项目根目录 key.md，提供 iFinD MCP 与本地模型参数。

优先级：环境变量 > key.md > 默认值。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_LLM_BASE = "http://localhost:1235/v1"
DEFAULT_LLM_MODEL = "qwen2.5-7b-instruct"
DEFAULT_DS_URL = "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-mcp"
DEFAULT_STOCK_URL = "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-stock-mcp"

TOKEN_RE = re.compile(r"eyJ[A-Za-z0-9_\-\.]{40,}")


class ConfigError(Exception):
    """配置缺失或不可解析（对应 E_CONFIG_MISSING）。"""


@dataclass
class Config:
    token: str
    ds_url: str = DEFAULT_DS_URL
    stock_url: str = DEFAULT_STOCK_URL
    llm_base_url: str = DEFAULT_LLM_BASE
    llm_model: str = DEFAULT_LLM_MODEL
    request_timeout: tuple[int, int] = (5, 20)
    min_call_interval: float = 0.6
    extra: dict = field(default_factory=dict)


def _parse_mcp_servers(text: str) -> dict[str, dict]:
    """从 key.md 中提取 mcpServers JSON 配置块。"""
    start = text.find('"mcpServers"')
    if start == -1:
        return {}
    brace = text.rfind("{", 0, start)
    if brace == -1:
        return {}
    depth = 0
    for idx in range(brace, len(text)):
        ch = text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[brace: idx + 1]).get("mcpServers", {})
                except json.JSONDecodeError:
                    return {}
    return {}


def load_config(path: str | Path | None = None) -> Config:
    root = Path(__file__).resolve().parent.parent
    cfg_path = Path(path) if path else root / "key.md"
    if not cfg_path.exists():
        raise ConfigError(f"未找到配置文件：{cfg_path}")

    text = cfg_path.read_text(encoding="utf-8", errors="ignore")
    m = TOKEN_RE.search(text)
    token = os.environ.get("IFIND_TOKEN") or (m.group(0) if m else "")

    servers = _parse_mcp_servers(text)
    stock_url = (
        os.environ.get("IFIND_STOCK_URL")
        or (servers.get("hexin-ifind-ds-stock-mcp") or {}).get("url")
        or DEFAULT_STOCK_URL
    )
    ds_url = (
        os.environ.get("IFIND_DS_URL")
        or (servers.get("hexin-ifind-ds-mcp") or {}).get("url")
        or DEFAULT_DS_URL
    )

    if not token:
        raise ConfigError("配置中未找到 iFinD 密钥（应为 eyJ 开头的 token）")

    return Config(
        token=token.strip(),
        ds_url=ds_url.strip(),
        stock_url=stock_url.strip(),
        llm_base_url=(os.environ.get("LLM_BASE_URL") or DEFAULT_LLM_BASE).rstrip("/"),
        llm_model=os.environ.get("LLM_MODEL") or DEFAULT_LLM_MODEL,
        extra={"config_path": str(cfg_path), "servers": list(servers.keys())},
    )
