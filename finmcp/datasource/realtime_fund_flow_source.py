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
import time
from dataclasses import dataclass
from typing import Optional

from .. import cache, market_session, request_control
from ..config import CACHE_INTRADAY_TTL_SECONDS, FUND_FLOW_REALTIME_BUDGET_SECONDS
from . import gateway
from . import platform as pf
from .fund_flow_source import FundFlowRequest

logger = logging.getLogger("finmcp")

CAPABILITY = "realtime_fund_flow"
PROVIDER_ORDER_ENV = "REALTIME_FUND_FLOW_PROVIDERS"
DEFAULT_PROVIDER_ORDER = ("eastmoney_delay", "eastmoney", "eastmoney_gateway")

#: 一次分钟线阶段的传输超时。与平台里的 ``MINUTE_TIMEOUT_SECONDS`` 同一个数——
#: 链的总预算按它推导，两个值分家会让预算算少了。
MINUTE_STAGE_TIMEOUT_SECONDS = 15.0

#: 链的总预算在"最多 N 个分钟线平台 × 单次超时"之上再留的余量。缓存单飞等待
#: （``cache._INFLIGHT_WAIT_SECONDS`` = 30s）是最长的那一段：某个平台正在被
#: 另一个调用拉取时，这一级要等它出结果而不是重复发请求。
_CHAIN_WAIT_ALLOWANCE_SECONDS = 30.0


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
    return pf.configured_order(CAPABILITY, PROVIDER_ORDER_ENV, DEFAULT_PROVIDER_ORDER)


def _fetch_order(order: tuple, request: FundFlowRequest, status: Optional[dict]) -> Optional[RealtimeFundFlow]:
    resolved = pf.resolve(CAPABILITY, request, order=order, status=status)
    if resolved is None:
        return None
    flow = resolved.value
    return flow if flow.source else RealtimeFundFlow(**{**flow.__dict__, "source": resolved.source})


def _fetch_within_budget(
    order: tuple, request: FundFlowRequest, status: Optional[dict]
) -> Optional[RealtimeFundFlow]:
    """按顺序问，但整条链共用一个截止时间。

    ``pf.resolve`` 自己不知道时间：它有熔断、降级、契约校验，但没有"整条链最多花
    多久"。默认三级的事实是 3 × 15s，调小单次超时只是换个系数（AGENTS §三），所以
    编排层逐个平台调，用 ``chain_budget_seconds`` 当截止时间——过期的平台直接跳过，
    不再发请求、也不等它的缓存单飞。

    只对分钟线平台这样：``fund_flow_page`` 是编排层的事，不在这个顺序里执行。
    """
    deadline = time.monotonic() + effective_budget_seconds(order)
    for name in order:
        if name == "fund_flow_page":
            continue
        flow = resolve_stage(name, request, status=status, deadline=deadline)
        if flow is not None:
            return flow
    return None


def resolve(request: FundFlowRequest, *, status: Optional[dict] = None) -> Optional[RealtimeFundFlow]:
    """取一份当日累计资金流。取不到返回 None，调用方按"暂无"处理，不抛。"""
    order = configured_order()
    entry = cache.get_or_load(
        CACHE_NAMESPACE, request.secid, lambda: _fetch_within_budget(order, request, status)
    )
    return None if entry is None else entry.value


