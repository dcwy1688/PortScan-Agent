"""PortScan Agent（PortfolioScan Agent）V1.2 前端入口。

仅本机使用：请以 `--server.address=127.0.0.1` 启动（见 README）。
V1.2 增量：财报指标、公告原文 RAG（可溯源）、业绩预告、持仓板块联动分析。
"""
from __future__ import annotations

import html
import queue

import pandas as pd
import requests
import streamlit as st

from portscan import export
from portscan.cache import Cache
from portscan.calc import parse_rows
from portscan.config import Config, ConfigError, load_config
from portscan.models import (Dim, DimStatus, Mode, StockResult, TaskStatus)
from portscan.storage import Store
from portscan.workflow import TaskRunner

st.set_page_config(page_title="PortScan Agent · 持仓诊断", page_icon="📊", layout="wide")
st.markdown(
    '<style>section[data-testid="stSidebar"]{min-width:430px;max-width:430px;}</style>',
    unsafe_allow_html=True,
)

DISCLAIMER = (
    "本内容仅为公开信息汇总，不构成任何投资建议；数据来源为同花顺 iFinD，可能存在延迟，"
    "投资决策请以官方披露为准，投资有风险，入市需谨慎。"
)

DIM_ORDER = [Dim.QUOTE.value, Dim.CALC.value, Dim.FLOW.value, Dim.NOTICE.value,
             Dim.EVENTS.value, Dim.FINANCE.value, Dim.SECTOR.value, Dim.RISK.value]
COLUMNS = ["股票代码", "持仓成本价（元）", "持仓数量（股）"]
MODE_HINT = {
    Mode.FULL.value: "行情 + 资金 + 公告 RAG + 专项事件 + 财报 + 板块 + 风险规则",
    Mode.SHORT.value: "行情 + 资金 + 专项事件 + 板块（跳过公告与财报）",
    Mode.FUNDAMENTAL.value: "行情 + 公告 RAG + 专项事件 + 财报 + 板块（跳过资金流向）",
}


# ---------------- 基础设施 ----------------
@st.cache_resource
def get_config() -> tuple[Config | None, str | None]:
    try:
        return load_config(), None
    except ConfigError as exc:
        return None, str(exc)


@st.cache_resource
def get_db() -> tuple[Cache | None, Store | None, str | None]:
    try:
        return Cache(), Store(), None
    except Exception as exc:  # 落盘不可用时不阻断诊断，仅关闭缓存/历史
        return None, None, f"{type(exc).__name__}: {exc}"


@st.cache_data(ttl=30, show_spinner=False)
def llm_status(base_url: str) -> bool:
    try:
        resp = requests.get(f"{base_url}/models", timeout=2)
        return resp.status_code == 200
    except requests.RequestException:
        return False


