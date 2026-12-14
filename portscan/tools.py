"""工具层：iFinD MCP 四类数据获取 + 返回解析。

解析原则：只做字段抽取，不做任何数值计算（计算统一在 calc.py）。
解析失败即抛 MCPError('E_PARSE')，不做猜测式补全。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

from .mcp_client import MCPClient, MCPError
from .models import EventItem, Finance, Flow, Notice, Quote, Sector

_NUM_RE = re.compile(r"^-?[\d,]+(\.\d+)?$")


def to_float(value) -> float | None:
    """把接口返回的数值字符串转为 float，支持 万/亿 单位与千分位。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("%", "")
    if text in ("", "-", "--", "—", "None", "nan"):
        return None
    for unit, scale in (("万亿", 1e12), ("亿", 1e8), ("万", 1e4)):
        if text.endswith(unit):
            core = text[: -len(unit)].strip()
            try:
                return float(core) * scale
            except ValueError:
                return None
    if _NUM_RE.match(text):
        return float(text)
    try:
        return float(text)
    except ValueError:
        return None


def parse_markdown_table(md: str) -> list[dict[str, str]]:
    """解析 Markdown 表格为 [{列名: 值}]，支持同一段文本内的多张表。

    接口常在一次回答里返回多张列数不同的表（如「报告期」小表 + 指标表），
    因此遇到分隔行时以紧邻的上一行为该表表头，空行/非表格行结束当前表。
    """
    out: list[dict[str, str]] = []
    header: list[str] | None = None
    pending: list[list[str]] = []

    def flush() -> None:
        nonlocal header, pending
        if header is None and len(pending) >= 2:
            header = pending[0]
            for row in pending[1:]:
                out.append(dict(zip(header, row)))
        header = None
        pending = []

    for line in md.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            flush()
            continue
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c or "") for c in cells):
            if pending:
                header = pending.pop()
            continue
        if header is None:
            pending.append(cells)
        else:
            out.append(dict(zip(header, cells)))
    flush()
    return out


def _pick(row: dict[str, str], *keywords: str) -> str | None:
    """按列名关键词模糊取值（接口列名带单位后缀，无法精确匹配）。"""
    for key, val in row.items():
        for kw in keywords:
            if kw in key:
                return val
    return None


def _business_check(text: str) -> dict:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MCPError("E_PARSE", f"业务返回非 JSON：{text[:80]}") from exc
    if isinstance(payload, dict) and payload.get("code") not in (None, 1):
        msg = str(payload.get("msg") or "")
        if "限流" in msg or "额度" in msg or "频繁" in msg:
            raise MCPError("E_RATE_LIMIT", msg)
        raise MCPError("E_NO_DATA", msg or "接口未返回数据")
    return payload


# ---------------- 行情快照 ----------------
QUOTE_INDICATORS = "最新价,涨跌幅,换手率,市盈率TTM,市净率"


def fetch_quotes(client: MCPClient, codes: list[str]) -> dict[str, Quote]:
    """批量取最新快照。返回 {code: Quote}，缺失标的不会出现。"""
    if not codes:
        return {}
    text = client.call_tool("stock_highfreq_quotes", {
        "symbols": ",".join(codes[:10]),
        "data_mode": "real_time",
        "indicators": QUOTE_INDICATORS,
    })
    payload = _business_check(text)
    tables = (payload.get("data") or {}).get("tables") or []
    if len(tables) < 2:
        return {}
    header = tables[0]
    idx = {name: i for i, name in enumerate(header)}
    out: dict[str, Quote] = {}
    for row in tables[1:]:
        if len(row) < len(header):
            continue
        code = str(row[idx.get("证券代码", 0)]).strip()
        quote = Quote(
            price=to_float(row[idx["最新价"]]) if "最新价" in idx else None,
            change_pct=to_float(row[idx["涨跌幅"]]) if "涨跌幅" in idx else None,
            turnover=to_float(row[idx["换手率"]]) if "换手率" in idx else None,
            pe_ttm=to_float(row[idx["市盈率TTM"]]) if "市盈率TTM" in idx else None,
            pb=to_float(row[idx["市净率"]]) if "市净率" in idx else None,
            time=str(row[idx["time"]]).strip() if "time" in idx else "",
            name=str(row[idx["证券简称"]]).strip() if "证券简称" in idx else "",
        )
        out[code] = quote
    return out


# ---------------- 资金流向 ----------------
def fetch_flow(client: MCPClient, code: str) -> Flow:
    text = client.call_tool("get_security_indicators", {
        "market": "A股",
        "query": f"{code} 最新交易日 主力净流入额 主动买入特大单金额 成交额",
    })
    payload = _business_check(text)
    answer = (payload.get("data") or {}).get("answer") or ""
    rows = parse_markdown_table(answer)
    if not rows:
        raise MCPError("E_NO_DATA", "资金流向无返回数据")
    row = rows[0]
    flow = Flow(
        main_net_inflow=to_float(_pick(row, "主力净流入")),
        super_large_inflow=to_float(_pick(row, "特大单")),
        amount=to_float(_pick(row, "成交额")),
    )
    if flow.main_net_inflow is None and flow.amount is None:
        raise MCPError("E_NO_DATA", "资金流向字段缺失")
    return flow


