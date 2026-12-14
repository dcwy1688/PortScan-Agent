"""确定性 Workflow 调度器（PRD §3.2 / §4.3.2 / §7.2）。

V1.1 增量：诊断模式、SQLite 缓存（分维度 TTL）、历史记录落库。
设计要点保持不变：
- 单任务单线程，事件经 queue 传给 UI；
- 取消通过 threading.Event，在每个工具调用前后检查；
- 单维度失败不阻断主流程，记录 failed 维度供 UI 重试；
- 所有数值计算在本地完成，模型只拿固定事实生成综述。
"""
from __future__ import annotations

import queue
import threading
import time
import uuid
from dataclasses import asdict
from datetime import date, datetime, timedelta

from . import calc, rag, risk, tools
from .cache import Cache
from .config import Config
from .llm import LLMError, stream_report
from .mcp_client import MCPClient, MCPError, RateLimiter
from .models import (Dim, DimStatus, Holding, Mode, StockResult, TaskStatus,
                     TaskSummary)
from .storage import Store

SHARED_LIMITER = RateLimiter(0.6)

# 诊断模式 → 数据维度（风险信号始终最后执行，依赖前序维度）
MODE_DIMS: dict[str, list[str]] = {
    Mode.FULL.value: [Dim.QUOTE.value, Dim.CALC.value, Dim.FLOW.value,
                      Dim.NOTICE.value, Dim.EVENTS.value, Dim.FINANCE.value,
                      Dim.SECTOR.value, Dim.RISK.value],
    Mode.SHORT.value: [Dim.QUOTE.value, Dim.CALC.value, Dim.FLOW.value,
                       Dim.EVENTS.value, Dim.SECTOR.value, Dim.RISK.value],
    Mode.FUNDAMENTAL.value: [Dim.QUOTE.value, Dim.CALC.value, Dim.NOTICE.value,
                             Dim.EVENTS.value, Dim.FINANCE.value,
                             Dim.SECTOR.value, Dim.RISK.value],
}


