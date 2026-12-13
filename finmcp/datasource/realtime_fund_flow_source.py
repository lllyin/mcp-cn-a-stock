"""无页面标的的盘中实时资金流。

报告里"资金流向"一段的当日五行，有页面的标的由浏览器加载 zjlx 页面拿到；科创50 这类
没有页面的标的，原先只能等 API 日线里出现当天那一行——而日线盘中没有当天，push2his 与
push2delay 都一样（2026-09-07 实测），于是盘中永远是"暂无实时资金流向"。

这一层补的就是那条路：push2delay 主机上的**分钟线** ``fflow/kline/get?klt=1`` 盘中可用，
每分钟一行，最后一行就是当日累计的主力、小单、中单、大单、超大单净流入，正是 zjlx 页面
"今日"栏背后的接口。2026-09-07 10:16 实测科创50 46 行，上证指数、茅台同样有；出口通畅时能到
push2delay（它不在伪装通道的接管名单里）。接口不给净占比，渲染层用净流入除以当日成交额算，
上证指数核对：43.28 亿 / 3181.89 亿 = 1.36%，页面写 1.35%。

默认只给没有页面的标的用；显式在顺序中加入 ``fund_flow_page`` 时，由报告层
按顺序调用页面和分钟线。页面不是同步平台，不从这里发起。

架构见 docs/architecture.md：请求复用 ``fund_flow_source.FundFlowRequest``（同一个 secid
规则），平台在 platforms/eastmoney.py，这里只定义契约、缓存和配置接线。
"""

from __future__ import annotations

import datetime
import logging
import math
import os
import time
from dataclasses import dataclass, replace
from typing import Optional

from .. import cache, market_session, request_control
from ..config import CACHE_INTRADAY_TTL_SECONDS, FUND_FLOW_REALTIME_BUDGET_SECONDS
from . import gateway
from . import platform as pf
from .fund_flow_source import FundFlowRequest

logger = logging.getLogger("finmcp")

CAPABILITY = "realtime_fund_flow"
PROVIDER_ORDER_ENV = "REALTIME_FUND_FLOW_PROVIDERS"
DEFAULT_PROVIDER_ORDER = ("eastmoney_delay", "eastmoney")

#: 一次分钟线阶段的传输超时。与平台里的 ``MINUTE_TIMEOUT_SECONDS`` 同一个数——
MINUTE_STAGE_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class RealtimeFundFlow:
    """当日累计到 ``time`` 为止的五档净流入，单位元。"""

    time: str                 # 最后一根分钟线的时刻，如 2026-09-07 10:16
    main_net: float
    xl_net: float             # 超大单
    l_net: float              # 大单
    m_net: float              # 中单
    s_net: float              # 小单
    name: str = ""
    source: str = ""

    def rows(self) -> tuple:
        """按报告里的顺序：主力、超大单、大单、中单、小单。"""
        return (
            ("主力", self.main_net),
            ("超大单", self.xl_net),
            ("大单", self.l_net),
            ("中单", self.m_net),
            ("小单", self.s_net),
        )


pf.define_capability(CAPABILITY, RealtimeFundFlow)

# 盘中 TTL 型、跟市场纪元走：同一批指数 brief / medium / full 三个工具先后各渲染一次，
# 没有它就是三次请求。值很小，不落盘。
CACHE_NAMESPACE = "realtime_fund_flow"

cache.register_namespace(cache.Namespace(
    name=CACHE_NAMESPACE,
    max_entries=64,
    epoch_bound=True,
    ttl_seconds=CACHE_INTRADAY_TTL_SECONDS,
    disk=False,
))


def configured_order() -> tuple:
    raw = pf.configured_order(CAPABILITY, PROVIDER_ORDER_ENV, DEFAULT_PROVIDER_ORDER)
    if "eastmoney_gateway" in raw and PROVIDER_ORDER_ENV not in os.environ:
        return tuple(name for name in raw if name != "eastmoney_gateway")
    return raw


def _fetch_order(order: tuple, request: FundFlowRequest, status: Optional[dict]) -> Optional[RealtimeFundFlow]:
    resolved = pf.resolve(CAPABILITY, request, order=order, status=status)
    if resolved is None:
        return None
    flow = resolved.value
    if not isinstance(flow, RealtimeFundFlow):
        return None
    return flow if flow.source else replace(flow, source=resolved.source)