# ---------------- 最新公告 ----------------
def fetch_notices(client: MCPClient, name: str, code: str,
                  start: str, end: str, size: int = 5) -> list[Notice]:
    query_name = name or code
    text = client.call_tool("search_notice", {
        "query": f"{query_name} 最新公告",
        "time_start": start,
        "time_end": end,
        "size": size,
    })
    payload = _business_check(text)
    data = payload.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            return []  # 语义检索无命中时返回说明性文本
    if not isinstance(data, list):
        return []
    notices: list[Notice] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        title = str(item.get("公告标题") or "").strip()
        if not title or title in seen:
            continue
        seen.add(title)
        if "：" in title:
            title = title.split("：", 1)[1]
        notices.append(Notice(
            title=title,
            date=str(item.get("日期") or "").strip(),
            snippet=str(item.get("公告片段内容") or "").strip(),
        ))
    return notices


# ---------------- 减持/解禁/诉讼专项事件 ----------------
def _clean(value: str | None) -> str:
    return str(value or "").strip().strip("\t").strip()


def fetch_events(client: MCPClient, code: str) -> list[EventItem]:
    """调用 get_stock_events，解析三类表：诉讼概况 / 解禁与违规 / 逐日统计。

    返回去重后的事件列表；全部为空时返回 []（视为"未检索到"）。
    """
    text = client.call_tool("get_stock_events", {
        "query": f"{code} 近3个月 减持 解禁 诉讼 仲裁 立案 处罚",
    })
    payload = _business_check(text)
    answer = (payload.get("data") or {}).get("answer") or ""
    items: list[EventItem] = []
    seen: set[tuple[str, str, str]] = set()

    def add(category: str, date: str, detail: str) -> None:
        key = (category, date, detail[:80])
        if detail and key not in seen:
            seen.add(key)
            items.append(EventItem(category=category, date=date, detail=detail[:200]))

    for block in re.split(r"\n\s*\n", answer):
        if "|" not in block:
            continue
        for row in parse_markdown_table(block):
            if "诉讼概况" in row:
                add("诉讼", "", _clean(row.get("诉讼概况")))
                continue
            if "（区间）限售解禁日期" in row:
                date = _clean(row.get("（区间）限售解禁日期"))
                restricted = _clean(row.get("减持是否受限"))
                if date:
                    add("解禁", date, f"限售解禁，减持是否受限：{restricted or '未标注'}")
                action = _clean(row.get("违规行为"))
                if action:
                    parts = [action]
                    for col in ("违规类型", "处分类型", "处罚金额（单位：万元）"):
                        val = _clean(row.get(col))
                        if val:
                            parts.append(f"{col.replace('（单位：万元）', '')}：{val} 万元"
                                         if col.endswith("万元）") else f"{col}：{val}")
                    add("违规处罚", "", "；".join(parts))
                continue
            if "区间诉讼次数" in row:
                date = _clean(row.get("日期"))
                suits = to_float(row.get("区间诉讼次数"))
                amount = to_float(row.get("区间诉讼涉案金额（单位：元）"))
                if suits:
                    detail = f"当日诉讼 {int(suits)} 次"
                    if amount:
                        detail += f"，涉案金额 {amount / 1e4:.2f} 万元"
                    add("诉讼", date, detail)
                fines = to_float(row.get("区间违规处罚次数"))
                if fines:
                    add("违规处罚", date, f"当日违规处罚 {int(fines)} 次")
    return items[:10]


