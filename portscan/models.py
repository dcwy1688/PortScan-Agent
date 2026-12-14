"""数据契约：输入持仓、行情、资金、公告、风险信号与任务状态。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Dim(str, Enum):
    QUOTE = "行情快照"
    CALC = "盈亏与结构"
    FLOW = "资金流向"
    NOTICE = "最新公告"
    EVENTS = "风险事件"
    FINANCE = "财务指标"
    SECTOR = "板块联动"
    RISK = "风险信号"


class Mode(str, Enum):
    FULL = "全量诊断"
    SHORT = "短线异动"
    FUNDAMENTAL = "基本面"


class DimStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    OK = "ok"
    FAILED = "failed"


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass
class Holding:
    code: str
    cost: float
    shares: int


@dataclass
class Quote:
    price: float | None = None
    change_pct: float | None = None
    turnover: float | None = None
    pe_ttm: float | None = None
    pb: float | None = None
    time: str = ""
    name: str = ""


@dataclass
class Calc:
    market_value: float | None = None
    pnl: float | None = None
    pnl_pct: float | None = None
    weight: float | None = None


@dataclass
class Flow:
    main_net_inflow: float | None = None
    super_large_inflow: float | None = None
    amount: float | None = None


@dataclass
class Notice:
    title: str = ""
    date: str = ""
    snippet: str = ""      # V1.2：公告原文片段（接口仅返回与查询强相关的节选）


@dataclass
class NoticePassage:
    """公告 RAG 检索命中的原文片段，用于摘要溯源。"""
    notice_id: int = 0          # 对应 notices 列表中的序号（从 1 开始）
    title: str = ""
    date: str = ""
    excerpt: str = ""           # 命中关键词附近的原文片段
    keywords: str = ""          # 本次命中涉及的关键词
    score: float = 0.0


@dataclass
class Finance:
    report_date: str = ""
    revenue: float | None = None
    revenue_yoy: float | None = None
    net_profit: float | None = None
    net_profit_yoy: float | None = None
    roe: float | None = None
    debt_ratio: float | None = None
    gross_margin: float | None = None


@dataclass
class Sector:
    industry: str = ""
    change_pct: float | None = None
    index_name: str = ""
    time: str = ""


@dataclass
class Risk:
    rule: str
    level: str
    message: str
    evidence: str = ""


@dataclass
class EventItem:
    category: str = ""      # 诉讼 / 解禁 / 减持受限 / 违规处罚
    date: str = ""
    detail: str = ""


@dataclass
class StockResult:
    holding: Holding
    name: str = ""
    quote: Quote = field(default_factory=Quote)
    calc: Calc = field(default_factory=Calc)
    flow: Flow = field(default_factory=Flow)
    notices: list[Notice] = field(default_factory=list)
    notice_passages: list[NoticePassage] = field(default_factory=list)
    events: list[EventItem] = field(default_factory=list)
    finance: Finance = field(default_factory=Finance)
    sector: Sector = field(default_factory=Sector)
    risks: list[Risk] = field(default_factory=list)
    dim_status: dict[str, str] = field(default_factory=dict)
    errors: dict[str, tuple[str, str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for dim in Dim:
            self.dim_status.setdefault(dim.value, DimStatus.PENDING.value)


@dataclass
class TaskSummary:
    total_market_value: float | None = None
    total_pnl: float | None = None
    top3_concentration: float | None = None
