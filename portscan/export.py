"""报告导出（V1.1）：生成脱敏或含明细的 Markdown 报告。"""
from __future__ import annotations

from .models import Dim, StockResult


def _fmt(value: float | None, digits: int = 2, suffix: str = "") -> str:
    return f"{value:,.{digits}f}{suffix}" if value is not None else "—"


def _fmt_signed(value: float | None, digits: int = 2, suffix: str = "") -> str:
    return f"{value:+,.{digits}f}{suffix}" if value is not None else "—"


def build_markdown(runner, masked: bool = True) -> str:
    lines: list[str] = []
    lines.append("# 持仓诊断报告（公开信息汇总）\n")
    lines.append(f"- 生成时间：{runner.created_at:%Y-%m-%d %H:%M:%S}")
    lines.append(f"- 诊断模式：{runner.mode}")
    lines.append(f"- 标的数量：{len(runner.results)}")
    lines.append("- 数据来源：同花顺 iFinD；盈亏与结构占比为本地计算")
    if masked:
        lines.append("- **本报告已脱敏**：成本价、持仓数量、市值与盈亏金额已隐藏，仅保留比例类指标")
    else:
        lines.append("- **本报告含持仓明细，请勿外传**")
    lines.append("")
    lines.append("> 本内容仅为公开信息汇总，不构成任何投资建议；数据可能存在延迟，"
                 "投资决策请以官方披露为准，投资有风险，入市需谨慎。\n")

    s = runner.summary
    lines.append("## 组合概览\n")
    if masked:
        lines.append("- 持仓总市值：—（已脱敏）")
        lines.append("- 总浮动盈亏：—（已脱敏）")
    else:
        lines.append(f"- 持仓总市值：{_fmt(s.total_market_value, suffix=' 元')}")
        lines.append(f"- 总浮动盈亏：{_fmt_signed(s.total_pnl, suffix=' 元')}")
    lines.append(f"- 前三大重仓集中度：{_fmt(s.top3_concentration, suffix='%')}")
    lines.append("- 口径：成本价为用户输入买入均价，不复权、不含交易费用；"
                 "结构占比分母为持仓总市值（不含现金）\n")

    for r in runner.results:
        lines.extend(_stock_section(r, masked))

    if runner.report_text:
        lines.append("## 诊断综述\n")
        lines.append(runner.report_text.strip())
        lines.append("")

    lines.append("---\n")
    lines.append("本报告由 PortScan Agent（PortfolioScan Agent）本地生成，"
                 "不含任何网络端口扫描能力。")
    return "\n".join(lines)


def _stock_section(r: StockResult, masked: bool) -> list[str]:
    q, c, f = r.quote, r.calc, r.flow
    out = [f"## {r.name or '未知简称'}（{r.holding.code}）\n"]
    if masked:
        out.append(f"- 浮动盈亏：{_fmt_signed(c.pnl_pct, suffix='%')}（金额已脱敏）")
        out.append(f"- 持仓结构占比：{_fmt(c.weight, suffix='%')}")
        out.append("- 成本价 / 持仓数量：—（已脱敏）")
    else:
        out.append(f"- 浮动盈亏：{_fmt_signed(c.pnl, suffix=' 元')}"
                   f"（{_fmt_signed(c.pnl_pct, suffix='%')}）")
        out.append(f"- 成本价 / 现价：{_fmt(r.holding.cost)} / {_fmt(q.price)} 元")
        out.append(f"- 持仓数量：{r.holding.shares:,} 股")
        out.append(f"- 持仓结构占比：{_fmt(c.weight, suffix='%')}")
    out.append(f"- 行情快照：现价 {_fmt(q.price)} 元，涨跌幅 {_fmt_signed(q.change_pct, suffix='%')}，"
               f"换手率 {_fmt(q.turnover, suffix='%')}，PE(TTM) {_fmt(q.pe_ttm)}，PB {_fmt(q.pb)}"
               f"（{q.time or '时间缺失'}）")
    out.append(f"- 资金流向：主力净流入 {_fmt_signed(f.main_net_inflow / 1e8 if f.main_net_inflow is not None else None, suffix=' 亿元')}，"
               f"特大单买入 {_fmt(f.super_large_inflow / 1e8 if f.super_large_inflow is not None else None, suffix=' 亿元')}")

    fin = r.finance
    if fin.report_date:
        out.append(f"- 财务指标（{fin.report_date}）：营业收入 {_fmt(fin.revenue / 1e8 if fin.revenue is not None else None, suffix=' 亿元')}"
                   f"（同比 {_fmt_signed(fin.revenue_yoy, suffix='%')}），净利润 "
                   f"{_fmt(fin.net_profit / 1e8 if fin.net_profit is not None else None, suffix=' 亿元')}"
                   f"（同比 {_fmt_signed(fin.net_profit_yoy, suffix='%')}），ROE {_fmt(fin.roe, suffix='%')}，"
                   f"资产负债率 {_fmt(fin.debt_ratio, suffix='%')}，毛利率 {_fmt(fin.gross_margin, suffix='%')}")
    elif r.dim_status.get("财务指标") == "failed":
        out.append("- 财务指标：数据获取失败")

    if r.sector.industry:
        out.append(f"- 板块联动：所属行业 {r.sector.industry}，板块当日涨跌幅 "
                   f"{_fmt_signed(r.sector.change_pct, suffix='%')}"
                   f"{f'（{r.sector.index_name}）' if r.sector.index_name else ''}")
    elif r.dim_status.get("板块联动") == "failed":
        out.append("- 板块联动：数据获取失败")

    if r.notices:
        out.append("- 最新公告：")
        out.extend(f"  - {n.title}（{n.date or '日期缺失'}）" for n in r.notices[:3])
    else:
        out.append("- 最新公告：近 90 天未检索到相关公开信息")

    if r.notice_passages:
        out.append("- 公告原文要点（本地 RAG 检索，可溯源）：")
        for p in r.notice_passages:
            out.append(f"  - [{p.notice_id}] {p.title}（{p.date or '日期缺失'}）：{p.excerpt}")
    elif r.dim_status.get("最新公告") == "ok":
        out.append("- 公告原文要点：未检索到与风险关键词相关的原文片段")

    if r.events:
        out.append("- 专项事件（减持/解禁/诉讼/业绩预告）：")
        out.extend(f"  - {e.category}｜{e.date or '日期缺失'}｜{e.detail}" for e in r.events[:5])
    else:
        out.append("- 专项事件（减持/解禁/诉讼/业绩预告）：近 3 个月未检索到相关记录")

    if r.risks:
        out.append("- 公开信息提示：")
        out.extend(f"  - [{x.rule}] {x.message}（{x.evidence}）" for x in r.risks)
    else:
        out.append("- 公开信息提示：未命中规则，仅为信息整理，不代表无风险")

    failed = [dim for dim in (Dim.QUOTE.value, Dim.FLOW.value, Dim.NOTICE.value,
                              Dim.EVENTS.value, Dim.FINANCE.value, Dim.SECTOR.value)
              if r.dim_status.get(dim) == "failed"]
    if failed:
        detail = "；".join(f"{dim}：{r.errors.get(dim, ('', ''))[0]}" for dim in failed)
        out.append(f"- ⚠️ 失败维度：{detail}")
    out.append("")
    return out
