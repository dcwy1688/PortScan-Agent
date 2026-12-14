"""本地大模型客户端：LM Studio（OpenAI 兼容），仅用于报告综述的流式生成。"""
from __future__ import annotations

import json

import requests

from .config import Config

SYSTEM_PROMPT = (
    "你是证券持仓信息的客观汇总助手。规则：\n"
    "1. 只能使用用户消息中明确给出的事实，禁止补充、推测、编造任何数据；\n"
    "2. 禁止给出买入、卖出、加仓、减仓、仓位比例、目标价、择时等投资建议；\n"
    "3. 禁止预测股价涨跌或承诺收益；\n"
    "4. 禁止使用“建议”“应当”“可以买入”“值得关注”“风险等级”等措辞；\n"
    "5. 仅输出中性的事实串联，不得复述未经给出的数值。"
)


class LLMError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def stream_report(cfg: Config, prompt: str):
    """流式返回综述文本片段；失败抛 LLMError('E_LLM_UNAVAILABLE')。"""
    payload = {
        "model": cfg.llm_model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "stream": True,
        "temperature": 0.2,
        "max_tokens": 700,
    }
    try:
        resp = requests.post(
            f"{cfg.llm_base_url}/chat/completions",
            json=payload,
            stream=True,
            timeout=(3, 60),
        )
    except requests.RequestException as exc:
        raise LLMError("E_LLM_UNAVAILABLE", f"本地模型服务连接失败：{type(exc).__name__}") from exc

    if resp.status_code != 200:
        raise LLMError("E_LLM_UNAVAILABLE", f"本地模型服务返回 HTTP {resp.status_code}")

    try:
        # 不能用 decode_unicode=True：LM Studio 的 SSE 响应头不带 charset，
        # requests 会按 RFC 默认的 ISO-8859-1 解码，导致中文变成乱码（UTF-8 字节被按 Latin-1 解读）
        for raw in resp.iter_lines(decode_unicode=False):
            if not raw:
                continue
            line = raw.decode("utf-8", errors="replace")
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = (choices[0].get("delta") or {}).get("content")
            if delta:
                yield delta
    except requests.RequestException as exc:
        raise LLMError("E_LLM_UNAVAILABLE", f"模型输出中断：{type(exc).__name__}") from exc
    finally:
        resp.close()
