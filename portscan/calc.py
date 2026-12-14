"""持仓计算引擎：输入校验、代码归一化、盈亏与持仓结构计算（口径见 PRD §4.5）。"""
from __future__ import annotations

import re

from .models import Calc, Holding, StockResult, TaskSummary

_CODE_RE = re.compile(r"^(\d{6})(?:\.(SZ|SH|BJ|HK|US))?$", re.IGNORECASE)
MAX_ROWS = 10
MAX_COST = 100000.0
MAX_SHARES = 100_000_000


def normalize_code(raw: str) -> tuple[str | None, str | None]:
    """归一化为同花顺代码；返回 (code, error)。"""
    text = str(raw or "").strip().upper()
    if not text:
        return None, "股票代码不能为空"
    if text.endswith((".HK", ".US")):
        return None, "V1.0 仅支持 A 股（沪/深/北）"
    m = _CODE_RE.match(text)
    if not m:
        return None, "代码格式错误，应为 6 位数字（如 000001 或 000001.SZ）"
    digits, suffix = m.group(1), m.group(2)
    if suffix in ("HK", "US"):
        return None, "V1.0 仅支持 A 股（沪/深/北）"
    if suffix in (None, ""):
        if digits.startswith("6"):
            suffix = "SH"
        elif digits.startswith(("4", "8")):
            suffix = "BJ"
        else:
            suffix = "SZ"
    return f"{digits}.{suffix}", None


def parse_rows(rows: list[dict]) -> tuple[list[Holding], dict[int, str]]:
    """校验并转换录入行；返回 (holdings, {行号: 错误信息})。行号从 1 开始。"""
    holdings: list[Holding] = []
    errors: dict[int, str] = {}
    seen: set[str] = set()

    valid_rows = [r for r in rows if any(str(v).strip() for v in r.values())]
    if not valid_rows:
        errors[0] = "请至少录入 1 只标的"
        return holdings, errors
    if len(valid_rows) > MAX_ROWS:
        errors[0] = f"单次最多 {MAX_ROWS} 只标的"
        return holdings, errors

    for idx, row in enumerate(valid_rows, start=1):
        code, code_err = normalize_code(row.get("股票代码"))
        if code_err:
            errors[idx] = code_err
            continue
        try:
            cost = float(str(row.get("持仓成本价（元）", row.get("持仓成本价", ""))).strip())
        except (TypeError, ValueError):
            errors[idx] = "成本价需为数字"
            continue
        if not (0 < cost <= MAX_COST):
            errors[idx] = f"成本价需在 0-{MAX_COST:,.0f} 之间"
            continue
        if len(str(cost).split(".")[-1]) > 3 and "." in str(cost):
            errors[idx] = "成本价最多 3 位小数"
            continue
        shares_raw = str(row.get("持仓数量（股）", row.get("持仓数量", ""))).strip()
        try:
            shares_f = float(shares_raw)
        except (TypeError, ValueError):
            errors[idx] = "持仓数量需为整数"
            continue
        if shares_f != int(shares_f) or not (0 < shares_f <= MAX_SHARES):
            errors[idx] = "持仓数量需为 1-100,000,000 的整数"
            continue
        if code in seen:
            errors[idx] = "代码重复，已保留首次出现的行"
            continue
        seen.add(code)
        holdings.append(Holding(code=code, cost=cost, shares=int(shares_f)))
    return holdings, errors


def compute(results: list[StockResult]) -> TaskSummary:
    """按 §4.5 口径计算单只市值/盈亏/结构占比与集中度，直接写入 result.calc。"""
    for r in results:
        price = r.quote.price
        if price is None or price <= 0:
            r.calc = Calc()
            continue
        mv = price * r.holding.shares
        pnl = (price - r.holding.cost) * r.holding.shares
        r.calc = Calc(
            market_value=round(mv, 2),
            pnl=round(pnl, 2),
            pnl_pct=round((price - r.holding.cost) / r.holding.cost * 100, 2),
        )

    valued = [r for r in results if r.calc.market_value is not None]
    total = sum(r.calc.market_value for r in valued) if valued else None
    summary = TaskSummary(total_market_value=round(total, 2) if total is not None else None)
    if total:
        for r in valued:
            r.calc.weight = round(r.calc.market_value / total * 100, 2)
        top = sorted((r.calc.weight for r in valued), reverse=True)[:3]
        summary.top3_concentration = round(sum(top), 2)
        summary.total_pnl = round(sum(r.calc.pnl for r in valued), 2)
    return summary