def fmt_num(value: float | None, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{value:,.{digits}f}{suffix}"


def fmt_pct(value: float | None, signed: bool = False) -> str:
    if value is None:
        return "—"
    return f"{value:+,.2f}%" if signed else f"{value:,.2f}%"


def fmt_yi(value: float | None, signed: bool = True) -> str:
    if value is None:
        return "—"
    pattern = "{:+,.2f} 亿元" if signed else "{:,.2f} 亿元"
    return pattern.format(value / 1e8)


def fmt_money(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:+,.2f} 元" if value else "0.00 元"


# ---------------- 报告卡片 ----------------
def dim_note(result: StockResult, dim: str) -> str | None:
    """未采集/失败维度的统一占位说明（诊断模式下各维度不同）。"""
    state = result.dim_status.get(dim)
    if state == DimStatus.FAILED.value:
        return '<div class="muted">⚠️ 数据获取失败，可在卡片下方重试</div>'
    if state != DimStatus.OK.value:
        return '<div class="muted">本模式未采集该维度</div>'
    return None


def render_card(result: StockResult) -> str:
    q, c, f = result.quote, result.calc, result.flow
    pnl_cls = "flat"
    if c.pnl is not None:
        pnl_cls = "up" if c.pnl > 0 else ("down" if c.pnl < 0 else "flat")
    name = html.escape(result.name or "未知简称")
    code = html.escape(result.holding.code)

    flow_note = dim_note(result, Dim.FLOW.value)
    flow_text = (flow_note.replace('<div class="muted">', "").replace("</div>", "")
                 if flow_note else
                 f"主力净流入 {fmt_yi(f.main_net_inflow)} · 特大单买入 "
                 f"{fmt_yi(f.super_large_inflow, False)} · 成交额 {fmt_yi(f.amount, False)}")
    rows = [
        ("浮动盈亏", f'<span class="{pnl_cls}">{fmt_money(c.pnl)}（{fmt_pct(c.pnl_pct, True)}）</span>'),
        ("成本价 / 现价", f"{fmt_num(result.holding.cost)} / {fmt_num(q.price)} 元"),
        ("持仓数量", f"{result.holding.shares:,} 股"),
        ("行情快照", f"涨跌幅 {fmt_pct(q.change_pct, True)} · 换手率 {fmt_pct(q.turnover)} · "
                     f"PE(TTM) {fmt_num(q.pe_ttm)} · PB {fmt_num(q.pb)}"),
        ("资金流向", flow_text),
    ]
    grid = "".join(
        f'<div class="row"><span class="k">{k}</span><span class="v">{v}</span></div>'
        for k, v in rows
    )

    notice_note = dim_note(result, Dim.NOTICE.value)
    if notice_note:
        notice_block = f'<div class="sec"><div class="t">最新公告</div>{notice_note}</div>'
    elif result.notices:
        notices = "".join(
            f'<li>{html.escape(n.title)} <span class="muted">{html.escape(n.date)}</span></li>'
            for n in result.notices[:3]
        )
        notice_block = f'<div class="sec"><div class="t">最新公告</div><ul class="notices">{notices}</ul></div>'
    else:
        notice_block = ('<div class="sec"><div class="t">最新公告</div>'
                        '<div class="muted">近 90 天未检索到相关公开信息</div></div>')

    event_note = dim_note(result, Dim.EVENTS.value)
    if event_note:
        event_block = f'<div class="sec"><div class="t">专项事件（减持/解禁/诉讼/业绩预告）</div>{event_note}</div>'
    elif result.events:
        events = "".join(
            f'<li><b>{html.escape(e.category)}</b>　{html.escape(e.detail)}'
            f'<span class="muted">{html.escape(e.date or "日期未标注")}</span></li>'
            for e in result.events[:5]
        )
        event_block = ('<div class="sec"><div class="t">专项事件（减持/解禁/诉讼/业绩预告）</div>'
                       f'<ul class="events">{events}</ul></div>')
    else:
        event_block = ('<div class="sec"><div class="t">专项事件（减持/解禁/诉讼/业绩预告）</div>'
                       '<div class="muted">近 3 个月未检索到相关记录</div></div>')

    fin = result.finance
    fin_note = dim_note(result, Dim.FINANCE.value)
    if fin_note:
        finance_block = f'<div class="sec"><div class="t">财务指标</div>{fin_note}</div>'
    elif fin.report_date:
        metrics = [
            ("营业收入", f"{fmt_yi(fin.revenue, False)}（同比 {fmt_pct(fin.revenue_yoy, True)}）"),
            ("净利润", f"{fmt_yi(fin.net_profit, False)}（同比 {fmt_pct(fin.net_profit_yoy, True)}）"),
            ("ROE", fmt_pct(fin.roe)),
            ("资产负债率", fmt_pct(fin.debt_ratio)),
            ("销售毛利率", fmt_pct(fin.gross_margin)),
        ]
        body = "".join(
            f'<div class="row"><span class="k">{k}</span><span class="v">{v}</span></div>'
            for k, v in metrics
        )
        finance_block = ('<div class="sec"><div class="t">财务指标'
                         f'（报告期 {html.escape(fin.report_date)}）</div>{body}</div>')
    else:
        finance_block = ('<div class="sec"><div class="t">财务指标</div>'
                         '<div class="muted">未获取到财务指标数据</div></div>')

    sector_note = dim_note(result, Dim.SECTOR.value)
    if result.sector.industry:
        index = (f'（{html.escape(result.sector.index_name)}）'
                 if result.sector.index_name and result.sector.index_name != result.sector.industry
                 else "")
        sector_block = ('<div class="sec"><div class="t">板块联动</div>'
                        f'<div class="row"><span class="k">所属行业</span>'
                        f'<span class="v">{html.escape(result.sector.industry)}{index} · '
                        f'板块当日 {fmt_pct(result.sector.change_pct, True)}</span></div></div>')
    else:
        empty_sector = '<div class="muted">未获取到行业归属</div>'
        sector_block = (f'<div class="sec"><div class="t">板块联动</div>'
                        f'{sector_note or empty_sector}</div>')

    rag_note = dim_note(result, Dim.NOTICE.value)
    if result.notice_passages:
        passages = "".join(
            f'<li><span class="tagid">[{p.notice_id}]</span>'
            f'<b>{html.escape(p.title)}</b> <span class="muted">{html.escape(p.date)}</span>'
            f'<div class="snip">{html.escape(p.excerpt)}</div>'
            f'<span class="muted">命中：{html.escape(p.keywords)}</span></li>'
            for p in result.notice_passages
        )
        rag_block = ('<div class="sec"><div class="t">公告原文要点（本地 RAG 检索，可溯源）</div>'
                     f'<ul class="events">{passages}</ul></div>')
    elif rag_note:
        rag_block = f'<div class="sec"><div class="t">公告原文要点</div>{rag_note}</div>'
    else:
        rag_block = ('<div class="sec"><div class="t">公告原文要点</div>'
                     '<div class="muted">未检索到与风险关键词相关的公告原文片段</div></div>')

    if result.risks:
        risks = "".join(
            f'<li><b>{html.escape(r.rule)}</b>：{html.escape(r.message)}'
            f'<span class="muted">（{html.escape(r.evidence)}）</span></li>'
            for r in result.risks
        )
        risk_block = f'<div class="sec"><div class="t">公开信息提示</div><ul class="risks">{risks}</ul></div>'
    else:
        risk_block = ('<div class="sec"><div class="t">公开信息提示</div>'
                      '<div class="muted">未命中规则，仅为信息整理，不代表无风险</div></div>')

    errs = [f"{dim}：{err[0]} {err[1]}" for dim, err in result.errors.items()]
    err_block = ""
    if errs:
        err_block = ('<div class="err">' + "<br/>".join(html.escape(e) for e in errs) + "</div>")

    weight = "占比 —" if c.weight is None else f"占比 {c.weight:.2f}%"
    source = ("数据来源：同花顺 iFinD · 行情快照 "
              f"{html.escape(q.time or '—')}；财务指标为最新报告期；板块涨跌幅为行业指数当日值；"
              "公告要点由本地 RAG 从公告原文节选中检索；盈亏与占比为本地计算，仅供参考")

    return f"""
<div class="card">
  <div class="head">
    <span class="name">{name}</span>
    <span class="code">{code}</span>
    <span class="tag">{weight}</span>
  </div>
  {grid}
  {finance_block}
  {sector_block}
  {notice_block}
  {rag_block}
  {event_block}
  {risk_block}
  {err_block}
  <div class="src">{source}</div>
</div>
"""


CARD_CSS = """
<style>
.card{border:1px solid #e6e8eb;border-radius:10px;padding:14px 16px;margin:10px 0;background:#fff}
.card .head{display:flex;align-items:center;gap:10px;margin-bottom:8px}
.card .name{font-size:17px;font-weight:600;color:#1f2329}
.card .code{color:#8a9099;font-size:13px}
.card .tag{margin-left:auto;background:#eef3fe;color:#245bdb;border-radius:12px;padding:2px 10px;font-size:12px}
.card .row{display:flex;gap:12px;padding:3px 0;font-size:13px;line-height:1.7}
.card .k{color:#8a9099;min-width:96px}
.card .v{color:#1f2329}
.card .up{color:#d93025;font-weight:600}
.card .down{color:#188038;font-weight:600}
.card .flat{color:#1f2329}
.card .sec{margin-top:8px;font-size:13px}
.card .sec .t{color:#8a9099;margin-bottom:2px}
.card ul{margin:2px 0 0 0;padding-left:18px}
.card li{margin:2px 0;color:#1f2329}
.card .risks li::marker{color:#e8a33d}
.card .events li::marker{color:#7b8a9e}
.card .muted{color:#8a9099}
.card .snip{color:#3b4149;background:#f7f8fa;border-radius:6px;padding:4px 8px;margin:3px 0}
.card .tagid{color:#245bdb;font-weight:600;margin-right:4px}
.card .src{margin-top:10px;font-size:11px;color:#a8adb5;border-top:1px dashed #eef0f2;padding-top:6px}
.card .err{margin-top:8px;font-size:12px;color:#c5221f;background:#fdecea;border-radius:6px;padding:6px 8px}
</style>
"""


# ---------------- 事件渲染 ----------------
def drain_events(runner: TaskRunner) -> None:
    logs: dict[str, tuple[str, str]] = st.session_state.setdefault("logs", {})
    order: list[str] = st.session_state.setdefault("log_order", [])
    while True:
        try:
            ev = runner.events.get_nowait()
        except queue.Empty:
            break
        kind = ev["type"]
        if kind == "status":
            key = f"status|{len(order)}"
            logs[key] = ("✅", ev["text"])
            order.append(key)
        elif kind == "dim":
            key = f"{ev['code']}|{ev['dim']}"
            if ev["status"] == "running":
                logs[key] = ("⏳", f"正在执行：{ev['dim']} - {ev['code']}")
            elif ev["status"] == "ok":
                cost = f"（{ev['elapsed']:.1f}s）" if ev.get("elapsed") is not None else ""
                logs[key] = ("✅", f"{ev['dim']}完成 - {ev['code']}{cost}")
            else:
                code, msg = ev.get("error") or ("E_PARSE", "未知错误")
                logs[key] = ("⚠️", f"{ev['dim']}失败 - {ev['code']}：{code} {msg}")
            if key not in order:
                order.append(key)
        elif kind == "stock_done":
            key = f"{ev['code']}|done"
            logs[key] = ("✅", f"{ev['code']} 盈亏与持仓结构计算完成（{ev['index']}/{ev['total']}）")
            if key not in order:
                order.append(key)
        elif kind == "error":
            key = f"error|{len(order)}"
            logs[key] = ("⚠️", f"{ev['code']}：{ev['message']}")
            order.append(key)


def status_icon(status: TaskStatus) -> str:
    return {
        TaskStatus.RUNNING: "⏳",
        TaskStatus.COMPLETED: "✅",
        TaskStatus.CANCELLED: "⏹",
        TaskStatus.FAILED: "❌",
        TaskStatus.PENDING: "⏸",
    }.get(status, "•")


# ---------------- 主面板 ----------------
@st.fragment(run_every=0.6)
def render_panel(runner: TaskRunner) -> None:
    drain_events(runner)
    order: list[str] = st.session_state.get("log_order", [])
    logs: dict[str, tuple[str, str]] = st.session_state.get("logs", {})

    header = f"{status_icon(runner.status)} 任务状态：{runner.status.value}"
    done, total = runner.progress()
    st.markdown(f"**{header}**　已处理标的 {done}/{total}")
    if total:
        ratio = min(done / total, 1.0)
        st.progress(1.0 if runner.status == TaskStatus.COMPLETED else ratio)
    st.caption(f"诊断模式：{runner.mode}（{MODE_HINT.get(runner.mode, '')}）　"
               f"缓存命中：{runner.cache_stats()[0]} / "
               f"{runner.cache_stats()[0] + runner.cache_stats()[1]} 个取数维度")

    with st.expander("执行详情", expanded=runner.is_running):
        for key in order:
            icon, text = logs.get(key, ("•", ""))
            st.markdown(f"{icon} {text}")
        if runner.is_running:
            st.caption("取消将在当前接口调用返回后生效")

    if runner.is_running:
        if st.button("⏹ 终止任务", type="secondary"):
            runner.cancel()
            st.toast("已发送终止信号")

    if runner.fatal:
        code, message = runner.fatal
        if code == "E_LLM_UNAVAILABLE":
            st.warning(f"⚠️ {code}：{message}。已采集数据与盈亏结果保留，未生成综述。")
        else:
            st.error(f"{code}：{message}")

    st.divider()

    # 概览
    s = runner.summary
    c1, c2, c3 = st.columns(3)
    c1.metric("持仓总市值", f"{s.total_market_value:,.2f} 元" if s.total_market_value else "—")
    c2.metric("总浮动盈亏", f"{s.total_pnl:+,.2f} 元" if s.total_pnl is not None else "—")
    c3.metric("前三大重仓集中度", f"{s.top3_concentration:.2f}%" if s.top3_concentration is not None else "—")
    st.caption("持仓结构占比的分母为当前持仓总市值（不含现金）；盈亏为本地计算，仅供参考。")

    # 持仓板块联动分布（V1.2）：按行业汇总持仓占比与板块当日涨跌幅
    sectors: dict[str, dict] = {}
    for r in runner.results:
        if r.calc.weight is None:
            continue
        industry = r.sector.industry or "未获取行业"
        item = sectors.setdefault(industry, {
            "行业": industry, "持仓占比（%）": 0.0, "板块当日涨跌幅（%）": None,
            "标的数": 0, "指数": r.sector.index_name,
        })
        item["持仓占比（%）"] += r.calc.weight
        item["标的数"] += 1
        if item["板块当日涨跌幅（%）"] is None and r.sector.change_pct is not None:
            item["板块当日涨跌幅（%）"] = r.sector.change_pct
        if not item["指数"] and r.sector.index_name:
            item["指数"] = r.sector.index_name
    if sectors:
        st.markdown("#### 持仓板块联动分布")
        table = pd.DataFrame(sorted(sectors.values(),
                                    key=lambda x: x["持仓占比（%）"], reverse=True))
        table["持仓占比（%）"] = pd.to_numeric(table["持仓占比（%）"], errors="coerce").round(2)
        table["板块当日涨跌幅（%）"] = pd.to_numeric(
            table["板块当日涨跌幅（%）"], errors="coerce").round(2)
        st.dataframe(table, hide_index=True, width="stretch")
        st.caption("持仓占比由本地按各标的市值汇总；板块涨跌幅取对应行业指数当日值（同花顺 iFinD）。")

    # 综述（流式）
    if runner.report_text:
        st.markdown("#### 诊断综述")
        cursor = "▌" if runner.is_running else ""
        st.markdown(runner.report_text + cursor)

    # 卡片
    st.markdown(CARD_CSS, unsafe_allow_html=True)
    for result in runner.results:
        st.markdown(render_card(result), unsafe_allow_html=True)

        failed = [d for d in DIM_ORDER
                  if result.dim_status.get(d) == DimStatus.FAILED.value]
        if failed and not runner.is_running:
            cols = st.columns(len(failed))
            for idx, dim in enumerate(failed):
                label = f"🔄 重试此维度：{dim}"
                if cols[idx].button(label, key=f"retry|{result.holding.code}|{dim}"):
                    with st.spinner(f"正在重试 {dim} …"):
                        ok, msg = runner.retry_dimension(result.holding.code, dim)
                    if ok:
                        st.toast(f"{dim} 重试成功")
                    else:
                        st.warning(f"{dim} 重试失败：{msg}")
                    st.rerun(scope="fragment")

    if not runner.is_running:
        masked = export.build_markdown(runner, masked=True)
        detailed = export.build_markdown(runner, masked=False)
        stamp = runner.created_at.strftime("%Y%m%d-%H%M")
        c1, c2 = st.columns(2)
        c1.download_button("⬇️ 导出报告（脱敏）", masked,
                           file_name=f"portscan-report-{stamp}-masked.md",
                           mime="text/markdown", width="stretch",
                           help="隐藏成本价、数量、市值与盈亏金额，仅保留比例类指标，适合分享")
        c2.download_button("⬇️ 导出报告（含明细）", detailed,
                           file_name=f"portscan-report-{stamp}-detail.md",
                           mime="text/markdown", width="stretch",
                           help="包含持仓成本与盈亏金额，仅限自用，请勿外传")

    # 任务结束后整页刷新一次，使页面下方的历史记录同步显示本次结果
    if (runner.status in (TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.FAILED)
            and st.session_state.get("last_done_task") != runner.task_id):
        st.session_state["last_done_task"] = runner.task_id
        st.rerun()


# ---------------- 页面 ----------------
cfg, cfg_err = get_config()
cache, store, db_err = get_db()


def editor_records(edited) -> list[dict]:
    return edited.to_dict("records") if isinstance(edited, pd.DataFrame) else list(edited)


# 持仓表格：自身状态 + 版本号。data_editor 的 key 状态是只读的，载入模板时通过换 key 强制重建
if "holdings_rows" not in st.session_state:
    st.session_state["holdings_rows"] = [
        {"股票代码": "000001.SZ", "持仓成本价（元）": 10.50, "持仓数量（股）": 1000}]
if "editor_rev" not in st.session_state:
    st.session_state["editor_rev"] = 0
pending_holdings = st.session_state.pop("pending_holdings", None)
if pending_holdings is not None:
    st.session_state["holdings_rows"] = pending_holdings
    st.session_state["editor_rev"] += 1


if cfg:
    model_ok = llm_status(cfg.llm_base_url)
    badge = "🟢 模型服务已连接" if model_ok else "🔴 模型服务不可用（仅影响综述，不影响卡片数据）"
else:
    model_ok = False
    badge = "🔴 配置异常"

with st.sidebar:
    st.subheader("持仓诊断配置")
    if cfg_err:
        st.error(f"E_CONFIG_MISSING：{cfg_err}")
    st.caption(f"模型：{cfg.llm_model if cfg else '—'}　{badge}")

    runner: TaskRunner | None = st.session_state.get("runner")
    running = bool(runner and runner.is_running)

    mode_sel = st.radio("诊断模式", [m.value for m in Mode], index=0,
                        key="mode_sel", disabled=running,
                        help="模式差异 = 调用哪些数据维度，结论结构与合规约束完全一致")
    st.caption(MODE_HINT[mode_sel])

    default_df = pd.DataFrame(st.session_state["holdings_rows"], columns=COLUMNS)
    edited = st.data_editor(
        default_df,
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key=f"holdings_editor_{st.session_state['editor_rev']}",
        column_config={
            "股票代码": st.column_config.TextColumn("股票代码", help="如 000001 或 000001.SZ，仅支持 A 股"),
            "持仓成本价（元）": st.column_config.NumberColumn("持仓成本价（元）", format="%.3f", min_value=0.0),
            "持仓数量（股）": st.column_config.NumberColumn("持仓数量（股）", format="%d", step=100, min_value=0),
        },
    )
    st.session_state["holdings_rows"] = editor_records(edited)

    with st.expander("持仓模板（本机保存）"):
        if store is None:
            st.caption("本地存储不可用，模板功能已关闭。")
        else:
            tpl_name = st.text_input("模板名称", key="tpl_name", placeholder="如：主仓组合")
            if st.button("保存当前持仓为模板", width="stretch",
                         disabled=not tpl_name.strip()):
                tpl_holdings, tpl_errors = parse_rows(editor_records(edited))
                if tpl_errors or not tpl_holdings:
                    st.warning("当前持仓存在校验错误，未保存")
                else:
                    store.save_template(tpl_name.strip(), tpl_holdings)
                    st.toast(f"已保存模板「{tpl_name.strip()}」（{len(tpl_holdings)} 只）")
                    st.rerun()
            tpls = store.list_templates()
            if tpls:
                tpl_sel = st.selectbox("已存模板", [t["name"] for t in tpls], key="tpl_sel")
                tc1, tc2 = st.columns(2)
                if tc1.button("载入", width="stretch"):
                    recs = store.get_template(tpl_sel) or []
                    st.session_state["pending_holdings"] = [
                        {"股票代码": r["code"], "持仓成本价（元）": r["cost"],
                         "持仓数量（股）": r["shares"]} for r in recs]
                    st.toast(f"已载入模板「{tpl_sel}」")
                    st.rerun()
                if tc2.button("删除", width="stretch"):
                    store.delete_template(tpl_sel)
                    st.session_state.pop("tpl_sel", None)
                    st.toast(f"已删除模板「{tpl_sel}」")
                    st.rerun()

    col_a, col_b = st.columns(2)
    start = col_a.button("开始诊断", type="primary", disabled=running or cfg is None,
                         width="stretch")
    stop = col_b.button("终止任务", disabled=not running, width="stretch")
    if stop and runner:
        runner.cancel()

    if st.button("清空本次结果", disabled=running, width="stretch"):
        for key in ("runner", "logs", "log_order", "form_errors"):
            st.session_state.pop(key, None)
        st.rerun()

    st.caption("单次最多 10 只标的；接口调用间隔 ≥0.6 秒。")
    st.caption("隐私：持仓与诊断结果仅在本机处理；历史记录与模板保存在本机 data/portscan.db，"
               "可在主区域一键清空；行情等公开数据缓存 1-30 分钟。")
    st.caption("合规提示：" + DISCLAIMER)

    form_errors: dict = st.session_state.get("form_errors", {})
    for row_no, msg in form_errors.items():
        st.error(f"第 {row_no} 行：{msg}" if row_no else msg)

if start and cfg:
    holdings, errors = parse_rows(editor_records(edited))
    if errors:
        st.session_state["form_errors"] = errors
        st.rerun()
    else:
        st.session_state.pop("form_errors", None)
        st.session_state["logs"] = {}
        st.session_state["log_order"] = []
        new_runner = TaskRunner(cfg, holdings, mode=mode_sel, cache=cache, store=store)
        st.session_state["runner"] = new_runner
        new_runner.start()
        st.rerun()

st.title("PortScan Agent · 本地持仓诊断")
st.caption("PortfolioScan Agent（组合巡检）｜确定性 Workflow + 本地 7B 模型｜本产品不含任何网络端口扫描能力")
st.warning("⚠️ " + DISCLAIMER)

runner = st.session_state.get("runner")
if runner is None:
    st.info("在左侧录入持仓（代码 / 成本价 / 数量），选择诊断模式后点击「开始诊断」。")
else:
    render_panel(runner)

# ---------------- 历史记录 ----------------
if store is not None:
    with st.expander("历史诊断记录（本机保存）", expanded=False):
        rows = store.list_history(10)
        if not rows:
            st.caption("暂无历史记录；每次诊断完成会自动保存一条，此处展示最近 10 条。")
        else:
            show = pd.DataFrame(rows).rename(columns={
                "id": "编号", "created_at": "时间", "mode": "模式", "status": "状态",
                "stock_count": "标的数", "total_market_value": "总市值（元）",
                "total_pnl": "总盈亏（元）", "top3_concentration": "前三大集中度（%）",
            })
            st.dataframe(show.drop(columns=["编号"]), hide_index=True, width="stretch")
            labels = {r["id"]: f"#{r['id']}　{r['created_at']}　{r['mode']}"
                      for r in rows}
            sel_id = st.selectbox("查看某次诊断", list(labels), key="history_sel",
                                  format_func=lambda i: labels[i])
            rec = store.get_history(sel_id) or {}
            if rec.get("report_text"):
                st.markdown("**诊断综述（存档）**")
                st.markdown(rec["report_text"])
            else:
                st.caption("该次任务未保存综述（可能被取消或模型不可用），明细仍保存在数据库中。")
            if st.button("🗑 清空全部历史记录", type="secondary"):
                removed = store.clear_history()
                st.session_state.pop("history_sel", None)
                st.toast(f"已清空 {removed} 条历史记录")
                st.rerun()
        if db_err:
            st.caption(f"本地存储异常：{db_err}")