class TaskRunner:
    def __init__(self, cfg: Config, holdings: list[Holding],
                 mode: str = Mode.FULL.value,
                 cache: Cache | None = None, store: Store | None = None) -> None:
        self.cfg = cfg
        self.holdings = holdings
        self.mode = mode if mode in MODE_DIMS else Mode.FULL.value
        self.cache = cache
        self.store = store
        self.task_id = datetime.now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]
        self.created_at = datetime.now()
        self.results = [StockResult(holding=h) for h in holdings]
        self.events: queue.Queue[dict] = queue.Queue()
        self.cancel_event = threading.Event()
        self.status = TaskStatus.PENDING
        self.report_text = ""
        self.summary = TaskSummary()
        self.fatal: tuple[str, str] | None = None
        self.cache_hits = 0
        self.cache_misses = 0
        self.history_id: int | None = None
        self._thread: threading.Thread | None = None
        self._quote_client: MCPClient | None = None
        self._ds_client: MCPClient | None = None

    # ---------- 对外接口 ----------
    def start(self) -> None:
        self.status = TaskStatus.RUNNING
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self.cancel_event.set()

    @property
    def is_running(self) -> bool:
        return self.status == TaskStatus.RUNNING

    def dims(self) -> list[str]:
        return MODE_DIMS[self.mode]

    def progress(self) -> tuple[int, int]:
        done = sum(1 for r in self.results if r.dim_status.get(Dim.QUOTE.value) in
                   (DimStatus.OK.value, DimStatus.FAILED.value))
        return done, len(self.results)

    def cache_stats(self) -> tuple[int, int]:
        return self.cache_hits, self.cache_misses

    def retry_dimension(self, code: str, dim: str) -> tuple[bool, str]:
        """同步重试单个维度；返回 (是否成功, 错误信息)。"""
        result = next((r for r in self.results if r.holding.code == code), None)
        if result is None:
            return False, "标的不存在"
        self._emit("dim", code=code, name=result.name, dim=dim, status="running", error=None)
        try:
            cached = self._execute_dim(result, dim)
            self.summary = calc.compute(self.results)
            if dim in (Dim.NOTICE.value, Dim.FLOW.value, Dim.QUOTE.value, Dim.EVENTS.value):
                result.risks = risk.evaluate(result, self.mode)
            self._emit("dim", code=code, name=result.name, dim=dim, status="ok",
                       error=None, cached=cached)
            return True, ""
        except MCPError as exc:
            result.dim_status[dim] = DimStatus.FAILED.value
            result.errors[dim] = (exc.code, exc.message)
            self._emit("dim", code=code, name=result.name, dim=dim, status="failed",
                       error=(exc.code, exc.message))
            return False, exc.message

    # ---------- 内部实现 ----------
    def _emit(self, kind: str, **payload) -> None:
        self.events.put({"type": kind, **payload})

    def _clients(self) -> tuple[MCPClient, MCPClient]:
        if self._quote_client is None:
            self._quote_client = MCPClient(self.cfg.stock_url, self.cfg.token,
                                           self.cfg.request_timeout, SHARED_LIMITER)
            self._ds_client = MCPClient(self.cfg.ds_url, self.cfg.token,
                                        self.cfg.request_timeout, SHARED_LIMITER)
        assert self._ds_client is not None
        return self._quote_client, self._ds_client

    def _cancelled(self) -> bool:
        return self.cancel_event.is_set()

    # ---- 带缓存的取数（仅缓存公开字段） ----
    def _cached_quote(self, client: MCPClient, code: str):
        if self.cache:
            hit = self.cache.get(Dim.QUOTE.value, code)
            if hit:
                self.cache_hits += 1
                from .models import Quote
                return Quote(**hit), True
        self.cache_misses += 1
        quote = tools.fetch_quotes(client, [code]).get(code)
        if quote is None:
            raise MCPError("E_NO_DATA", "无该标的行情数据，请确认代码与市场")
        if self.cache:
            self.cache.put(Dim.QUOTE.value, code, asdict(quote))
        return quote, False

    def _cached_flow(self, client: MCPClient, code: str):
        if self.cache:
            hit = self.cache.get(Dim.FLOW.value, code)
            if hit is not None:
                self.cache_hits += 1
                from .models import Flow
                return Flow(**hit), True
        self.cache_misses += 1
        flow = tools.fetch_flow(client, code)
        if self.cache:
            self.cache.put(Dim.FLOW.value, code, asdict(flow))
        return flow, False

    def _cached_notices(self, client: MCPClient, result: StockResult):
        if self.cache:
            hit = self.cache.get(Dim.NOTICE.value, result.holding.code)
            if hit is not None and all("snippet" in n for n in hit.get("items", [])):
                self.cache_hits += 1
                from .models import Notice
                return [Notice(**n) for n in hit.get("items", [])], True
        self.cache_misses += 1
        end = date.today()
        start = end - timedelta(days=90)
        notices = tools.fetch_notices(client, result.name, result.holding.code,
                                      start.isoformat(), end.isoformat(), size=8)
        if self.cache:
            self.cache.put(Dim.NOTICE.value, result.holding.code,
                           {"items": [asdict(n) for n in notices]})
        return notices, False

    def _cached_events(self, client: MCPClient, code: str):
        if self.cache:
            hit = self.cache.get(Dim.EVENTS.value, code)
            if hit is not None:
                self.cache_hits += 1
                from .models import EventItem
                return [EventItem(**e) for e in hit.get("items", [])], True
        self.cache_misses += 1
        events = tools.fetch_events(client, code)
        if self.cache:
            self.cache.put(Dim.EVENTS.value, code, {"items": [asdict(e) for e in events]})
        return events, False

    def _cached_profile(self, client: MCPClient, result: StockResult):
        """所属行业 + 业绩预告；风险事件与板块联动两个维度共用同一份缓存。"""
        from .models import EventItem
        code = result.holding.code
        if self.cache:
            hit = self.cache.get("概况", code)
            if hit is not None and hit.get("v") == 2:
                self.cache_hits += 1
                return (hit.get("industry", ""),
                        [EventItem(**e) for e in hit.get("forecast", [])], True)
        self.cache_misses += 1
        industry, forecast = tools.fetch_profile(client, result.name, code)
        if self.cache:
            self.cache.put("概况", code, {
                "v": 2,
                "industry": industry,
                "forecast": [asdict(e) for e in forecast],
            })
        return industry, forecast, False

    def _cached_finance(self, client: MCPClient, result: StockResult):
        from .models import Finance
        code = result.holding.code
        if self.cache:
            hit = self.cache.get(Dim.FINANCE.value, code)
            if hit is not None and hit.get("report_date"):
                self.cache_hits += 1
                return Finance(**hit), True
        self.cache_misses += 1
        finance = tools.fetch_finance(client, result.name, code)
        if self.cache:
            self.cache.put(Dim.FINANCE.value, code, asdict(finance))
        return finance, False

    def _cached_sector(self, client: MCPClient, industry: str):
        from .models import Sector
        if self.cache:
            hit = self.cache.get(Dim.SECTOR.value, industry)
            if hit is not None:
                self.cache_hits += 1
                return Sector(**hit), True
        self.cache_misses += 1
        sector = tools.fetch_sector_quote(client, industry)
        if self.cache:
            self.cache.put(Dim.SECTOR.value, industry, asdict(sector))
        return sector, False

    def _execute_dim(self, result: StockResult, dim: str) -> bool:
        """执行单个维度；返回是否为缓存命中。"""
        quote_client, ds_client = self._clients()
        result.dim_status[dim] = DimStatus.RUNNING.value
        cached = False
        if dim == Dim.QUOTE.value:
            quote, cached = self._cached_quote(quote_client, result.holding.code)
            result.quote = quote
            if quote.name:
                result.name = quote.name
        elif dim == Dim.CALC.value:
            calc.compute(self.results)
        elif dim == Dim.FLOW.value:
            result.flow, cached = self._cached_flow(ds_client, result.holding.code)
        elif dim == Dim.NOTICE.value:
            result.notices, cached = self._cached_notices(ds_client, result)
            # 本地 RAG：对公告原文片段做向量检索，供卡片与综述标注来源
            result.notice_passages = rag.retrieve(result.notices)
        elif dim == Dim.EVENTS.value:
            # get_stock_events 仅挂在 stock 服务端（实测 ds 服务端返回 401）
            result.events, cached = self._cached_events(quote_client, result.holding.code)
            # 业绩预告与所属行业共用一次摘要调用；失败不阻断已取得的专项事件
            try:
                industry, forecast, _ = self._cached_profile(ds_client, result)
                if industry:
                    result.sector.industry = industry
                if forecast:
                    result.events = result.events + forecast
            except MCPError:
                pass
        elif dim == Dim.FINANCE.value:
            result.finance, cached = self._cached_finance(quote_client, result)
        elif dim == Dim.SECTOR.value:
            industry = result.sector.industry
            if not industry:
                industry, _, _ = self._cached_profile(ds_client, result)
            if not industry:
                raise MCPError("E_NO_DATA", "未获取到所属行业")
            sector, cached = self._cached_sector(ds_client, industry)
            sector.industry = industry
            result.sector = sector
        elif dim == Dim.RISK.value:
            result.risks = risk.evaluate(result, self.mode)
        else:
            raise MCPError("E_PARSE", f"未知维度：{dim}")
        result.dim_status[dim] = DimStatus.OK.value
        result.errors.pop(dim, None)
        return cached

    def _run(self) -> None:
        try:
            self._emit("status", text=f"任务已接收，诊断模式：{self.mode}，正在规划诊断步骤")
            dims = self.dims()
            for idx, result in enumerate(self.results, start=1):
                if self._cancelled():
                    self._finish(TaskStatus.CANCELLED)
                    return
                name = result.holding.code
                for dim in dims:
                    if dim == Dim.CALC.value:
                        calc.compute(self.results)
                        result.dim_status[dim] = DimStatus.OK.value
                        self._emit("dim", code=result.holding.code, name=name,
                                   dim=dim, status="ok", error=None)
                        continue
                    if self._cancelled():
                        self._finish(TaskStatus.CANCELLED)
                        return
                    self._emit("dim", code=result.holding.code, name=name,
                               dim=dim, status="running", error=None)
                    started = time.monotonic()
                    try:
                        cached = self._execute_dim(result, dim)
                        self._emit("dim", code=result.holding.code, name=name,
                                   dim=dim, status="ok", error=None,
                                   elapsed=time.monotonic() - started, cached=cached)
                    except MCPError as exc:
                        if exc.code == "E_AUTH_INVALID":
                            self._fail_remaining(exc, start_idx=idx - 1)
                            self._finish(TaskStatus.FAILED)
                            return
                        result.dim_status[dim] = DimStatus.FAILED.value
                        result.errors[dim] = (exc.code, exc.message)
                        self._emit("dim", code=result.holding.code, name=name,
                                   dim=dim, status="failed",
                                   error=(exc.code, exc.message),
                                   elapsed=time.monotonic() - started)
                self._emit("stock_done", code=result.holding.code,
                           index=idx, total=len(self.results))

            self.summary = calc.compute(self.results)
            if all(r.quote.price is None for r in self.results):
                self.fatal = ("E_NO_DATA", "所有标的均未获取到行情，任务终止")
                self._finish(TaskStatus.FAILED)
                return

            self._emit("status", text="全部数据收集完成，正在生成诊断报告")
            self._generate_report()
            self._finish(TaskStatus.COMPLETED)
        except Exception as exc:  # 兜底：任何未预期异常都不静默
            self.fatal = ("E_PARSE", f"任务异常：{type(exc).__name__}: {exc}")
            self._finish(TaskStatus.FAILED)

    def _fail_remaining(self, exc: MCPError, start_idx: int) -> None:
        self.fatal = (exc.code, exc.message)
        for result in self.results[start_idx:]:
            for dim in (Dim.QUOTE.value, Dim.FLOW.value, Dim.NOTICE.value,
                        Dim.EVENTS.value, Dim.FINANCE.value, Dim.SECTOR.value):
                if result.dim_status.get(dim) in (DimStatus.PENDING.value, DimStatus.RUNNING.value):
                    result.dim_status[dim] = DimStatus.FAILED.value
                    result.errors[dim] = (exc.code, exc.message)

    def _finish(self, status: TaskStatus) -> None:
        self.summary = calc.compute(self.results)
        self.status = status
        if self.store and status == TaskStatus.COMPLETED:
            try:
                self.history_id = self.store.save_history(
                    self.mode, status.value, self.summary, self.results, self.report_text)
            except Exception:  # 落库失败不影响本次诊断结果展示
                self.history_id = None
        self._emit("finished", status=status.value, progress=self.progress(),
                   history_id=self.history_id)

    # ---------- 报告生成 ----------
    def _build_prompt(self) -> str:
        lines = [f"以下是本次持仓诊断（模式：{self.mode}）已采集的事实（仅可依据这些事实书写）："]
        for r in self.results:
            q, c, f = r.quote, r.calc, r.flow
            parts = [f"- {r.name or ''}({r.holding.code})："]
            parts.append(f"成本价 {r.holding.cost:.2f} 元，持仓 {r.holding.shares} 股")
            if q.price is not None:
                parts.append(f"现价 {q.price:.2f} 元，当日个股涨跌幅 {q.change_pct:.2f}%"
                             if q.change_pct is not None else f"现价 {q.price:.2f} 元")
                parts.append(f"换手率 {q.turnover:.2f}%" if q.turnover is not None else "")
                parts.append(f"PE(TTM) {q.pe_ttm:.2f}" if q.pe_ttm is not None else "")
                parts.append(f"PB {q.pb:.2f}" if q.pb is not None else "")
            if c.pnl is not None:
                parts.append(f"浮动盈亏 {c.pnl:+.2f} 元（{c.pnl_pct:+.2f}%）")
            if c.weight is not None:
                parts.append(f"持仓结构占比 {c.weight:.2f}%")
            if f.main_net_inflow is not None:
                parts.append(f"主力净流入 {f.main_net_inflow / 1e8:+.2f} 亿元")
            fin = r.finance
            if fin.report_date:
                finance_parts = [f"最新报告期 {fin.report_date}"]
                if fin.revenue is not None:
                    finance_parts.append(f"营业收入 {fin.revenue / 1e8:.2f} 亿元")
                if fin.revenue_yoy is not None:
                    finance_parts.append(f"营收同比 {fin.revenue_yoy:+.2f}%")
                if fin.net_profit is not None:
                    finance_parts.append(f"净利润 {fin.net_profit / 1e8:.2f} 亿元")
                if fin.net_profit_yoy is not None:
                    finance_parts.append(f"净利润同比 {fin.net_profit_yoy:+.2f}%")
                if fin.roe is not None:
                    finance_parts.append(f"ROE {fin.roe:.2f}%")
                if fin.debt_ratio is not None:
                    finance_parts.append(f"资产负债率 {fin.debt_ratio:.2f}%")
                parts.append("、".join(finance_parts))
            if r.sector.industry:
                if r.sector.change_pct is not None:
                    parts.append(f"所属行业 {r.sector.industry}，板块当日涨跌幅 "
                                 f"{r.sector.change_pct:+.2f}%")
                else:
                    parts.append(f"所属行业 {r.sector.industry}")
            parts.append(f"近 90 天公告 {len(r.notices)} 条")
            parts.append(f"专项事件 {len(r.events)} 条")
            parts.append(f"公开信息提示 {len(r.risks)} 条")
            lines.append("，".join(p for p in parts if p))
            if r.notice_passages:
                lines.append("  公告原文检索片段（引用时须标注编号）：")
                for passage in r.notice_passages:
                    lines.append(f"  [{passage.notice_id}]《{passage.title}》"
                                 f"（{passage.date or '日期缺失'}）：{passage.excerpt[:120]}")
        if self.summary.total_market_value is not None:
            lines.append(f"- 组合层面：持仓总市值 {self.summary.total_market_value:.2f} 元，"
                         f"总浮动盈亏 {self.summary.total_pnl:+.2f} 元，"
                         f"前三大重仓集中度 {self.summary.top3_concentration:.2f}%")
        lines.append(
            "\n请据此写一段 150-250 字的中文综述：先概述组合整体情况，再分标的说明"
            "已采集到的客观事实（可概括财务指标、所属板块与公告原文要点），最后提示本内容为公开信息汇总。"
            "要求：标的必须写全简称；涉及金额必须带单位（元或亿元）；引用公告原文时须在句末标注来源编号"
            "（如[1]）；禁止给出任何投资建议；禁止出现未在上面给出的数字。"
        )
        return "\n".join(lines)

    def _generate_report(self) -> None:
        prompt = self._build_prompt()
        try:
            for chunk in stream_report(self.cfg, prompt):
                if self._cancelled():
                    return
                self.report_text += chunk
                self._emit("token", text=chunk)
        except LLMError as exc:
            self.fatal = (exc.code, exc.message)
            self._emit("error", code=exc.code, message=exc.message)