def _fetch_within_budget(
    order: tuple, request: FundFlowRequest, status: Optional[dict],
    *, day: Optional[datetime.date] = None, deadline: Optional[float] = None,
) -> Optional[RealtimeFundFlow]:
    """按顺序问，但整条链共用一个截止时间。

    ``pf.resolve`` 自己不知道时间：它有熔断、降级、契约校验，但没有"整条链最多花
    多久"。默认三级的事实是 3 × 15s，调小单次超时只是换个系数（AGENTS §三），所以
    编排层逐个平台调，用 ``chain_budget_seconds`` 当截止时间——过期的平台直接跳过，
    不再发请求、也不等它的缓存单飞。

    只对分钟线平台这样：``fund_flow_page`` 是编排层的事，不在这个顺序里执行。
    """
    if deadline is None:
        deadline = time.monotonic() + effective_budget_seconds(order)
    for name in dict.fromkeys(order):
        if name == "fund_flow_page":
            continue
        flow = resolve_stage(name, request, status=status, deadline=deadline, day=day)
        if flow is not None:
            return flow
    return None


def resolve(
    request: FundFlowRequest, *, status: Optional[dict] = None,
    day: Optional[datetime.date] = None, deadline: Optional[float] = None,
) -> Optional[RealtimeFundFlow]:
    """取一份当日累计资金流。只缓存单源结果，每次按配置重新仲裁。"""
    order = tuple(name for name in configured_order() if name != "fund_flow_page")
    return _fetch_within_budget(order, request, status, day=day, deadline=deadline)


def resolve_stage(
    name: str,
    request: FundFlowRequest,
    *,
    status: Optional[dict] = None,
    deadline: Optional[float] = None,
    day: Optional[datetime.date] = None,
) -> Optional[RealtimeFundFlow]:
    """只问配置里的某一个平台。

    报告层按显式顺序编排"页面 → 分钟线"时，每个位置单独取——``resolve`` 会把
    整个顺序一次走完，那样报告层就看不到中间结果，也无法在某一级满足后停下。
    缓存键带上平台名：同一份秒级缓存不会被另一个平台的结果顶掉。

    ``deadline``（``time.monotonic()`` 的值）是整条链的截止时间，由
    ``chain_budget_seconds`` 推出。它必须真的穿进阻塞调用而不能只在外面看一眼：
    ``request_control.budget_scope`` 会把这次请求的 connect/read 超时夹到剩余时间，
    网关那一级的重试也按同一份预算走。没有它，链尾那一级最多能跑到自己的
    ``leader_budget``（三个出口各一遍认证加发送），整条链的上界就是空的。
    只剩不到 0.05 秒时直接不发——那点时间连一次握手都不够，发出去只会白占一个出口。
    """
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= _MIN_STAGE_SECONDS:
            logger.info("实时资金流 %s 预算已用尽，未发请求 secid=%s", name, request.secid)
            return None
    else:
        remaining = None

    def usable(flow: RealtimeFundFlow) -> bool:
        return is_usable(flow, day)

    def load() -> Optional[RealtimeFundFlow]:
        if deadline is not None and deadline - time.monotonic() <= _MIN_STAGE_SECONDS:
            return None
        request_control.check_cancelled()
        flow = _fetch_order((name,), request, status)
        request_control.check_cancelled()
        if flow is not None and not usable(flow):
            logger.info("实时分钟线不可用 source=%s secid=%s", name, request.secid)
            return None
        return flow

    def read():
        return cache.get_or_load(CACHE_NAMESPACE, f"{request.secid}:{name}", load, usable=usable)

    try:
        if remaining is None:
            entry = read()
        else:
            with request_control.budget_scope(remaining):
                entry = read()
    except request_control.BudgetExceeded:
        logger.info("实时资金流 %s 预算用尽 secid=%s", name, request.secid)
        return None
    if deadline is not None and time.monotonic() >= deadline:
        return None
    return None if entry is None else entry.value


#: 只剩这么多秒时不再开一次请求：连一次握手都不够，发出去只会白占一个出口，
#: 而出口被拒的代价由整批请求分担。
_MIN_STAGE_SECONDS = 0.05


