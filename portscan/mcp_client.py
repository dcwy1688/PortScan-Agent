"""MCP Streamable HTTP 客户端（JSON-RPC 2.0）。

仅实现 V1.0 所需能力：initialize 建会话、tools/call 调用工具。
错误统一抛 MCPError，由工具层映射为 PRD §10.3 的错误码。
"""
from __future__ import annotations

import json
import threading
import time

import requests


class MCPError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class RateLimiter:
    """进程内全局调用闸门：同一时刻任意工具调用间隔 >= min_interval 秒。"""

    def __init__(self, min_interval: float = 0.6) -> None:
        self._lock = threading.Lock()
        self._min = min_interval
        self._last = 0.0

    def wait(self) -> None:
        with self._lock:
            gap = time.monotonic() - self._last
            if gap < self._min:
                time.sleep(self._min - gap)
            self._last = time.monotonic()


class MCPClient:
    def __init__(self, url: str, token: str, timeout: tuple[int, int] = (5, 20),
                 limiter: RateLimiter | None = None) -> None:
        self.url = url
        self.token = token
        self.timeout = timeout
        self.limiter = limiter or RateLimiter()
        self._session_id: str | None = None
        self._rid = 0
        self._lock = threading.Lock()

    # ---------- 传输层 ----------
    @property
    def _headers(self) -> dict[str, str]:
        h = {
            "Authorization": self.token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    @staticmethod
    def _decode(resp: requests.Response) -> dict:
        if "text/event-stream" in resp.headers.get("Content-Type", ""):
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if not payload:
                        continue
                    try:
                        return json.loads(payload)
                    except json.JSONDecodeError:
                        continue
            raise MCPError("E_PARSE", "SSE 响应中未找到有效数据")
        try:
            return resp.json()
        except ValueError as exc:
            raise MCPError("E_PARSE", f"响应非 JSON：{resp.text[:120]}") from exc

    def _post(self, payload: dict) -> requests.Response:
        self.limiter.wait()
        try:
            resp = requests.post(self.url, headers=self._headers, json=payload,
                                 timeout=self.timeout)
        except requests.Timeout as exc:
            raise MCPError("E_TIMEOUT", "接口调用超时") from exc
        except requests.RequestException as exc:
            raise MCPError("E_TIMEOUT", f"网络异常：{type(exc).__name__}") from exc
        if resp.status_code in (401, 403):
            raise MCPError("E_AUTH_INVALID", "密钥无效或已过期")
        if resp.status_code == 429:
            raise MCPError("E_RATE_LIMIT", "接口调用受限，请稍后重试")
        if resp.status_code >= 400:
            raise MCPError("E_PARSE", f"HTTP {resp.status_code}")
        return resp

    def connect(self) -> None:
        with self._lock:
            if self._session_id:
                return
            self._rid += 1
            resp = self._post({
                "jsonrpc": "2.0", "id": self._rid, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "portscan-agent", "version": "1.0"},
                },
            })
            data = self._decode(resp)
            if "error" in data:
                raise MCPError("E_AUTH_INVALID", str(data["error"].get("message", "初始化失败")))
            self._session_id = resp.headers.get("Mcp-Session-Id")
            if self._session_id:
                try:
                    requests.post(
                        self.url,
                        headers=self._headers,
                        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                        timeout=self.timeout,
                    )
                except requests.RequestException:
                    pass

    # ---------- 协议层 ----------
    def call_tool(self, name: str, arguments: dict) -> str:
        """调用工具并返回 content[0].text（未做业务解析）。"""
        for attempt in range(2):
            self.connect()
            with self._lock:
                self._rid += 1
                rid = self._rid
            resp = self._post({
                "jsonrpc": "2.0", "id": rid, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            data = self._decode(resp)
            if "error" in data:
                err = data["error"]
                msg = str(err.get("message", "工具调用失败"))
                if "session" in msg.lower() and attempt == 0:
                    self._session_id = None
                    continue
                if err.get("code") == -32602:
                    raise MCPError("E_PARSE", f"参数不合法：{msg}")
                raise MCPError("E_PARSE", msg)
            try:
                return data["result"]["content"][0]["text"]
            except (KeyError, IndexError, TypeError) as exc:
                raise MCPError("E_PARSE", "工具返回结构异常") from exc
        raise MCPError("E_PARSE", "工具调用失败")