# ---------------- 财务指标（V1.2） ----------------
def _fmt_date(raw: str | None) -> str:
    text = _clean(raw)
    if re.fullmatch(r"\d{8}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def fetch_finance(client: MCPClient, name: str, code: str) -> Finance:
    """取最新报告期核心财务指标；接口返回 Markdown 表格，缺失字段为制表符占位。"""
    query_name = name or code
    text = client.call_tool("get_stock_financials", {
        "query": f"{query_name} 最新报告期 报告期日期 营业收入 营业收入同比增长率 净利润 "
                 f"净利润同比增长率 净资产收益率ROE 资产负债率 销售毛利率",
    })
    payload = _business_check(text)
    answer = (payload.get("data") or {}).get("answer") or ""
    rows = parse_markdown_table(answer)
    if not rows:
        raise MCPError("E_NO_DATA", "财务指标无返回数据")
    # 接口会先返回一张「定期报告最新报告期」小表，再返回指标表，按列特征定位
    date_row = next((r for r in rows if "定期报告最新报告期" in r), None)
    metric_row = next((r for r in rows if any(
        k in r for k in ("营业收入（单位：元）", "净利润（单位：元）",
                         "净资产收益率ROE（单位：%）"))), None)
    if metric_row is None:
        raise MCPError("E_NO_DATA", "财务指标字段缺失")
    row = metric_row
    fin = Finance(
        report_date=_fmt_date((date_row or {}).get("定期报告最新报告期")
                              or row.get("日期")),
        revenue=to_float(row.get("营业收入（单位：元）")),
        revenue_yoy=to_float(row.get("营业收入(同比增长率)（单位：%）")),
        net_profit=to_float(row.get("净利润（单位：元）")),
        net_profit_yoy=to_float(row.get("净利润(同比增长率)（单位：%）")),
        roe=to_float(row.get("净资产收益率ROE（单位：%）")),
        debt_ratio=to_float(row.get("资产负债率（单位：%）")),
        gross_margin=to_float(row.get("销售毛利率（单位：%）")),
    )
    if fin.revenue is None and fin.net_profit is None and fin.roe is None:
        raise MCPError("E_NO_DATA", "财务指标字段缺失")
    if not fin.report_date:
        # 语义检索偶发不返回报告期小表，单独补一次窄查询（仅一次，失败不影响指标）
        try:
            extra = client.call_tool("get_stock_financials", {
                "query": f"{query_name} 定期报告最新报告期",
            })
            extra_rows = parse_markdown_table(
                (_business_check(extra).get("data") or {}).get("answer") or "")
            date_row = next((r for r in extra_rows if "定期报告最新报告期" in r), None)
            if date_row:
                fin.report_date = _fmt_date(date_row.get("定期报告最新报告期"))
        except MCPError:
            pass
    return fin


# ---------------- 公司概况：所属行业 + 业绩预告（V1.2） ----------------
def fetch_profile(client: MCPClient, name: str, code: str) -> tuple[str, list[EventItem]]:
    """一次调用同时取「所属申万一级行业」与「业绩预告」；返回 (industry, forecast_events)。"""
    query_name = name or code
    text = client.call_tool("get_stock_summary", {
        "query": f"{query_name} 业绩预告 所属行业",
    })
    payload = _business_check(text)
    data = payload.get("data")
    if isinstance(data, dict):
        data = data.get("answer") or ""
    if not isinstance(data, str):
        raise MCPError("E_PARSE", "股票摘要返回结构异常")

    industry = ""
    items: list[EventItem] = []
    seen: set[tuple[str, str]] = set()
    for block in re.split(r"\n\s*\n", data):
        for row in parse_markdown_table(block):
            if "所属申万行业" in row or "所属同花顺行业" in row:
                raw = _clean(row.get("所属申万行业")) or _clean(row.get("所属同花顺行业"))
                if raw:
                    industry = raw.split("--")[0].strip()
            if "业绩预告类型" not in row:
                continue
            ftype = _clean(row.get("业绩预告类型"))
            if not ftype:
                continue
            date = _fmt_date(row.get("业绩预告日期"))
            if date and date < (datetime.now() - timedelta(days=730)).strftime("%Y-%m-%d"):
                continue  # 超过两年的历史预告不再作为「专项事件」展示
            key = (ftype, date)
            if key in seen:
                continue
            seen.add(key)
            parts = [f"类型：{ftype}"]
            pct = _clean(row.get("预告净利润变动幅度(%)"))
            if pct:
                parts.append(f"净利润变动幅度 {pct}%")
            low = to_float(row.get("预告净利润下限"))
            high = to_float(row.get("预告净利润上限"))
            if low is not None and high is not None:
                parts.append(f"预告净利润 {low / 1e8:.2f}-{high / 1e8:.2f} 亿元")
            items.append(EventItem(category="业绩预告", date=date,
                                   detail="；".join(parts)[:200]))
    return industry, items[:2]


# ---------------- 板块行情（V1.2） ----------------
def fetch_sector_quote(client: MCPClient, industry: str) -> Sector:
    """按申万一级行业名匹配行业指数，取当日涨跌幅；指数名不存在时回退行业名。"""
    if not industry:
        raise MCPError("E_NO_DATA", "未获取到所属行业")
    text = client.call_tool("security_highfreq_quotes", {
        "market": "指数",
        "symbols": f"{industry}指数,{industry}",
        "indicators": "最新价,涨跌幅",
        "data_mode": "real_time",
    })
    payload = _business_check(text)
    tables = (payload.get("data") or {}).get("tables") or []
    if len(tables) < 2:
        raise MCPError("E_NO_DATA", f"未获取到「{industry}」板块行情")
    header = tables[0]
    idx = {name: i for i, name in enumerate(header)}
    fallback: Sector | None = None
    for row in tables[1:]:
        if len(row) < len(header):
            continue
        index_name = str(row[idx.get("证券简称", 1)]).strip()
        sector = Sector(
            industry=industry,
            change_pct=to_float(row[idx["涨跌幅"]]) if "涨跌幅" in idx else None,
            index_name=index_name,
            time=str(row[idx["time"]]).strip() if "time" in idx else "",
        )
        if sector.change_pct is None:
            continue
        if index_name.endswith("指数"):
            return sector
        fallback = fallback or sector
    if fallback:
        return fallback
    raise MCPError("E_NO_DATA", f"「{industry}」板块涨跌幅缺失")