def chain_budget_seconds(order: tuple) -> float:
    """现有传输、单飞和页面等待的串行上限；不按分位数裁掉后备源。"""
    from . import http_channel, realtime_ff

    plain = request_control.timeout_seconds(MINUTE_STAGE_TIMEOUT_SECONDS)
    managed = http_channel.installed_mode() == "impersonate"
    total = 0.0
    for name in dict.fromkeys(order):
        if name == "fund_flow_page":
            total += realtime_ff.realtime_page_budget_seconds()
        elif name == "eastmoney_gateway":
            client = gateway.get_gateway_client()
            if client is not None:
                leader = client.leader_budget(minute_timeout())
                # 显式网关 follower 最迟可等一个完整 leader，再尝试成为 leader。
                total += cache._INFLIGHT_WAIT_SECONDS + 2 * leader
        elif name == "eastmoney" and managed:
            total += cache._INFLIGHT_WAIT_SECONDS + http_channel._http_budget_seconds(
                {"timeout": MINUTE_STAGE_TIMEOUT_SECONDS},
                http_channel.IMPERSONATE_RETRY, http_channel.IMPERSONATE_TIMEOUT_SECONDS,
            )
        elif name in pf.registered(CAPABILITY):
            total += cache._INFLIGHT_WAIT_SECONDS + plain
    return total


def effective_budget_seconds(order: tuple) -> float:
    """显式正值收紧结构上限；0（包括未配置）保留各级预算。"""
    structural = chain_budget_seconds(order)
    if FUND_FLOW_REALTIME_BUDGET_SECONDS > 0:
        return min(structural, FUND_FLOW_REALTIME_BUDGET_SECONDS)
    return structural


def minute_timeout():
    """显式网关使用的传输超时（不含等待和认证）。"""
    from .http_channel import EASTMONEY_FALLBACK_TIMEOUT_SECONDS

    return request_control.capped_timeout(MINUTE_STAGE_TIMEOUT_SECONDS, EASTMONEY_FALLBACK_TIMEOUT_SECONDS)


#: 分时线在每根 K 线收口之后才更新，收盘那一刻上游还要整理一会儿。分钟线最后一根
#: 落后于"此刻应到的那一根"超过这个容差，就当它不是实时。
_MINUTE_LAG_TOLERANCE = datetime.timedelta(minutes=5)


def expected_minute_time(now: Optional[datetime.datetime] = None) -> datetime.datetime:
    """此刻上证指数分钟线**应当**已经收口的最后一根（上海时间，naive 比较用）。

    09:31 才有第一根；午休和收盘之后停在最后一个收口时刻；盘前取前一交易日 15:00。
    "应当"是关键：只用它判断一行旧得离谱，不用它冒充行情时间。
    """
    moment = market_session.now_shanghai(now)
    day = moment.date()
    clock = moment.replace(tzinfo=None)
    if not market_session._is_trading_day(day) or clock.time() < datetime.time(9, 31):
        # 盘前（含非交易日）最后一根就是上一交易日的收盘那一根。
        previous = market_session._previous_trading_day(day)
        return datetime.datetime.combine(previous, market_session.CLOSE)
    if clock.time() < market_session.LUNCH_START:
        return clock.replace(second=0, microsecond=0)
    if clock.time() < datetime.time(13, 1):
        return datetime.datetime.combine(day, datetime.time(11, 30))
    if clock.time() < market_session.CLOSE:
        return clock.replace(second=0, microsecond=0)
    return datetime.datetime.combine(day, market_session.CLOSE)


def _parse_observed(text: str) -> Optional[datetime.datetime]:
    try:
        return datetime.datetime.strptime(str(text).strip(), "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return None


def is_usable(
    flow: RealtimeFundFlow, day: Optional[datetime.date], *, now: Optional[datetime.datetime] = None
) -> bool:
    """五档有限、报告日期和会话对齐，且不领先或滞后过多交易分钟。"""
    values = (flow.main_net, flow.xl_net, flow.l_net, flow.m_net, flow.s_net)
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
               and math.isfinite(v) for v in values):
        return False
    observed = _parse_observed(flow.time)
    if observed is None:
        return False
    expected = expected_minute_time(now)
    if observed.date() != (day or expected.date()) or observed.date() != expected.date():
        return False
    morning_end = datetime.datetime.combine(expected.date(), market_session.LUNCH_START)
    afternoon_open = datetime.datetime.combine(expected.date(), market_session.LUNCH_END)
    if observed > expected or not (
        datetime.time(9, 31) <= observed.time() <= market_session.LUNCH_START
        or market_session.LUNCH_END < observed.time() <= market_session.CLOSE
    ):
        return False
    lag = expected - observed
    if observed <= morning_end and expected > afternoon_open:
        lag -= afternoon_open - morning_end
    return lag <= _MINUTE_LAG_TOLERANCE


__all__ = [
    "CAPABILITY",
    "DEFAULT_PROVIDER_ORDER",
    "PROVIDER_ORDER_ENV",
    "RealtimeFundFlow",
    "configured_order",
    "resolve",
    "resolve_stage",
]
