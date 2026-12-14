"""公告原文 RAG（V1.2）：本地字符级 TF-IDF 向量化 + 余弦检索 + 溯源片段。

设计边界：
- 只在本地内存中构建索引，不引入任何云端 embedding 服务；
- 输入为 `search_notice` 返回的公告原文节选（公开信息），不做任何改写；
- 检索用固定风险语义查询词，命中后返回原文片段与来源编号，供报告标注「[n]」溯源。
"""
from __future__ import annotations

import math
import re

from .models import Notice, NoticePassage

# 固定检索意图：与风险规则 R3/R6/R7 的关键词保持同源，避免模型自行发挥
RAG_QUERY = ("减持 解禁 诉讼 仲裁 立案 处罚 违规 风险提示 业绩预告 业绩快报 亏损 "
             "关联交易 担保 质押 商誉 退市 问询 终止 延期")

# 展示用关键词（比二元组更可读），与 RAG_QUERY 保持同源
KEYWORDS = tuple(RAG_QUERY.split())

_TOKEN_RE = re.compile(r"[\u4e00-\u9fa5]+|[A-Za-z0-9]+")


def _tokens(text: str) -> list[str]:
    """中文按字符二元组切分（无需分词词典），英文/数字按词切分。"""
    out: list[str] = []
    for part in _TOKEN_RE.findall(text or ""):
        if part.isascii():
            out.append(part.lower())
        elif len(part) == 1:
            out.append(part)
        else:
            out.extend(part[i:i + 2] for i in range(len(part) - 1))
    return out


def _vector(tokens: list[str], df: dict[str, int], total: int) -> dict[str, float]:
    tf: dict[str, int] = {}
    for token in tokens:
        tf[token] = tf.get(token, 0) + 1
    return {
        token: (1 + math.log(count)) * (math.log((1 + total) / (1 + df.get(token, 0))) + 1)
        for token, count in tf.items()
    }


def _cosine(left: dict[str, float], right: dict[str, float]) -> float:
    common = set(left) & set(right)
    if not common:
        return 0.0
    dot = sum(left[t] * right[t] for t in common)
    lnorm = math.sqrt(sum(v * v for v in left.values()))
    rnorm = math.sqrt(sum(v * v for v in right.values()))
    return dot / (lnorm * rnorm) if lnorm and rnorm else 0.0


def _excerpt(text: str, matched: list[str], width: int = 60) -> str:
    clean = re.sub(r"\s+", " ", text or "").strip()
    if not clean:
        return ""
    pos = -1
    for token in matched:
        if len(token) < 2:
            continue
        pos = clean.find(token)
        if pos >= 0:
            break
    if pos < 0:
        return clean[:width * 2] + ("…" if len(clean) > width * 2 else "")
    start = max(0, pos - width)
    end = min(len(clean), pos + width)
    return ("…" if start else "") + clean[start:end] + ("…" if end < len(clean) else "")


def retrieve(notices: list[Notice], query: str = RAG_QUERY,
             top_k: int = 3, min_score: float = 0.03) -> list[NoticePassage]:
    """返回与风险语义最相关的公告原文片段（含来源编号），无命中返回空列表。"""
    docs = [(idx, n) for idx, n in enumerate(notices, start=1) if n.snippet or n.title]
    if not docs:
        return []
    query_tokens = _tokens(query)
    if not query_tokens:
        return []

    tokenized = [_tokens(f"{n.title} {n.snippet}") for _, n in docs]
    df: dict[str, int] = {}
    for tokens in tokenized:
        for token in set(tokens):
            df[token] = df.get(token, 0) + 1

    total = len(docs)
    query_vec = _vector(query_tokens, df, total)
    passages: list[NoticePassage] = []
    for (idx, notice), tokens in zip(docs, tokenized):
        doc_vec = _vector(tokens, df, total)
        score = _cosine(query_vec, doc_vec)
        if score < min_score:
            continue
        matched = sorted({t for t in query_tokens if len(t) >= 2 and t in doc_vec})
        text = f"{notice.title} {notice.snippet}"
        terms = [k for k in KEYWORDS if k in text]
        title_terms = [k for k in KEYWORDS if k in notice.title]
        if title_terms:  # 标题命中风险语义的词优先，避免被正文长片段稀释
            score = min(1.0, score + 0.05 * len(title_terms))
        passages.append(NoticePassage(
            notice_id=idx,
            title=notice.title,
            date=notice.date,
            excerpt=_excerpt(notice.snippet or notice.title, terms or matched),
            keywords="、".join(terms[:5]),
            score=round(score, 3),
        ))
    passages.sort(key=lambda p: p.score, reverse=True)
    return passages[:top_k]