def resolve_stage(
    name: str,
    request: FundFlowRequest,
    *,
    status: Optional[dict] = None,
    deadline: Optional[float] = None,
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

    def load() -> Optional[RealtimeFundFlow]:
        if remaining is None:
            return _fetch_order((name,), request, status)
        try:
            with request_control.budget_scope(remaining):
                return _fetch_order((name,), request, status)
        except request_control.BudgetExceeded:
            logger.info("实时资金流 %s 预算用尽 secid=%s", name, request.secid)
            return None

    entry = cache.get_or_load(CACHE_NAMESPACE, f"{request.secid}:{name}", load)
    return None if entry is None else entry.value


#: 只剩这么多秒时不再开一次请求：连一次握手都不够，发出去只会白占一个出口，
#: 而出口被拒的代价由整批请求分担。
_MIN_STAGE_SECONDS = 0.05


def chain_budget_seconds(order: tuple) -> float:
    """一条实时链最坏要用多久。报告的编排层拿它给整条链设一个总上界。

    按**最大值**定，不按分位数（AGENTS §五）。每一级按它自己的最坏情况计：

    - 直连分钟线（``eastmoney_delay`` / ``eastmoney``）：传输超时
      ``MINUTE_STAGE_TIMEOUT_SECONDS``；若这一级正有另一个调用在拉，它是缓存单飞里
      的等待者，最多再等 ``_CHAIN_WAIT_ALLOWANCE_SECONDS``。两者不同时发生
      （等待者自己不发请求），取大的那个。
    - 网关（``eastmoney_gateway``）：**不能用传输超时估**。它每换一个出口都要先认证
      再发送，失败还要重试，最坏耗时是 ``GatewayClient.leader_budget(timeout)``——
      实测约 105s，是 15s 的七倍。用 15s 会把链尾低估一个量级。
    - ``fund_flow_page``：不在这个函数里算。页面有自己那组预算
      （``FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS`` 等），而且一次请求里所有标的
      共享同一份，不能按标的再乘一遍。

    链上重复写同一个平台只算一次：编排层对分钟线平台按名字去重（链上的重复
    没有意义，那一级没有自己的预算），所以 ``order`` 里的重复不放大这个值。

    这个函数算的是**各级最坏值之和**，给"这条链理论上可能花多久"一个答案。
    实际执行的截止时间还要受 ``FUND_FLOW_REALTIME_BUDGET_SECONDS`` 约束：
    两者取小的那个，见 ``effective_budget_seconds``。
    """
    minute_stages = {
        name for name in order
        if name != "fund_flow_page" and name in pf.registered(CAPABILITY)
    }
    if not minute_stages:
        return 0.0
    direct = max(MINUTE_STAGE_TIMEOUT_SECONDS, _CHAIN_WAIT_ALLOWANCE_SECONDS)
    gateway_in_order = "eastmoney_gateway" in minute_stages
    gateway_stage = 0.0
    if gateway_in_order:
        client = gateway.get_gateway_client()
        if client is not None:
            gateway_stage = client.leader_budget(minute_timeout())
        else:
            # 没配网关时这一级不发请求，只按一次直连的超时计（gateway_request 立刻返回）。
            gateway_stage = direct
    return (len(minute_stages) - int(gateway_in_order)) * direct + gateway_stage


def effective_budget_seconds(order: tuple) -> float:
    """这条链实际执行用的总预算。

    各级最坏值之和是一个**上界**，但把上界直接当成截止时间等于没有上限：默认配置下
    三级累加约 165s，一次 ``brief`` 就变成分钟级。所以再与配置的总预算取小：

    - ``FUND_FLOW_REALTIME_BUDGET_SECONDS`` > 0 时它是硬上限；
    - 配 0 表示不限，退回各级最坏值之和（只用于排查"是不是预算把它砍了"）。

    用尽后按"页面部分值 → 日表当天行 → 暂无"收尾，不会因为超预算就少印已经拿到的档。
    """
    structural = chain_budget_seconds(order)
    if FUND_FLOW_REALTIME_BUDGET_SECONDS <= 0:
        return structural
    return min(structural, FUND_FLOW_REALTIME_BUDGET_SECONDS) if structural else 0.0


def minute_timeout():
    """一次分钟线请求的 timeout 对象，供网关按它算最坏耗时。

    与平台里发给 ``requests.get`` 的值同源（``platforms.eastmoney.MINUTE_TIMEOUT_SECONDS``），
    两个数分家会让预算算少。
    """
    return request_control.capped_timeout(
        MINUTE_STAGE_TIMEOUT_SECONDS, MINUTE_STAGE_TIMEOUT_SECONDS
    )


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
    if clock.time() < market_session.LUNCH_END:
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
    """这一行能不能当"当日实时"印出来。

    三条：五档都是有限数；日期等于报告的数据日期（不能把昨天或更早的累计印成
    当日）；最后一根不落后于此刻应到的那一根太多（软过期拿回来的旧值不算）。

    ``day`` 为 None 时不判日期——报告没有数据日期时本来也没有"当日"可言，宁可
    用能拿到的数（那是渲染层的历史行为），只挡住陈旧和非有限值。
    """
    values = (flow.main_net, flow.xl_net, flow.l_net, flow.m_net, flow.s_net)
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool)
               and math.isfinite(v) for v in values):
        return False
    observed = _parse_observed(flow.time)
    if observed is None:
        return False
    if day is not None and observed.date() != day:
        return False
    if observed < expected_minute_time(now) - _MINUTE_LAG_TOLERANCE:
        return False
    return True


__all__ = [
    "CAPABILITY",
    "DEFAULT_PROVIDER_ORDER",
    "PROVIDER_ORDER_ENV",
    "RealtimeFundFlow",
    "configured_order",
    "resolve",
    "resolve_stage",
]
