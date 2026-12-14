"""风险信号规则引擎（PRD §4.3.4 R1-R7）。

只输出"公开信息提示"，不输出风险等级、不做严重性排序、不给行动建议。
规则按诊断模式裁剪：短线看价格/资金/事件，基本面看公告/估值/事件。
"""
from __future__ import annotations

from .models import DimStatus, Mode, Risk, StockResult

RISK_KEYWORDS = (
    "减持", "解禁", "诉讼", "仲裁", "立案", "处罚", "问询", "警示",
    "违规", "亏损", "预亏", "质押", "担保", "退市", "风险提示",
    "终止", "延期", "商誉减值",
)

MODE_RULES: dict[str, set[str]] = {
    Mode.FULL.value: {"R1", "R2", "R3", "R4", "R5", "R6", "R7"},
    Mode.SHORT.value: {"R1", "R2", "R5", "R6", "R7"},
    Mode.FUNDAMENTAL.value: {"R3", "R4", "R5", "R6", "R7"},
}


def evaluate(result: StockResult, mode: str = Mode.FULL.value) -> list[Risk]:
    allowed = MODE_RULES.get(mode, MODE_RULES[Mode.FULL.value])
    risks: list[Risk] = []
    quote = result.quote

    # R1 价格异动
    if "R1" in allowed and quote.change_pct is not None and abs(quote.change_pct) >= 5:
        risks.append(Risk(
            rule="R1 价格异动", level="关注",
            message=f"当日涨跌幅 {quote.change_pct:.2f}%，波动较大",
            evidence=f"行情快照（{quote.time or '—'}）",
        ))

    # R2 主力净流出
    flow = result.flow
    if "R2" in allowed and flow.main_net_inflow is not None and flow.main_net_inflow < 0 and flow.amount:
        ratio = abs(flow.main_net_inflow) / flow.amount * 100
        if ratio >= 10:
            risks.append(Risk(
                rule="R2 主力净流出", level="关注",
                message=f"主力资金净流出 {abs(flow.main_net_inflow) / 1e8:.2f} 亿元，占成交额 {ratio:.1f}%",
                evidence="资金流向（最新交易日）",
            ))

    # R3 公告关键词
    hits = [n for n in result.notices if any(k in n.title for k in RISK_KEYWORDS)]
    if "R3" in allowed:
        for notice in hits[:3]:
            keyword = next(k for k in RISK_KEYWORDS if k in notice.title)
            risks.append(Risk(
                rule="R3 公告关键词", level="提示",
                message=f"近期公告涉及「{keyword}」：{notice.title}（{notice.date or '日期缺失'}）",
                evidence="最新公告（近 90 天）",
            ))

    # R4 估值异常
    if "R4" in allowed and quote.pe_ttm is not None and (quote.pe_ttm <= 0 or quote.pe_ttm > 100):
        desc = "为负（亏损）" if quote.pe_ttm <= 0 else f"为 {quote.pe_ttm:.1f}，处于非常规区间"
        risks.append(Risk(
            rule="R4 估值异常", level="提示",
            message=f"PE(TTM) {desc}",
            evidence="行情快照",
        ))

    # R5 数据不足
    missing = []
    if quote.price is None:
        missing.append("行情")
    if "R2" in allowed and flow.main_net_inflow is None:
        missing.append("资金")
    if "R3" in allowed and result.dim_status.get("最新公告") == DimStatus.FAILED.value:
        missing.append("公告")
    if result.dim_status.get("风险事件") == DimStatus.FAILED.value:
        missing.append("事件")
    if missing:
        risks.append(Risk(
            rule="R5 数据不足", level="提示",
            message=f"{'、'.join(missing)}数据缺失，相关规则未参与判定",
            evidence="—",
        ))

    # R6 诉讼 / 违规处罚
    if "R6" in allowed:
        for event in [e for e in result.events if e.category in ("诉讼", "违规处罚")][:2]:
            risks.append(Risk(
                rule=f"R6 {event.category}", level="关注",
                message=event.detail,
                evidence=f"事件数据（{event.date or '区间内'}）",
            ))

    # R7 解禁 / 减持受限
    if "R7" in allowed:
        for event in [e for e in result.events if e.category == "解禁"][:2]:
            risks.append(Risk(
                rule="R7 限售解禁", level="提示",
                message=f"存在限售解禁信息（{event.date or '日期未标注'}）：{event.detail}",
                evidence="事件数据",
            ))
    return risks
