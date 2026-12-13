"""
CN Stock 数据源实现

综合使用 AkShare 和 efinance 获取 A 股行情数据。
"""

import asyncio
import collections
import functools
import json
import logging
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import numpy as np

from ..config import (
    AKSHARE_PROXY_ENABLED,
    AKSHARE_PROXY_IP,
    AKSHARE_PROXY_PASSWORD,
    AKSHARE_PROXY_RETRY,
    FETCH_MAX_IN_FLIGHT,
    FETCH_MAX_WORKERS,
    FINANCE_CACHE_MAX_ENTRIES,
    FINANCE_CACHE_TTL_SECONDS,
    FUND_FLOW_PAGE_CONCURRENCY,
    FUND_FLOW_PAGE_ENABLED,
    FUND_FLOW_EMPTY_PROBE_SECONDS,
    FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS,
    CACHE_FUND_FLOW_MAX_ROWS,
    FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS,
    SH_INDICES,
    SOURCE_BREAKER_COOLDOWN_SECONDS,
    SOURCE_BREAKER_ENABLED,
    SOURCE_BREAKER_OPEN_AFTER_FAILURES,
    SZ_INDICES,
)
from .. import cache, request_control
from . import basic_info, gateway
from .. import market_session
from .base import DataSource, FetchRequirements, StockData
from .breaker import SourceBreaker  # noqa: F401  原地定义已抽到 breaker.py，这里保留名字给旧引用
from .http_channel import (
    impersonated_hosts_degraded,
    install_http_channel,
    installed_mode,
)
from ..observability import bind_log_context, log_context

logger = logging.getLogger("finmcp")

_FETCH_FAILURE_MARKER = "_fetch_failure"


def _fetch_failure(source: str) -> Dict[str, str]:
    """Return an internal sentinel for a source that failed or was unavailable."""
    return {_FETCH_FAILURE_MARKER: source}


def _is_fetch_failure(result) -> bool:
    """Whether a fetch result carries the failure sentinel."""
    return isinstance(result, dict) and _FETCH_FAILURE_MARKER in result


def _counting_gateway_sends(func):
    """包一层，让 func 在工作线程里跑完后连同它发出去的网关请求数一起返回。

    网关按线程记账，所以计数必须在同一个工作线程里读。保留原函数名：线程池的
    ``Data task`` 日志按名字统计各阶段耗时。
    """
    @functools.wraps(func)
    def run(*args):
        before = gateway.gateway_sends_in_current_thread()
        result = func(*args)
        return result, gateway.gateway_sends_in_current_thread() - before
    return run


# The K-line tier gets a breaker because it has an equivalent fallback; the
# HTTP fund-flow tier does not, since skipping it would return the same empty
# result without buying anything.
#
# 带上降级判据：这个源打的是 push2his.eastmoney.com，正是 IMPERSONATED_HOSTS 之一。
# 伪装通道一进冷却，它的请求就退回原生 requests，而那台主机被列进名单的理由就是
# 它拒绝原生 requests——冷却期内每次尝试都是已知必败。2026-09-05 实测这段
# 空转的代价：8 次 K 线调用各 12.9~14.7s，占该窗口 K 线总耗时的 87%。
_KLINE_BREAKER = SourceBreaker(
    "eastmoney_kline",
    SOURCE_BREAKER_OPEN_AFTER_FAILURES,
    SOURCE_BREAKER_COOLDOWN_SECONDS,
    degraded=impersonated_hosts_degraded,
)

# The page fallback deliberately gets none: it is the last free tier before the
# paid gateway. A futile page load costs seconds; skipping it costs credits.
# The browser layer keeps its own breaker for the realtime path (realtime_ff
# ._PAGE_BREAKER) — that one exists to stop captcha storms, not to save money.


# 兜底 K 线的帧归一逻辑搬到了 kline_frame，好让 provider 直接用而不产生循环依赖。
# 这些名字仍从本模块可见：外部按 cn_stock_source.<name> 取的地方不用改。
from . import finance_source, fund_flow_source, kline_source
from .kline_frame import (  # noqa: F401
    FALLBACK_FRAME_COLUMNS,
    _FALLBACK_REQUIRED,
    _INDEX_CODE_PREFIXES,
    _UNSUPPORTED_ERRORS,
    _as_date,
    _finalize_fallback_frame,
    _is_index_code,
    _market_prefixed_symbol,
    _normalize_volume_to_lots,
    upsert_intraday_bar,
)

def check_is_index(symbol: str, name: str) -> bool:
    """判定是否为指数的辅助函数"""
    if not symbol:
        return False
    
    market = symbol[:2].upper()
    code = symbol[2:]
    
    # 1. 优先根据配置中的显式名单判定
    if market == "SH" and code in SH_INDICES:
        return True
    if market == "SZ" and code in SZ_INDICES:
        return True
        
    # 2. 备选方案：通过名称猜测 (增加类型校验防止 float 类型报错)
    if name and isinstance(name, str) and ("指数" in name or "Index" in name):
        return True
    
    # 特别前缀处理
    if symbol.startswith(("SZ39", "SH93")):
        return True
    return False

# Exactly one outbound HTTP channel, and it must be installed before efinance is
# imported; see http_channel for why the import order is load bearing.
install_http_channel(
    proxy_enabled=AKSHARE_PROXY_ENABLED,
    proxy_gateway=AKSHARE_PROXY_IP,
    proxy_token=AKSHARE_PROXY_PASSWORD,
    proxy_retry=AKSHARE_PROXY_RETRY,
)

import efinance as ef

# 线程池用于执行同步的调用
_executor = ThreadPoolExecutor(
    max_workers=FETCH_MAX_WORKERS,
    thread_name_prefix="cn-stock-data",
)
_DATA_FETCH_SLOTS_ATTR = "_cn_stock_data_fetch_slots"
_FINANCE_INFLIGHT_ATTR = "_cn_stock_finance_inflight"
_FUND_FLOW_TAIL_INFLIGHT_ATTR = "_cn_stock_fund_flow_tail_inflight"
_FUND_FLOW_PAGE_SLOTS_ATTR = "_cn_stock_fund_flow_page_slots"
_FUND_FLOW_PAGE_BUDGET_ATTR = "_cn_stock_fund_flow_page_budgets"
# 同时记住多少个请求的预算。请求预算只活 8 秒，正常情况下这张表里只有几条；
# 上限是防"日志上下文缺失导致 key 退化"之类的意外把它撑爆。
_FUND_FLOW_PAGE_BUDGET_MAX_ENTRIES = 256
# 预算到期后还要把记录留多久。见 _fund_flow_page_wait_budget 里的说明：一到期
# 就删等于允许无限续期。取 60 秒——远长于一次请求，又不至于让表堆积。
_FUND_FLOW_PAGE_BUDGET_GRACE_SECONDS = 60.0
_finance_cache: dict[str, tuple[float, Dict]] = {}
_finance_cache_lock = threading.Lock()


def _get_data_fetch_slots() -> asyncio.Semaphore:
    """Return a limiter owned by the current event loop."""
    loop = asyncio.get_running_loop()
    slots = getattr(loop, _DATA_FETCH_SLOTS_ATTR, None)
    if slots is None:
        slots = asyncio.Semaphore(FETCH_MAX_IN_FLIGHT)
        setattr(loop, _DATA_FETCH_SLOTS_ATTR, slots)
    return slots


def _get_fund_flow_page_slots() -> asyncio.Semaphore:
    """Return the page-fallback limiter owned by the current event loop."""
    loop = asyncio.get_running_loop()
    slots = getattr(loop, _FUND_FLOW_PAGE_SLOTS_ATTR, None)
    if slots is None:
        slots = asyncio.Semaphore(FUND_FLOW_PAGE_CONCURRENCY)
        setattr(loop, _FUND_FLOW_PAGE_SLOTS_ATTR, slots)
    return slots


def _fund_flow_page_wait_budget(request_id: str) -> float:
    """这个标的还能为等名额花多少秒。

    要解决的是"同一个请求里的标的在互相抢名额"：``mcp_app`` 对 raw_symbols 是
    ``asyncio.gather`` 全并发，每个标的各自独立地去抢那几个名额，输给自己兄弟的
    那几个在碰到上游之前就被判了缺数据。按标的计时表达不了"这一批整体值得等多久"，
    所以预算按 ``request_id`` 归集，第一个标的进来时开始计时。

    返回值已经和单标的上限 ``FALLBACK_WAIT_SECONDS`` 取过小：前者管整批，后者管
    单个，两个都置 0 就退回"不等，直接跳过"的老行为。
    """
    per_symbol = FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS
    if FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS <= 0:
        return per_symbol

    loop = asyncio.get_running_loop()
    budgets = getattr(loop, _FUND_FLOW_PAGE_BUDGET_ATTR, None)
    if budgets is None:
        budgets = {}
        setattr(loop, _FUND_FLOW_PAGE_BUDGET_ATTR, budgets)

    now = time.monotonic()
    # 就地剪枝，和 _page_cache 一个模式：不引入后台任务，也不让表无界增长。
    #
    # 必须留一段宽限期，不能一到期就删：到期正是"这一批预算已经用尽"的状态，
    # 删掉它下一个标的就会拿到一份全新的预算，于是 40 个标的的批次可以无限续期，
    # 预算这层等于不存在。宽限期要长于一次请求的合理时长。
    horizon = now - _FUND_FLOW_PAGE_BUDGET_GRACE_SECONDS
    for stale in [k for k, deadline in budgets.items() if deadline < horizon]:
        budgets.pop(stale, None)
    if len(budgets) >= _FUND_FLOW_PAGE_BUDGET_MAX_ENTRIES:
        budgets.pop(next(iter(budgets)), None)

    # request_id 缺失时（直接调用、测试）退化成每个标的独享一份预算，而不是让
    # 所有调用共享同一个 key —— 那会让互不相关的调用互相扣预算。
    if not request_id or request_id == "-":
        return per_symbol

    deadline = budgets.get(request_id)
    if deadline is None:
        deadline = now + FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS
        budgets[request_id] = deadline
    return min(per_symbol, max(0.0, deadline - now))


def _release_data_fetch_slot(slots: asyncio.Semaphore, future: asyncio.Future) -> None:
    slots.release()
    if not future.cancelled():
        future.exception()


def _get_finance_inflight() -> dict[str, asyncio.Task[Optional[Dict]]]:
    """Return the current event loop's finance singleflight registry."""
    loop = asyncio.get_running_loop()
    inflight = getattr(loop, _FINANCE_INFLIGHT_ATTR, None)
    if inflight is None:
        inflight = {}
        setattr(loop, _FINANCE_INFLIGHT_ATTR, inflight)
    return inflight

@dataclass
class _FundFlowTailFlight:
    task: asyncio.Task
    waiters: int = 0


def _get_fund_flow_tail_inflight() -> dict[str, _FundFlowTailFlight]:
    """Return the current event loop's fund-flow-tail singleflight registry."""
    loop = asyncio.get_running_loop()
    registry = getattr(loop, _FUND_FLOW_TAIL_INFLIGHT_ATTR, None)
    if registry is None:
        registry = {}
        setattr(loop, _FUND_FLOW_TAIL_INFLIGHT_ATTR, registry)
    return registry


def _complete_fund_flow_tail(registry, key, flight) -> None:
    if registry.get(key) is flight:
        registry.pop(key, None)
    if not flight.task.cancelled():
        flight.task.exception()


def _complete_finance_inflight(
    inflight: dict[str, asyncio.Task[Optional[Dict]]],
    cache_key: str,
    task: asyncio.Task[Optional[Dict]],
) -> None:
    if inflight.get(cache_key) is task:
        inflight.pop(cache_key, None)
    if not task.cancelled():
        task.exception()


def _prune_finance_cache(now: float, *, reserve_entry: bool = False) -> tuple[int, int]:
    """Remove expired and oldest finance entries while holding the cache lock."""
    expired_codes = [
        code
        for code, (cached_at, _) in _finance_cache.items()
        if now - cached_at > FINANCE_CACHE_TTL_SECONDS
    ]
    for code in expired_codes:
        _finance_cache.pop(code, None)

    evicted = 0
    target_size = FINANCE_CACHE_MAX_ENTRIES - 1 if reserve_entry else FINANCE_CACHE_MAX_ENTRIES
    while len(_finance_cache) > target_size:
        oldest_code = min(_finance_cache, key=lambda code: _finance_cache[code][0])
        _finance_cache.pop(oldest_code, None)
        evicted += 1
    return len(expired_codes), evicted


def _execute_timed(
    func, args, requested_at, submitted_at, request_id, tool, symbol, cancel_event
):
    started_at = time.perf_counter()
    try:
        # 线程池的 worker 线程有自己的一份 contextvars，默认全是 "-"。不在这里补绑
        # 一次的话，同步函数内部打出来的日志——K 线失败、兜底、熔断打开——全都没有
        # request_id，而它们恰恰是排查时最需要和入口那条串起来的几行。
        previous_cancel_event = gateway.set_current_request_cancel_event(cancel_event)
        try:
            with bind_log_context(request_id=request_id, tool=tool, symbol=symbol):
                request_control.check_cancelled()
                return func(*args)
        finally:
            gateway.restore_current_request_cancel_event(previous_cancel_event)
    finally:
        logger.debug(
            "Data task %s request_id=%s tool=%s symbol=%s "
            "admission=%.3fs queue=%.3fs service=%.3fs",
            func.__name__,
            request_id,
            tool,
            symbol,
            submitted_at - requested_at,
            started_at - submitted_at,
            time.perf_counter() - started_at,
        )


async def _run_in_executor(func, *args):
    """在有界线程池中运行同步函数。"""
    requested_at = time.perf_counter()
    slots = _get_data_fetch_slots()
    await slots.acquire()
    submitted_at = time.perf_counter()
    request_id, tool, symbol = log_context()
    loop = asyncio.get_running_loop()
    cancel_event = threading.Event()
    try:
        future = loop.run_in_executor(
            _executor,
            _execute_timed,
            func,
            args,
            requested_at,
            submitted_at,
            request_id,
            tool,
            symbol,
            cancel_event,
        )
    except BaseException:
        slots.release()
        raise

    # A cancelled MCP request cannot stop a synchronous network call that is
    # already running. Keep its permit until the executor future truly ends.
    future.add_done_callback(
        lambda completed: _release_data_fetch_slot(slots, completed)
    )
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        # run_in_executor 的同步函数不能被 asyncio 直接取消；把信号传进网关层，
        # 让它至少停止 leader/follower 等待和后续重试。正在进行的 HTTP 调用仍由
        # 自己的短超时收尾，不能在任意 Python 线程安全地强杀。
        cancel_event.set()
        raise


# ── 资金流 / 基本数据的缓存包装 ──────────────────────────────────────────────
# 放模块级而不是方法里，是为了让测试能不建数据源实例就单独验行数守卫。


def _fund_flow_rows(value) -> int:
    if not isinstance(value, dict) or _is_fetch_failure(value):
        return 0
    frame = value.get("fund_flow")
    return 0 if frame is None else len(frame)


def _fund_flow_satisfies(value, need) -> bool:
    """编排层手上的资金流结果（dict）满足这次查询的需求吗。复用链上的同一判定。

    页面兜底最多 120 行，不是全量历史：钉日期超出窗口时不能算满足，所以页面
    给的结果在这里按"非全量"判——哪怕它没标 complete。合并结果（provider 里
    带 page_fallback 的复合名）同理：里面有页面给的行，就不能按全量短路。
    """
    if value is None:
        # 这一维根本没取（requirements 没要）。生产里不会出现在这里——外层已按
        # requirements.fund_flow 拦过——保持和 needs_page(None) 一致的"不缺"。
        return True
    if _is_fetch_failure(value):
        return False
    frame = value.get("fund_flow")
    if frame is None or len(frame) == 0:
        return False
    complete = value.get("complete", True) and "page_fallback" not in value.get("provider", "")
    history = fund_flow_source.FundFlowHistory(frame=frame, complete=complete)
    return fund_flow_source.satisfies(history, need)


def _frame_last_date(frame):
    """帧最后一行的日期（``日期`` 列）。取不到返回 None——无从判断，不是缺失。"""
    if frame is None or len(frame) == 0 or "日期" not in frame.columns:
        return None
    try:
        return datetime.strptime(str(frame["日期"].iloc[-1])[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _fund_flow_last_date(value):
    """资金流结果最后一行的日期。失败哨兵/空帧一律 None。"""
    if not isinstance(value, dict) or _is_fetch_failure(value):
        return None
    return _frame_last_date(value.get("fund_flow"))


def _kline_last_date(kline_value):
    """K 线结果最后一根的日期——就是报告开头那个"数据日期"。"""
    if not isinstance(kline_value, dict):
        return None
    return _frame_last_date(kline_value.get("adjusted"))


def _settled_trading_day() -> "datetime.date":
    """东财今日栏此刻渲染的是哪一天的结算数据：开盘起算今天，盘前/非交易日算
    上一个交易日。今日栏在服务端渲染、与页面加载时刻一致——拿它当合成的锚
    点而不是墙钟：盘前（K 线最后一根是昨天、墙钟已是今天）和周末今日栏给
    的都是这一天的值，与 K 线最后一根一致时就能合成，不再误杀盘前与周末。
    """
    now = market_session.now_shanghai()
    today = now.date()
    if market_session._is_trading_day(today) and now.time() >= market_session.OPEN:
        return today
    return market_session._previous_trading_day(today)


def _fund_flow_date_gate_armed(kline_day) -> bool:
    """"资金流最后一行 == 数据日期"这道门此刻武装吗。

    数据日期是今天、且还没到当日资金流行落地的时刻（FINAL_TIME）：不武装。
    窗口内五档走实时路径（research.py 的 Playwright/provider 分支），不读帧的
    最后一行，"帧止于昨天"在该时段不构成不一致；为它付一次页面加载，买到的
    大概率也是还没落地的行。数据日期是过去的交易日（周末、盘前）或今天已过了
    final：那是已收盘的确定值，武装。
    """
    if kline_day is None:
        return False
    now = market_session.now_shanghai()
    return not (kline_day == now.date() and now.time() < market_session.FINAL_TIME)


def _fund_flow_lags_kline(value, kline_day) -> bool:
    """资金流帧的最后一行比数据日期旧吗——旧就是和报告开头的日期不一致。

    只认"资金流落后"（``<``）：资金流比 K 线新是 K 线那一维旧了，往资金流的
    链尾走（页面/网关）修不了它。两边有一个取不到日期就无从判断，不拦。
    """
    flow_day = _fund_flow_last_date(value)
    if flow_day is None or kline_day is None:
        return False
    return flow_day < kline_day


# ── 空探测止损：行在上游不存在 ≠ 我们被拒 ──────────────────────────────────
#
# 对齐门面对的两种失败要分开：被拒是间歇性的，下一次可能成功，所以页面不熔断
# （f8f6b66）；而"目标日的行在上游根本不存在"在落地前是确定性的——页面/网关
# 都应答了、帧里也确实没有那一天，再试多少次结果都一样。不记下来止损的话，
# 每个请求都可能为对齐门重复加载页面或发送代理请求。
#
# 只记"学到了"：应答了、帧非空、但帧止于目标日之前。滑块/拒绝/超时都是什么
# 都没学到，不记，下个请求照常重试。记录按腿分开——页面学不到网关的事（不同
# 出口），网关学不到的事页面也替代不了。
#
# 独立有界结构，不往缓存帧上挂：epoch_bound 的缓存域在收盘纪元不过期，挂上
# 就等于把这个结论冻 16-64 小时。重启忘掉没关系——它是省钱机制，行落地后
# 免费的同步链立刻对齐， correctness 不依赖它。
_FUND_FLOW_EMPTY_PROBE_MAX = 512
_fund_flow_empty_probes: "collections.OrderedDict[tuple, dict]" = collections.OrderedDict()


def _empty_probe_fresh(symbol: str, target_day, leg: str) -> Optional[float]:
    """（标的, 目标日, 腿）的有效空探测的时刻；没有或过期返回 None。"""
    if target_day is None:
        return None
    with _empty_probe_lock:
        entry = _fund_flow_empty_probes.get((symbol, str(target_day)))
        if entry is None:
            return None
        learned_at = entry.get(leg)
        if learned_at is None:
            return None
        if time.monotonic() - learned_at > FUND_FLOW_EMPTY_PROBE_SECONDS:
            return None
        return learned_at


def _record_empty_probe(symbol: str, target_day, leg: str) -> None:
    """记下（标的, 目标日, 腿）探到了"行不存在"。LRU 封顶并顺手清过期项。"""
    if target_day is None:
        return
    key = (symbol, str(target_day))
    with _empty_probe_lock:
        entry = _fund_flow_empty_probes.setdefault(key, {})
        entry[leg] = time.monotonic()
        _fund_flow_empty_probes.move_to_end(key)
        if len(_fund_flow_empty_probes) > _FUND_FLOW_EMPTY_PROBE_MAX:
            _fund_flow_empty_probes.popitem(last=False)
        if len(_fund_flow_empty_probes) > _FUND_FLOW_EMPTY_PROBE_MAX // 2:
            now = time.monotonic()
            for stale_key in [k for k, v in _fund_flow_empty_probes.items()
                              if all(now - t > FUND_FLOW_EMPTY_PROBE_SECONDS
                                     for t in v.values())]:
                _fund_flow_empty_probes.pop(stale_key, None)


#: 空探测结构的锁。自成一把：这一层只管资金流对齐门，别和通道层的锁混用。
_empty_probe_lock = threading.Lock()


def _is_finite_flow_value(value) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _gateway_flow_missing_required_data(value, need) -> bool:
    """完整形状也可能缺目标日、历史行或表格字段，不能据此跳过后续源。"""
    frame = value["fund_flow"]
    history_rows = need.history_rows if need is not None else 0
    if need is not None and need.pinned_date:
        dates = frame["日期"].astype(str).str[:10]
        if not (dates == need.pinned_date).any():
            return True
        frame = frame[dates <= need.pinned_date]
    if need is not None and len(frame) < need.observed_history_rows:
        return True
    columns = fund_flow_source.FUND_FLOW_COLUMNS[1 if history_rows else 3:]
    return any(
        not _is_finite_flow_value(cell)
        for row in frame.tail(history_rows or 1).reindex(columns=columns).itertuples(index=False, name=None)
        for cell in row
    )


def _fund_flow_needs_more(value, need, kline_day) -> bool:
    """手上的资金流结果还要不要往链尾走（页面/网关）。两道后置闸门共用。

    两个理由任一成立就走：没满足需求（行数/钉日期），或者满足了对不上数据日期
    （滞后的完整帧也是错的数据）。钉日期查询不查新旧——它的目标是钉住的那一天，
    由 satisfies 的精确命中判定管。
    """
    uses_gateway = isinstance(value, dict) and "eastmoney_gateway" in (value.get("provider") or "").split("+")
    coverage_need = need
    if uses_gateway and need is not None and need.observed_history_rows:
        coverage_need = replace(need, history_rows=need.observed_history_rows)
    if not _fund_flow_satisfies(value, coverage_need):
        return True
    if uses_gateway and _gateway_flow_missing_required_data(value, need):
        return True
    if need is not None and need.pinned_date:
        return False
    if not _fund_flow_date_gate_armed(kline_day):
        return False
    return _fund_flow_lags_kline(value, kline_day)


def _merge_fund_flow(current, new) -> Optional[Dict]:
    """按日期并集合并两份资金流结果；同日只补空字段。

    "行数多的赢"会把对齐的一行换成不对齐的一整份（盘后 delay 给当天 1 行、
    页面给 120 行止于昨天，120 > 1 就把今天丢了）——所以改成并集：新源补上
    旧源没有的日期。同一天的行按字段合并：配置顺序就是权威顺序：
    已有非空值由先到的源保留，空字段由后到的源补齐。

    每行记一行来路（``_src`` 列）：容差是它的属性——API 行是精确值，页面行经
    两位小数渲染。合并前帧级 provider 碰巧等于行级来路，合并后就破了，一致性
    检测按错容差会把真数据判成"被扰动"（实测一帧 86 条误报）。列跟帧进缓存，
    records 序列化天然带它走。

    ``complete`` 只在任一源明确为全量时置 True（网关/主源 = 全量历史）；否则不
    带——delay 的"只有一行"标记在合并补上历史后就过时了，够不够由行数/钉日期/
    日期对齐各自判，不靠默认值。
    """
    if not isinstance(new, dict) or _is_fetch_failure(new):
        return None
    new_frame = new.get("fund_flow")
    if new_frame is None or len(new_frame) == 0:
        return None
    if not isinstance(current, dict) or _is_fetch_failure(current):
        return dict(new)
    current_frame = current.get("fund_flow")
    if current_frame is None or len(current_frame) == 0:
        return dict(new)

    import pandas as pd

    current_frame = current_frame.copy()
    new_frame = new_frame.copy()
    current_src = current.get("provider") or "unknown"
    new_src = new.get("provider") or "unknown"
    if "_src" not in current_frame.columns:
        current_frame["_src"] = current_src
    if "_src" not in new_frame.columns:
        new_frame["_src"] = new_src

    # 所有标准列都应存在，但合并不能因旧缓存或新源少一列而丢弃整帧。
    # 缺列按空值处理，后续源仍可补上。
    for column in new_frame.columns:
        if column not in current_frame.columns:
            current_frame[column] = pd.NA

    numeric_columns = set(fund_flow_source.FUND_FLOW_COLUMNS[1:])

    def missing(value, column) -> bool:
        if column in numeric_columns:
            return not _is_finite_flow_value(value)
        try:
            result = pd.isna(value)
            if result is pd.NA:
                return True
            return bool(result) if not hasattr(result, "__len__") else False
        except (TypeError, ValueError):
            return value is None

    new_by_day = {}
    for _, row in new_frame.iterrows():
        new_by_day.setdefault(str(row["日期"])[:10], row)

    changed = False
    for index, row in current_frame.iterrows():
        day = str(row["日期"])[:10]
        incoming = new_by_day.get(day)
        if incoming is None:
            continue
        row_changed = False
        for column in new_frame.columns:
            if column in {"日期", "_src"} or column not in current_frame.columns:
                continue
            if missing(current_frame.at[index, column], column) and not missing(incoming[column], column):
                current_frame.at[index, column] = incoming[column]
                changed = True
                row_changed = True

        # 一行可能由两个源共同构成，保留这个事实供容差选择和告警映射使用。
        if row_changed and current_frame.at[index, "_src"] != incoming.get("_src", new_src):
            current_frame.at[index, "_src"] = (
                f"{current_frame.at[index, '_src']}+{incoming.get('_src', new_src)}"
            )

    have = {str(d)[:10] for d in current_frame["日期"]}
    add = new_frame[[str(d)[:10] not in have for d in new_frame["日期"]]]
    if len(add) > 0:
        changed = True
    combined = pd.concat([current_frame, add])
    merged = (
        combined
        .assign(_k=[str(d)[:10] for d in combined["日期"]])
        .sort_values("_k")
        .drop(columns="_k")
        .reset_index(drop=True)
    )
    complete_changed = current.get("complete") is not True and new.get("complete") is True
    if not changed and not complete_changed:
        return None

    result = dict(current)
    result["fund_flow"] = merged
    result.pop("complete", None)
    if current.get("complete") is True or new.get("complete") is True:
        result["complete"] = True
    result["provider"] = f'{current.get("provider", "?")}+{new.get("provider", "?")}'
    return result


def _fund_flow_report_incomplete(value, need, supply) -> bool:
    """这份资金流**没覆盖本次请求**吗——报告缓存拦不拦就看它。三条独立的理由，任一成立即拦。

    1. ``supply.short``：报告里会印那句"只取到 N/M"。渲染层用的是**同一个** ``supply``
       （同样的资金流日期数组、同报告的 K 线日期数组、同一个 limit、同一个钉的日期），
       所以那句出现时这里必为真，反之亦然——不会出现"印了短供却照常进缓存"。
    2. 源自己声明这不是全份（``complete=False``，push2delay 那一行就是）：迁移前一直拦，
       保留。它防的是"下一次可能就落地了"的瞬时状态，和行数满不满是两件事。只认显式的
       ``False``——页面兜底的返回不带这个键，不能被这条误判成部分帧。
    3. 钉了那一天而这一帧里没有它。行数看不出来：表里照样凑得出 limit 行，只是全是别的
       日子，读者看到的"数据日期"却是查的那一天。

    第 3 条的基准也换成 ``supply.want``：新股只有 20 个交易日、页面给满 20 行时那是齐全，
    不是缺 40 行——按 ``limit`` 判就会把它拦成永久回源。K 线那一维没给日期时 ``want`` 为
    0（无从判断该有几行），退回按请求行数原样判，宁可保守拦一次。

    三条都按**行**判，不看行内的列：当日五档只给到三档时这一帧照样入库。这不是漏判的
    口径，是有意的分工——缺档由渲染层的 ``当日资金流只取到部分档`` 注记和 ``degraded=``
    计数负责，它量出来确实会整晚停在缺档版本上，再把"列补齐"加成拦缓存的理由。反过来
    现在就拦有风险：某些标的的今日栏本来就只有三档，那是永久状态而不是瞬时缺，一拦就
    是每次全额回源（行数那一侧已经栽过一次，见 brief 的 partial 说明）。
    """
    if supply.short:
        return True
    if value.get("complete") is False:
        return True
    if need is None:
        return False
    capped = fund_flow_source.FundFlowNeed(
        history_rows=supply.want or need.history_rows,
        pinned_date=need.pinned_date,
    )
    return not _fund_flow_satisfies(value, capped)


def _truncate_fund_flow(value: Optional[Dict], keep: int) -> Optional[Dict]:
    """只留最新 ``keep`` 行。

    主源 lmt=0 给全部历史，老标的数千行、一条 182 KiB（1200 行实测），条数上限
    乘上去就不是可忽略的内存了。

    ``keep`` 取 ``max(CACHE_FUND_FLOW_MAX_ROWS, 本次要渲染的行数)``,不是死的 250。
    因为截断的是**返回值本身**（``get_or_load`` 存的就是 loader 给的那份），
    砍到固定 250 会让 ``fund_flow_limit=300`` 的请求永远只拿到 250 行——那是缓存
    把数据变少了,正是 AGENTS §一 禁止的。抬高上限之后内存仍然有界:界由调用方
    自己要渲染多少行决定,要得多就存得多,不多存一行。
    """
    if value is None or _is_fetch_failure(value):
        return value
    frame = value.get("fund_flow")
    if frame is None or len(frame) <= keep:
        return value
    trimmed = dict(value)
    trimmed["fund_flow"] = frame.tail(keep).reset_index(drop=True)
    return trimmed


def _fund_flow_from_cache(symbol: str, rows_needed: int, loader) -> Optional[Dict]:
    """查缓存，未命中就 loader 取数并按行数上限截断后写回。"""
    needed = max(1, rows_needed)
    keep = max(CACHE_FUND_FLOW_MAX_ROWS, needed)

    def load():
        # loader 只在真要打上游时才跑，所以这一行就是"这一维取了几次"的计数。
        # 包装之后 `Data task` 那行报的是包装函数名，原来的口径不再能数上游次数。
        _log_datasource_miss("fund_flow", symbol)
        return _truncate_fund_flow(loader(), keep)

    entry = cache.get_or_load(
        cache.FUND_FLOW_NAMESPACE.name,
        symbol.upper(),
        load,
        usable=lambda value: _fund_flow_rows(value) >= needed,
    )
    return None if entry is None else entry.value


def store_fund_flow(symbol: str, value: Optional[Dict]) -> None:
    """把页面兜底拿到的结果写回缓存。

    兜底不走 get_or_load（它挂在 gather 之后，包进去会改触发时机），所以由调用方
    显式写回；不写回的话下一次同标的的兜底又是一次 6.4 秒的页面加载。

    只增不减挡的是"缓存把某一天的数据整段丢掉"，代价要写清楚：**上游把行数改小的
    自我修正会被整份拒绝**（不是部分合并——实测 121 行在手时，一份 120 行但同日数值
    不同的新帧进不来），要等纪元翻转才生效。行数相同的修正则照常落地，所以上游
    "同一天两个值来回翻"那类抖动不会被冻在这里。两难的另一头是"允许更小的帧进来"，
    那是让缓存主动吃丢数据，按 §一 的排序不取。
    """
    if value is None or _is_fetch_failure(value):
        return
    value = _truncate_fund_flow(value, CACHE_FUND_FLOW_MAX_ROWS)
    existing = cache.cache_for(cache.FUND_FLOW_NAMESPACE.name).get(
        cache.key_for(cache.FUND_FLOW_NAMESPACE.name, symbol.upper()))
    new_rows, existing_rows = _fund_flow_rows(value), _fund_flow_rows(existing)
    if new_rows < existing_rows:
        logger.debug(
            "资金流缓存写回跳过 %s：新值 %d 行少于现有 %d 行，只增不减",
            symbol, new_rows, existing_rows,
        )
        return
    cache.put_value(
        cache.FUND_FLOW_NAMESPACE.name,
        symbol.upper(),
        value,
    )


def _log_datasource_miss(ns: str, symbol: str) -> None:
    """数据源层缓存未命中、即将打上游。

    设计文档 §九 记着"六个命名空间只有报告缓存有命中数"。这一行是这两维的补丁：
    它只在 loader 真跑的时候打，所以 `grep -c` 出来就是上游被问了几次——
    验收"重复取数降了多少"要的正是这个数。
    """
    request_id, tool, _ = log_context()
    logger.debug(
        "Datasource cache miss ns=%s request_id=%s tool=%s symbol=%s",
        ns, request_id, tool, symbol,
    )


def _fetch_realtime_from_cache(symbol: str, loader) -> Optional[Dict]:
    def load():
        _log_datasource_miss("realtime", symbol)
        return loader()

    entry = cache.get_or_load(
        cache.REALTIME_NAMESPACE.name, symbol.upper(), load
    )
    return None if entry is None else entry.value



class CNStockDataSource(DataSource):
    """
    CN Stock 数据源
    
    综合使用 AkShare 和 efinance 获取 A 股数据，包括：
    - 日K线数据（支持复权）
    - 财务数据
    - 资金流向
    - 分红数据
    - 实时估值指标 (PE/PB)
    """
    
    @property
    def name(self) -> str:
        return "CNStock"
    
    def _safe_float(self, value, default: float = 0.0) -> float:
        """
        安全将任意值转换为 float。
        对于 ETF、停牌股等特殊品种，efinance 可能返回 '-' 、None 等非数字内容。
        """
        if value is None:
            return default
        if isinstance(value, (int, float)):
            return float(value)
        s = str(value).strip()
        if s in ("", "-", "--", "N/A", "nan"):
            return default
        try:
            return float(s)
        except (ValueError, TypeError):
            return default
    
    def _symbol_to_akshare(self, symbol: str) -> tuple[str, str]:
        """
        将内部格式转换为 akshare 格式，并增加自动纠偏逻辑
        
        SH000333 -> ("000333", "sz") # 自动识别归属
        """
        code = "".join([c for c in symbol if c.isdigit()])
        if not code:
            return "", "sh"
            
        # 智能识别归属：优先根据代码开头的特征判断
        # 600/601/603/605/688 -> SH
        if code.startswith(("60", "68", "90")):
            market = "sh"
        # 000/001/002/300/301 -> SZ (除非是 SH000xxx 且在指数列表里)
        elif code.startswith(("00", "20", "30")):
            # 对 000 段位进行细分：个股 vs 指数
            if symbol.upper().startswith("SH") and code.startswith("000"):
                # 检查是否在沪市核心指数名单中 (从 finmcp/confs/indices.json 加载)
                if code in SH_INDICES:
                    market = "sh"
                else:
                    # 如果不是知名指数，即便写了 SH，也纠正为 SZ（如 SH000333 -> SZ000333）
                    market = "sz"
            else:
                market = "sz"
        elif code.startswith(("1", "5")): # 基金/ETF
            if code.startswith("5"): market = "sh"
            else: market = "sz"
        # 北交所：43/83/87/88 段与新号段 92。原来没有这一条，它们落进下面的兜底
        # 被判成 sz，于是腾讯被问 sz430047、新浪同理，两家都 KeyError，三级 K 线
        # 全挂，整只票返回"未找到相关行情数据"——而腾讯本身是支持 bj430047 的。
        elif code.startswith(("43", "83", "87", "88", "92")):
            market = "bj"
        else:
            # 兜底：保留用户指定的前缀
            market = "sh" if symbol.upper().startswith("SH") else "sz"
            
        return code, market

    def _get_canonical_symbol(self, code: str, market: str) -> str:
        """返回规范化的代码格式"""
        return f"{market.upper()}{code}"
    
    def _akshare_to_symbol(self, code: str, market: str = "") -> str:
        """
        将 akshare 格式转换为内部格式
        
        ("600000", "sh") -> "SH600000"
        """
        if market:
            lowered = market.lower()
            if lowered in ("sh", "1"):
                prefix = "SH"
            elif lowered == "bj":
                prefix = "BJ"
            else:
                prefix = "SZ"
        else:
            prefix = "SH" if code.startswith("6") else "SZ"
        return f"{prefix}{code}"
    
    def _date_to_ns(self, date_val) -> int:
        """将日期转换为纳秒时间戳"""
        if isinstance(date_val, str):
            dt = datetime.strptime(date_val[:10], "%Y-%m-%d")
        elif hasattr(date_val, "timestamp"):
            dt = date_val
        else:
            dt = datetime.strptime(str(date_val)[:10], "%Y-%m-%d")
        return int(dt.timestamp() * 1e9)
    
    def _parse_numeric_column(self, series, is_percent: bool = False) -> np.ndarray:
        """
        解析数值列，处理各种格式
        
        Args:
            series: pandas Series
            is_percent: 是否为百分比格式（如 "24.00%"）
        """
        def parse_value(val):
            if val is None or (isinstance(val, float) and np.isnan(val)):
                return 0.0
            if isinstance(val, (int, float)):
                return float(val)
            
            # 字符串处理
            s = str(val).strip()
            if s == "" or s == "-" or s == "--":
                return 0.0
            
            # 移除百分号
            if s.endswith("%"):
                s = s[:-1]
                try:
                    return float(s) / 100.0
                except ValueError:
                    return 0.0
            
            # 处理亿/万单位
            multiplier = 1.0
            if s.endswith("亿"):
                s = s[:-1]
                multiplier = 1e8
            elif s.endswith("万"):
                s = s[:-1]
                multiplier = 1e4
            
            try:
                return float(s) * multiplier
            except ValueError:
                return 0.0
        
        result = np.array([parse_value(v) for v in series], dtype=np.float64)
        return result
    
    def _fetch_kline_sync(
        self,
        code: str,
        start_date: str,
        end_date: str,
        adjust: str = "qfq",
        symbol: str = None,
        include_unadjusted: bool = True,
        status: dict = None,
    ) -> Optional[Dict]:
        """同步获取K线数据"""
        request_control.check_cancelled()
        if _KLINE_BREAKER.should_skip():
            # 东财这一级正在熔断，直接用兜底源，省掉必然失败的整条重试链。
            return self._fallback_kline_result(
                code, start_date, end_date, adjust, symbol, include_unadjusted, status
            )

        eastmoney_ok = True
        try:
            from ..symbols import get_symbol_name
            symbol_name = get_symbol_name(symbol) if symbol else ""
            is_index = check_is_index(symbol, symbol_name)
            # 对指数优先使用名称查询 (解决科创50等代码冲突问题)
            query_code = symbol_name if (is_index and symbol_name) else (symbol if is_index else code)

            # 映射复权类型
            adj_map = {"qfq": 1, "hfq": 2, "none": 0}
            fqt = adj_map.get(adjust, 1)
            
            df = None
            # 特殊处理：如果是新上市的 ETF (以 1 或 5 开头)，efinance 往往识别不了
            # 我们直接用 akshare 获取，避免 efinance 的 8s 超时等待
            if code.startswith(("1", "5")):
                import akshare as ak
                ak_adj_map = {1: "qfq", 2: "hfq", 0: ""}
                ak_adj = ak_adj_map.get(fqt, "qfq")
                df = ak.fund_etf_hist_em(
                    symbol=code,
                    period="daily",
                    start_date=start_date.replace("-", ""),
                    end_date=end_date.replace("-", ""),
                    adjust=ak_adj
                )
            
            if df is None or df.empty:
                # 使用 efinance 获取日K线
                df = ef.stock.get_quote_history(
                    query_code,
                    beg=start_date.replace("-", ""),
                    end=end_date.replace("-", ""),
                    fqt=fqt
                )
            
            if df is None or df.empty:
                # 如果 efinance 还是不行 (可能由于代码不属于1/5开头但也是新股)，尝试 fallback
                logger.warning(f"efinance 获取K线数据为空 {code}，尝试使用 akshare fallback...")
                import akshare as ak
                ak_adj_map = {1: "qfq", 2: "hfq", 0: ""}
                ak_adj = ak_adj_map.get(fqt, "qfq")
                
                # 判断是股票还是基金
                if code.startswith(("1", "5")):
                    df = ak.fund_etf_hist_em(symbol=code, period="daily", start_date=start_date.replace("-", ""), end_date=end_date.replace("-", ""), adjust=ak_adj)
                elif is_index:
                    df = ak.index_zh_a_hist(symbol=code, period="daily", start_date=start_date.replace("-", ""), end_date=end_date.replace("-", ""))
                else:
                    df = ak.stock_zh_a_hist(symbol=code, period="daily", start_date=start_date.replace("-", ""), end_date=end_date.replace("-", ""), adjust=ak_adj)
                
                if df is None or df.empty:
                    logger.warning(f"获取K线数据依然为空 {code}，尝试腾讯历史行情 fallback...")
                    eastmoney_ok = False
                    df = self._fetch_fallback_kline_sync(
                        code, start_date, end_date, adjust, symbol, status
                    )
                    if df is None or df.empty:
                        return None
            
            request_control.check_cancelled()
            # 同时获取不复权数据用于计算
            if fqt != 0 and include_unadjusted:
                df_unadj = None
                if code.startswith(("1", "5")):
                    import akshare as ak
                    df_unadj = ak.fund_etf_hist_em(
                        symbol=code,
                        period="daily",
                        start_date=start_date.replace("-", ""),
                        end_date=end_date.replace("-", ""),
                        adjust=""
                    )
                
                if df_unadj is None or df_unadj.empty:
                    df_unadj = ef.stock.get_quote_history(
                        query_code,
                        beg=start_date.replace("-", ""),
                        end=end_date.replace("-", ""),
                        fqt=0  # 不复权
                    )
                
                if df_unadj is None or df_unadj.empty:
                    import akshare as ak
                    if code.startswith(("1", "5")):
                        df_unadj = ak.fund_etf_hist_em(symbol=code, period="daily", start_date=start_date.replace("-", ""), end_date=end_date.replace("-", ""), adjust="")
                    elif is_index:
                        df_unadj = ak.index_zh_a_hist(symbol=code, period="daily", start_date=start_date.replace("-", ""), end_date=end_date.replace("-", ""))
                    else:
                        df_unadj = ak.stock_zh_a_hist(symbol=code, period="daily", start_date=start_date.replace("-", ""), end_date=end_date.replace("-", ""), adjust="")
            else:
                df_unadj = df
            
            return {
                "adjusted": df,
                "unadj": df_unadj if df_unadj is not None else df,
                "adjust_type": adjust,
            }
        except Exception as e:
            eastmoney_ok = False
            logger.warning(f"获取K线数据失败 {code}: {e}；尝试兜底数据源...")
            return self._fallback_kline_result(
                code, start_date, end_date, adjust, symbol, include_unadjusted, status
            )
        finally:
            cancelled = gateway.current_request_cancel_event()
            if cancelled is None or not cancelled.is_set():
                _KLINE_BREAKER.record(success=eastmoney_ok)

    def _fallback_kline_result(
        self,
        code: str,
        start_date: str,
        end_date: str,
        adjust: str,
        symbol: str = None,
        include_unadjusted: bool = True,
        status: dict = None,
    ) -> Optional[Dict]:
        """Build the same result shape from the fallback providers alone.

        这里对同一个标的取**两次**（复权 + 不复权），是这条路径最贵的一段。
        2026-09-05 兜底变成常态路径之后（东财整层被拒），_fetch_kline_sync 占了全部取数
        时间的 63.8%，所以查过能不能省掉第二次。结论是不能，记在这里免得重查：

        - 不复权序列喂 ``close_unadj`` -> ``CLOSE2``，被 research.py 的市盈率(静)
          用来取"当前价格"，去掉就少一维。
        - 看着可以省：前复权的定义就是把最新那根归一到真实价，所以 ``[-1]`` 两者
          相等。但这只在"区间结尾正好是最新交易日"时成立；钉了 ``date=`` 的查询
          里 qfq 仍按今天归一，最后一根不等于那天的实际收盘，省掉会把市盈率(静)
          算错。而钉日期恰恰是基线比对天天在走的路径。
        - 改成两次并发取能省一半墙钟，但会把对腾讯/新浪的并发翻倍，而它们在同一
          轮里本来就在 Max retries——收益和副作用都说不清量级，所以不动。
        """
        from .platforms.tencent import kline_connection_scope

        request_control.check_cancelled()
        with kline_connection_scope():
            df = self._fetch_fallback_kline_sync(
                code, start_date, end_date, adjust, symbol, status
            )
            if df is None or df.empty:
                return None
            if adjust != "none" and include_unadjusted:
                df_unadj = self._fetch_fallback_kline_sync(
                    code, start_date, end_date, "none", symbol
                )
            else:
                df_unadj = df

        # 行情只取一次，两个序列共用：复权与否不影响当天这根 bar 的原始价格。
        from . import intraday_quote

        quote = intraday_quote.resolve(symbol or code, require_ohlc=True)
        df = upsert_intraday_bar(df, quote, adjust=adjust, not_after=end_date)
        if df_unadj is not None and not df_unadj.empty:
            df_unadj = upsert_intraday_bar(
                df_unadj, quote, adjust="none", not_after=end_date
            )
        return {
            "adjusted": df,
            "unadj": df_unadj if df_unadj is not None and not df_unadj.empty else df,
            "adjust_type": adjust,
        }

    def _fetch_fallback_kline_sync(
        self,
        code: str,
        start_date: str,
        end_date: str,
        adjust: str,
        symbol: str = None,
        status: dict = None,
    ):
        """问兜底那一层要一段历史行情。

        源本身（腾讯、新浪，以后的同花顺、雪球）都在 ``kline_source`` 里，这里只
        负责把参数包成一个请求。加一个源不用碰这个函数。
        """
        result = kline_source.resolve(
            kline_source.KlineRequest(
                code=code,
                start_date=start_date,
                end_date=end_date,
                adjust=adjust,
                symbol=symbol,
            ),
            status={} if status is None else status,
        )
        return None if result is None else result.frame

    def fetch_kline_simple_sync(
        self, symbol: str, start_date: str, end_date: str, adjust: str = "qfq"
    ) -> Optional[Dict]:
        """
        简单获取 K 线数据（同步方法，返回简化的字典格式）
        """
        code, market = self._symbol_to_akshare(symbol)
        status: dict = {}
        kline_data = self._fetch_kline_sync(
            code,
            start_date,
            end_date,
            adjust,
            symbol,
            False,
            status,
        )
        
        if kline_data is None:
            # 区分"兜底源都不支持这个标的"和"该区间没有交易数据"。
            if status.get("unsupported"):
                return {"symbol": symbol, "adjust": adjust, "data": [], "unsupported": True}
            return None
        
        df = kline_data["adjusted"]
        adjust_type = kline_data["adjust_type"]
        
        # 转换为简单的字典列表格式
        result = []
        for _, row in df.iterrows():
            result.append({
                "日期": str(row["日期"]),
                "开盘": float(row["开盘"]),
                "收盘": float(row["收盘"]),
                "最高": float(row["最高"]),
                "最低": float(row["最低"]),
                "成交量": int(row["成交量"]),
                "成交额": float(row["成交额"]),
                "振幅": float(row["振幅"]) if "振幅" in row else 0,
                "涨跌幅": float(row["涨跌幅"]) if "涨跌幅" in row else 0,
                "涨跌额": float(row["涨跌额"]) if "涨跌额" in row else 0,
                "换手率": float(row["换手率"]) if "换手率" in row else 0,
            })
        
        return {
            "symbol": symbol,
            "adjust": {"qfq": "前复权", "hfq": "后复权", "none": "不复权"}.get(adjust_type, adjust_type),
            "data": result,
        }
    
    async def fetch_kline_simple(
        self, symbol: str, start_date: str, end_date: str, adjust: str = "qfq"
    ) -> Optional[Dict]:
        """异步获取 K 线数据"""
        return await _run_in_executor(
            self.fetch_kline_simple_sync, symbol, start_date, end_date, adjust
        )
    
    def _fetch_finance_sync(self, code: str, symbol: str = None) -> Optional[Dict]:
        """同步获取财务数据。源在 ``finance_source`` 的链里，顺序由
        ``FINANCE_PROVIDERS`` 定（默认同花顺 → 新浪），这里只负责"这一维要不要取"。
        """
        from ..symbols import get_symbol_name
        symbol_name = get_symbol_name(symbol) if symbol else ""
        if code.startswith(("1", "5")) or check_is_index(symbol, symbol_name):
            return None
        frame = finance_source.resolve(code, symbol or code)
        if frame is None:
            return _fetch_failure("finance")
        return {"finance": frame.frame, "provider": frame.provider}

    async def _fetch_finance_cached(self, code: str, symbol: str) -> Optional[Dict]:
        """Return a copied finance result without submitting cache hits to the executor."""
        cache_key = symbol.upper()
        now = time.monotonic()
        if FINANCE_CACHE_TTL_SECONDS > 0:
            with _finance_cache_lock:
                expired, _ = _prune_finance_cache(now)
                cached = _finance_cache.get(cache_key)
                if cached is not None and now - cached[0] <= FINANCE_CACHE_TTL_SECONDS:
                    cached_at, cached_result = cached
                    result = {**cached_result,
                              "finance": cached_result["finance"].copy(deep=True)}
                else:
                    result = None
                cache_size = len(_finance_cache)
            if result is not None:
                request_id, tool, _ = log_context()
                logger.debug(
                    "Finance cache request_id=%s tool=%s symbol=%s "
                    "cache=hit age=%.1fs size=%s expired=%s",
                    request_id,
                    tool,
                    symbol,
                    now - cached_at,
                    cache_size,
                    expired,
                )
                return result

        request_id, tool, _ = log_context()
        inflight = _get_finance_inflight()
        task = inflight.get(cache_key)
        role = "follower"
        if task is None or task.done():
            task = asyncio.create_task(
                self._fetch_and_cache_finance(code, symbol, cache_key)
            )
            inflight[cache_key] = task
            task.add_done_callback(
                lambda completed, registry=inflight, key=cache_key: _complete_finance_inflight(
                    registry,
                    key,
                    completed,
                )
            )
            role = "leader"

        wait_started_at = time.perf_counter()
        result = await asyncio.shield(task)
        logger.debug(
            "Finance cache request_id=%s tool=%s symbol=%s cache=miss "
            "singleflight_role=%s wait=%.3fs",
            request_id,
            tool,
            symbol,
            role,
            time.perf_counter() - wait_started_at,
        )
        if result is None or "finance" not in result or result["finance"].empty:
            return result
        return {**result, "finance": result["finance"].copy(deep=True)}

    async def _fetch_and_cache_finance(
        self,
        code: str,
        symbol: str,
        cache_key: str,
    ) -> Optional[Dict]:
        """Fetch and publish finance data even if the original caller disconnects."""
        result = await _run_in_executor(self._fetch_finance_sync, code, symbol)
        if result is None or "finance" not in result or result["finance"].empty:
            return result

        if FINANCE_CACHE_TTL_SECONDS > 0:
            with _finance_cache_lock:
                expired, evicted = _prune_finance_cache(
                    time.monotonic(),
                    reserve_entry=cache_key not in _finance_cache,
                )
                _finance_cache[cache_key] = (
                    time.monotonic(),
                    {**result, "finance": result["finance"].copy(deep=True)},
                )
                cache_size = len(_finance_cache)
            if expired or evicted:
                logger.debug(
                    "Finance cache cleanup expired=%s evicted=%s size=%s",
                    expired,
                    evicted,
                    cache_size,
                )
        return {**result, "finance": result["finance"].copy(deep=True)}
    
    def _fetch_fund_flow_sync(self, code: str, symbol: str = None,
                              need: "fund_flow_source.FundFlowNeed | None" = None,
                              order: Optional[tuple] = None) -> Optional[Dict]:
        """同步获取资金流向数据。

        源在平台层：``FUND_FLOW_PROVIDERS`` 决定问谁、按什么顺序（默认 eastmoney →
        eastmoney_delay），见 fund_flow_source.py。返回结构和以前一字不差，多一个
        ``complete``——这份是不是该源能给的全部历史。编排层靠它决定还要不要付一次
        页面加载：主源给的是全部，不用补；delay 只有当日一行，有页面的标的还该去页面
        把 120 行历史取回来。

        ``need`` 是这次查询对历史帧的要求（钉日期/行数）：链拿到满足需求的就停，
        链尾的付费级（eastmoney_gateway）不该在需求已满足时被调用。为空维持旧语义。

        "获取资金流向数据失败 <code>:" 这行的措辞不能改：verify_release 和 loadtest
        都按它数主源失败的次数。主源没给、只拿到 delay 那一行时同样打这一行——
        对"主源失败了几次"这个问题它仍然是失败。
        """
        from ..symbols import get_symbol_name
        symbol_name = get_symbol_name(symbol) if symbol else ""
        is_index = check_is_index(symbol, symbol_name)
        request = fund_flow_source.FundFlowRequest(code=code, symbol=symbol, is_index=is_index)
        status: dict = {}
        try:
            result = fund_flow_source.resolve(request, status=status, need=need, order=order)
        except Exception as e:
            logger.warning(f"获取资金流向数据失败 {code}: {e}")
            return _fetch_failure("fund_flow")
        if result is None:
            logger.warning(
                "获取资金流向数据失败 %s: 全部来源无结果 %s",
                code, ",".join(sorted(status)) or "-",
            )
            return _fetch_failure("fund_flow")
        if not result.complete:
            logger.warning(
                "获取资金流向数据失败 %s: 主源无完整历史，%s 只给了当日一行",
                code, result.provider,
            )
        # is_market 从不为 True：页面兜底和缓存编解码都按这个约定。
        return {"fund_flow": result.frame, "is_market": False,
                "complete": result.complete, "provider": result.provider,
                "_positions_consumed": result.positions_consumed}

    def _fetch_fund_flow_cached(
        self, code: str, symbol: str, rows_needed: int,
        need: "fund_flow_source.FundFlowNeed | None" = None,
        order: Optional[tuple] = None,
    ) -> tuple[Optional[Dict], int]:
        """带缓存的资金流取数。同步，仍然跑在线程池里。

        收编的理由是重复取数：``brief`` / ``medium`` / ``full`` 是三个不同的报告缓存键，
        底下却用同一份资金流。2026-09-06 实测 56 次取数只涉及 23 个标的（2.4×），
        其中 44 次走了浏览器兜底、只涉及 22 个标的——**一半的页面加载是重复的**，
        每次 P50 6.4s。

        只包主源这一段，不包页面兜底：兜底挂在 gather 之后是有原因的（见调用处的注释，
        涉及 fetch_failures 的统计时机和请求级等待预算的计时起点），包进来就改了它的
        触发时机。兜底那条路自己已经有单飞（``fetch_page_shared`` 保证同一标的只加载
        一次），成功之后由调用方写回这一层。

        ``usable`` 守的是行数：页面兜底只给 120 行，主源给全部历史。缓存了少的那份之后
        不能让要得多的请求命中它，否则缓存让数据变少了（AGENTS §一）。不满足就当未命中
        照常打上游——和没有缓存时的行为逐字一致。
        """
        if order == ():
            ns = cache.FUND_FLOW_NAMESPACE.name
            cached = cache.cache_for(ns).get(cache.key_for(ns, symbol.upper()))
            return (cached if _fund_flow_rows(cached) >= max(1, rows_needed) else {}), 0

        # 取数进度只属于本次加载，不能写入跨请求缓存。
        consumed = 0

        def load():
            nonlocal consumed
            value = self._fetch_fund_flow_sync(code, symbol, need, order)
            consumed = len(order or ())
            if value is not None and "_positions_consumed" in value:
                value = dict(value)
                consumed = value.pop("_positions_consumed")
            return value

        return _fund_flow_from_cache(symbol, rows_needed, load), consumed

    def _build_fund_flow_history(self, df, symbol: str, is_market: bool) -> Optional[Dict[str, np.ndarray]]:
        """Convert AkShare fund-flow rows to the internal report dataset."""
        if df is None or df.empty or "日期" not in df.columns:
            return None

        close_col = "收盘价"
        pct_col = "涨跌幅"
        if is_market:
            if symbol in {"SZ399001", "SZ399006"}:
                close_col = "深证-收盘价"
                pct_col = "深证-涨跌幅"
            else:
                close_col = "上证-收盘价"
                pct_col = "上证-涨跌幅"

        def to_float_array(column: str, scale: float = 1.0) -> np.ndarray:
            if column not in df.columns:
                return np.full(len(df), np.nan, dtype=np.float64)
            values = []
            for value in df[column].tolist():
                try:
                    values.append(float(value) * scale)
                except (TypeError, ValueError):
                    values.append(np.nan)
            return np.array(values, dtype=np.float64)

        try:
            dates = np.array([self._date_to_ns(d) for d in df["日期"]], dtype=np.int64)
        except Exception:
            return None

        return {
            "DATE": dates,
            "CLOSE": to_float_array(close_col),
            "PCT_CHG": to_float_array(pct_col, 0.01),
            "A_A": to_float_array("主力净流入-净额"),
            "A_R": to_float_array("主力净流入-净占比", 0.01),
            "XL_A": to_float_array("超大单净流入-净额"),
            "XL_R": to_float_array("超大单净流入-净占比", 0.01),
            "L_A": to_float_array("大单净流入-净额"),
            "L_R": to_float_array("大单净流入-净占比", 0.01),
            "M_A": to_float_array("中单净流入-净额"),
            "M_R": to_float_array("中单净流入-净占比", 0.01),
            "S_A": to_float_array("小单净流入-净额"),
            "S_R": to_float_array("小单净流入-净占比", 0.01),
        }
    
    async def _fetch_fund_flow_from_page(
        self, symbol: str, today_date=None, *, need_history: bool = True
    ) -> Optional[Dict]:
        """接口不可用时，从东财资金流向页面兜底取资金流向。

        页面走浏览器，不经过 requests，所以不消耗网关积分；代价是一次 Chromium
        页面加载。返回结构与 _fetch_fund_flow_sync 相同；只需今日且日期可确认时
        可以用完整今日栏提前完成，历史或钉日期需求仍等待历史表。

        today_date：历史表被拒时允许用页面今日栏合成一行（只给这一天）。
        今日栏和历史表走不同端点、风控待遇不同——历史被拒、今日有值是实测
        常态。空着（钉日期需求）就走原路，不合成。历史需求也给：那一行满足不了
        历史表，但网关也失败时它就是报告里的当日五档。
        """
        if not FUND_FLOW_PAGE_ENABLED:
            return None

        from . import realtime_ff

        if realtime_ff.get_fund_flow_url(symbol) is None:
            # 这个标的根本没有资金流向页面（科创 50 这类指数就没有）。这件事在
            # 抢名额之前就能知道，必须在这里判——否则它会白等满一个等待窗口，
            # 而那段等待是从整个请求的预算里扣的，等于替同批的兄弟把预算花掉。
            #
            # 2026-09-05 线上日志里就是这样：SH000688 等 3.0s 之后被判"名额已满"，
            # 同一批的 SH601899 / SH000001 / SZ399006 跟着一起没排到。
            logger.debug("资金流向页面兜底跳过 %s: 该标的没有资金流向页面", symbol)
            return None

        # 不熔断：一次被拒不代表下一次也失败。与网关的先后由配置决定。
        request_id, _, _ = log_context()
        wait_budget = _fund_flow_page_wait_budget(request_id)
        slots = _get_fund_flow_page_slots()
        try:
            await asyncio.wait_for(slots.acquire(), timeout=wait_budget)
        except (asyncio.TimeoutError, TimeoutError):
            # 名额是兜底层自己那 CONCURRENCY 个，不是 realtime_ff 的浏览器信号量。
            # 等不到就放弃而不是无限排队：排队会把"缺一段"换成"整批都慢"，而
            # 请求级预算已经表达了"这一批整体愿意为补全等多久"。
            reason = (
                f"请求预算 {FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS:.0f}s 已用尽"
                if wait_budget <= 0
                else f"等 {wait_budget:.1f}s 未排到"
            )
            logger.info(
                "资金流向页面兜底跳过 %s: 兜底名额已满(上限 %d)，%s",
                symbol,
                FUND_FLOW_PAGE_CONCURRENCY,
                reason,
            )
            return None

        started_at = time.perf_counter()

        try:
            if today_date is not None and not need_history:
                page = await realtime_ff.fetch_today_page(symbol)
            else:
                page = await realtime_ff.fetch_history_page(symbol)
        except realtime_ff.FundFlowPageUnavailable:
            # 兜底的兜底：上面已经用 get_fund_flow_url 提前拦过一次，走到这里说明
            # 那两处的判断分叉了。
            logger.debug("资金流向页面兜底跳过 %s: 该标的没有资金流向页面", symbol)
            return None
        except realtime_ff.FundFlowPageRefused as e:
            # 被拒是逐次随机的，8 轮里有 3 轮当场重试就能成功——所以这一层不熔断，
            # 下一个请求照样来试。
            logger.warning("资金流向页面接口被拒 %s: %s", symbol, e)
            return None
        except Exception as e:
            # 带上异常类型：FundFlowPageUnavailable 这类异常的 str() 就是标的本身，
            # 只打 %s 的话日志是"兜底失败 SH000688: SH000688"，读不出任何原因。
            logger.warning(
                "资金流向页面兜底失败 %s: %s: %s", symbol, type(e).__name__, e
            )
            return None
        finally:
            slots.release()

        records = page.history_records()
        if not records:
            # 历史表被拒，但今日栏也许有值——它们是两条不同的端点。只要"今天"
            # 的查询拿今日栏合成一行，本来这次要落到付费网关。
            record = page.today_record(today_date) if today_date is not None else None
            if record is None:
                logger.warning("资金流向页面兜底无历史数据 %s", symbol)
                return None
            import pandas as pd

            frame = pd.DataFrame([record])
            logger.info(
                "资金流向页面今日栏兜底成功 %s：历史表被拒，今日栏有值 cost=%.3fs",
                symbol, time.perf_counter() - started_at,
            )
            return {"fund_flow": frame, "is_market": False,
                    "provider": "page_fallback_today"}

        # 历史表有行、今日栏是今天、但历史止于今天之前：盘后落地窗口就是这个形态
        # （API 被拒不放出当天行，今日栏自己却填得出）。把今日栏追加为当天那一行，
        # 帧才能和数据日期对齐——不然这次请求就要落到付费网关。
        if today_date is not None:
            if all(str(r["日期"])[:10] != str(today_date)[:10] for r in records):
                record = page.today_record(today_date)
                if record is not None:
                    logger.info(
                        "资金流向页面今日栏补当天行 %s：历史表止于 %s，今日栏有值",
                        symbol, records[-1]["日期"],
                    )
                    records = records + [record]

        import pandas as pd

        logger.info(
            "资金流向页面兜底成功 %s rows=%d cost=%.3fs",
            symbol,
            len(records),
            time.perf_counter() - started_at,
        )
        # is_market 与主源保持一致：_fetch_fund_flow_sync 从不置 True，页面上的
        # 列名也是"收盘价/涨跌幅"这一套，不是指数那套带交易所前缀的列。
        return {"fund_flow": pd.DataFrame(records), "is_market": False,
                "provider": "page_fallback"}


    async def _run_fund_flow_tail_inner(
        self, code, canonical_symbol, requirements, fund_flow_need,
        fund_flow_post_order, kline_day, current,
    ):
        """按配置位置补齐资金流；实际发送优先于 gated、skipped 和未尝试。"""
        value = current
        sent = gated = skipped = False
        # 本次发现目标日缺失，供下次请求止损；不能取消本次显式配置的后续位置。
        prior_probes = {}
        if (not fund_flow_need.pinned_date and _fund_flow_date_gate_armed(kline_day)
                and _fund_flow_lags_kline(value, kline_day)):
            logger.info(
                "资金流止于 %s，落后于数据日期 %s，往链尾补 symbol=%s",
                _fund_flow_last_date(value), kline_day, canonical_symbol,
            )

        for position, provider in enumerate(fund_flow_post_order, start=1):
            if not _fund_flow_needs_more(value, fund_flow_need, kline_day):
                break
            is_page = provider == "fund_flow_page"
            is_gateway = provider == "eastmoney_gateway"
            if is_page and not (requirements.fund_flow_page and FUND_FLOW_PAGE_ENABLED):
                continue
            leg = "page" if is_page else "gateway" if is_gateway else None
            # 空探测只说明目标日还没有落地，不说明历史或这一行的缺档不能补。
            flow_day = _fund_flow_last_date(value)
            probe_day = kline_day
            if (fund_flow_need.pinned_date or
                    (flow_day is not None and kline_day is not None and flow_day >= kline_day)):
                probe_day = None
            if leg is not None and probe_day is not None:
                if leg not in prior_probes:
                    prior_probes[leg] = _empty_probe_fresh(canonical_symbol, probe_day, leg)
                learned_at = prior_probes[leg]
                if learned_at is not None:
                    skipped |= is_gateway
                    logger.info(
                        "对齐门空探测跳过%s %s：%s 的行已探明不存在（%d 分钟前，TTL %ds）",
                        "页面" if is_page else "网关", canonical_symbol, kline_day,
                        int((time.monotonic() - learned_at) / 60),
                        FUND_FLOW_EMPTY_PROBE_SECONDS,
                    )
                    continue

            if is_page:
                result = await self._fetch_fund_flow_from_page(
                    canonical_symbol,
                    need_history=bool(fund_flow_need.history_rows or fund_flow_need.pinned_date),
                    # 数据日期与页面今日栏对应的交易日一致时才合成。盘前和非交易日
                    # 按上一交易日匹配，开盘后按当日匹配；钉日期仍由历史表精确命中。
                    # full 也给：这一行不能代替历史，却可在其他源失败时补足当日五档。
                    today_date=(
                        kline_day
                        if (
                            kline_day is not None
                            and not fund_flow_need.pinned_date
                            and kline_day == _settled_trading_day()
                        )
                        else None
                    ),
                )
            elif is_gateway:
                result, sends = await _run_in_executor(
                    _counting_gateway_sends(self._fetch_fund_flow_sync),
                    code, canonical_symbol, fund_flow_need, (provider,),
                )
                sent |= bool(sends)
                gated |= not sends
                logger.debug(
                    "资金流网关阶段 symbol=%s tail_position=%d sends=%d",
                    canonical_symbol, position, sends,
                )
            else:
                result = await _run_in_executor(
                    self._fetch_fund_flow_sync,
                    code, canonical_symbol, fund_flow_need, (provider,),
                )

            if result is not None and "_positions_consumed" in result:
                result = dict(result)
                result.pop("_positions_consumed")
            merged = _merge_fund_flow(value, result)
            if merged is not None:
                value = merged
                store_fund_flow(canonical_symbol, value)
            if (leg is not None and _fund_flow_lags_kline(result, probe_day)
                    and _fund_flow_lags_kline(value, probe_day)):
                _record_empty_probe(canonical_symbol, probe_day, leg)

        return value, "1" if sent else "gated" if gated else "skipped" if skipped else "0"

    async def _fetch_fund_flow_tail(
        self, code, canonical_symbol, requirements, fund_flow_need,
        fund_flow_post_order, kline_day, current,
    ):
        """gather 之后的有序回退，按标的单飞：同标的并发只跑一份。

        后到的按请求级预算等待，拿到且满足自己的需求就复用（paid=waited），
        不再请求上游；等待超时或复用不了（比如等的人还需要历史）就自己再跑。
        """
        registry = _get_fund_flow_tail_inflight()
        flight = registry.get(canonical_symbol)
        leader = flight is None or flight.task.done()
        if leader:
            task = asyncio.create_task(
                self._run_fund_flow_tail_inner(
                    code, canonical_symbol, requirements, fund_flow_need,
                    fund_flow_post_order, kline_day, current,
                )
            )
            flight = _FundFlowTailFlight(task)
            registry[canonical_symbol] = flight
            task.add_done_callback(
                lambda completed, key=canonical_symbol, reg=registry, entry=flight:
                _complete_fund_flow_tail(reg, key, entry)
            )

        flight.waiters += 1
        wait_started = time.perf_counter()
        try:
            try:
                # 首个消费者也必须 shield：它断开时，其他客户端仍需要这份结果。
                if leader:
                    outcome = await asyncio.shield(flight.task)
                else:
                    request_id, _, _ = log_context()
                    budget = _fund_flow_page_wait_budget(request_id)
                    outcome = await asyncio.wait_for(
                        asyncio.shield(flight.task), timeout=max(0.1, budget)
                    )
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise  # 当前客户端取消，不得再启动一份取数。
                # 共享任务自身取消不等于本客户端断开，仍可独立回退。
                logger.info("资金流兜底共享任务已取消 %s，自己再跑一份", canonical_symbol)
                outcome = None
            except Exception as e:
                if leader:
                    raise
                # leader 的异常或等待超时只终止本次复用，不连坐其他请求。
                logger.info(
                    "资金流兜底单飞等待落空 %s: %s: %s，自己再跑一份",
                    canonical_symbol, type(e).__name__, e,
                )
                outcome = None
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                # 最后一个消费者退出才取消；先摘登记，避免新请求接到正在取消的任务。
                if registry.get(canonical_symbol) is flight:
                    registry.pop(canonical_symbol, None)
                flight.task.cancel()
        wait = time.perf_counter() - wait_started
        if outcome is not None:
            value, paid = outcome
            if leader:
                return value, paid, "leader"
            if not _fund_flow_needs_more(value, fund_flow_need, kline_day):
                logger.info(
                    "资金流兜底单飞复用 %s role=follower wait=%.3fs",
                    canonical_symbol, wait,
                )
                return value, "waited", "follower"
        # 等不到或复用不了：自己再跑一份（leader 失败时这是正当的第二次尝试）。
        value, paid = await self._run_fund_flow_tail_inner(
            code, canonical_symbol, requirements, fund_flow_need,
            fund_flow_post_order, kline_day, current,
        )
        return value, paid, "leader"

    def _fetch_dividend_sync(self, code: str) -> Optional[Dict]:
        """同步获取分红数据"""
        # Note: dividend sync isn't passed symbol, but wait, does fetch_stock_data pass symbol?
        # Let me see. We need to optionally pass symbol to dividend_sync.
        if code.startswith(("1", "5")):
            return None
        try:
            import akshare as ak
            symbol = f"sh{code}" if code.startswith("6") else f"sz{code}"
            df = ak.stock_fhps_detail_em(symbol=symbol)
            if df is None or df.empty:
                return None
            return {"dividend": df}
        except Exception as e:
            logger.warning(f"获取分红数据失败 {code}: {e}")
            return None
    
    def _fetch_realtime_sync(self, code: str, symbol: str = None) -> Optional[Dict]:
        """取基本数据。逐级回退见 datasource/basic_info.py。

        这里只做三件事：决定用什么代码去查、按标的类别决定哪些字段该留、把结果映射
        成下游那七个键。取数本身交给 basic_info 那一层，加源去源都不用动这里。

        为什么按类别裁字段，而不是有什么就给什么：
          - ETF 的市值一直是 0（保留改动前的行为）。腾讯其实给得出 193.07 亿，
            但那会让 ETF 报告凭空多出几维，属于新功能不是补缺，得单独决定。
          - 指数同理。腾讯给上证 694637 亿、市盈率 17.06，而现在的报告里指数只有
            代码/名称/日期。
        改这两条之前先想清楚要不要改，别让"修回退"顺手改了输出。
        """
        from ..symbols import get_symbol_name

        symbol_name = get_symbol_name(symbol) if symbol else ""
        is_index = check_is_index(symbol, symbol_name)
        is_etf = code.startswith(("1", "5"))
        # efinance 认的是不带前缀的六位码：实测 get_quote_snapshot("SH600519") 返回
        # 一个全 NaN 的 series，而 "600519" 才拿得到贵州茅台。指数是唯一的例外，
        # 按代码查不到，得按中文名。这三支的取法与改动前逐字一致，别顺手"统一"成
        # 带前缀的写法——那会让东财整条路静默失效，而腾讯兜底会把症状盖住。
        query = symbol_name if (is_index and symbol_name) else (symbol if is_index else code)

        # ETF 和指数本来就不取市值，就别为了它去问第二个源。
        # 第二个参数必须带市场前缀：腾讯拿 000001 会猜成深市的平安银行。
        info = basic_info.resolve(
            query,
            symbol or code,
            require_valuation=not (is_etf or is_index),
        )
        if info is None or (info.name is None and info.last is None):
            return _fetch_failure("realtime")

        mapped = {
            "股票简称": info.name or "",
            "最新价": info.last or 0.0,
            "总股本": 0.0,
            "总市值": 0.0,
            "流通市值": 0.0,
            "动态市盈率": 0.0,
        }
        if not is_etf and not is_index:
            mapped["总股本"] = info.total_shares or 0.0
            mapped["总市值"] = info.total_market_cap or 0.0
            mapped["流通市值"] = info.float_market_cap or 0.0
            mapped["动态市盈率"] = info.pe_ttm or 0.0
            if info.pb:
                # 有就给，没有就不放这个键——渲染层会退回本地的
                # 现价/每股净资产，那条路差得更开（见 research.py 的注释），
                # 但总比没有好。
                mapped["市净率"] = info.pb

        if info.source != "eastmoney":
            logger.info(
                "基本数据来源 %s symbol=%s 市值=%s 市盈率=%s 市净率=%s",
                info.source,
                symbol or code,
                "有" if info.total_market_cap else "无",
                "有" if info.pe_ttm else "无",
                "有" if info.pb else "无",
            )
        return {"info": mapped}
    
    def _fetch_sector_sync(self, code: str) -> List[str]:
        """同步获取所属板块"""
        try:
            df = ef.stock.get_belong_board(code)
            if df is not None and not df.empty:
                return df["板块名称"].tolist()
            return []
        except Exception as e:
            logger.warning(f"获取板块数据失败 {code}: {e}")
            return []
    
    async def fetch_stock_data(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
    ) -> StockData:
        """获取股票完整数据"""
        return await self.fetch_stock_data_with_requirements(symbol, start_date, end_date)

    async def fetch_stock_data_with_requirements(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        requirements: Optional[FetchRequirements] = None,
    ) -> StockData:
        """按工具需求获取股票数据。"""
        requirements = requirements or FetchRequirements()
        code, market = self._symbol_to_akshare(symbol)
        canonical_symbol = self._get_canonical_symbol(code, market)

        task_specs = [
            (
                "kline",
                _run_in_executor(
                    self._fetch_kline_sync,
                    code,
                    start_date,
                    end_date,
                    "qfq",
                    canonical_symbol,
                    requirements.unadjusted_kline,
                ),
            )
        ]
        if requirements.finance:
            task_specs.append(
                ("finance", self._fetch_finance_cached(code, canonical_symbol))
            )
        if requirements.fund_flow:
            # 行数需求只在渲染历史表时成立（full，钉日期也一样）；brief/medium 不渲染，
            # 钉日期只需命中那一天，行数不是需求。
            fund_flow_need = fund_flow_source.FundFlowNeed(
                history_rows=(
                    requirements.fund_flow_rows
                    if requirements.fund_flow_history_table
                    else 0
                ),
                pinned_date=requirements.fund_flow_pinned_date,
            )
            fund_flow_pre_order, fund_flow_post_order = fund_flow_source.execution_order(
                fund_flow_source.configured_order()
            )
            task_specs.append((
                "fund_flow",
                _run_in_executor(
                    self._fetch_fund_flow_cached, code, canonical_symbol,
                    requirements.fund_flow_rows, fund_flow_need, fund_flow_pre_order,
                ),
            ))
        if requirements.realtime:
            task_specs.append(
                (
                    "realtime",
                    _run_in_executor(
                        _fetch_realtime_from_cache,
                        canonical_symbol,
                        lambda: self._fetch_realtime_sync(code, canonical_symbol),
                    ),
                )
            )

        task_results = await asyncio.gather(*(future for _, future in task_specs))
        fetched = dict(zip((name for name, _ in task_specs), task_results))

        # 数据日期（K 线最后一根）在这里可得：两道后置闸门的"资金流最后一行必须
        # 和数据日期一致"判定拿它当基准。钉日期查询不查新旧（钉的那天由 satisfies
        # 的精确命中管），实时窗口内不武装（五档走实时路径，不读帧的最后一行）。
        kline_day = _kline_last_date(fetched.get("kline"))

        paid = "0"
        if requirements.fund_flow:
            # 空 dict 表示配置直接从后置阶段开始，尚未取数；保留已有的 None 语义。
            value, consumed = fetched.get("fund_flow", ({}, 0))
            tail = fund_flow_pre_order[consumed:] + fund_flow_post_order
            if tail and fund_flow_need.history_rows and "eastmoney_gateway" in (
                fund_flow_pre_order + fund_flow_post_order
            ):
                kline_frame = (fetched.get("kline") or {}).get("adjusted")
                if kline_frame is not None and "日期" in kline_frame:
                    available = len(kline_frame)
                    if fund_flow_need.pinned_date:
                        dates = kline_frame["日期"].astype(str).str[:10]
                        available = int((dates <= fund_flow_need.pinned_date).sum())
                    fund_flow_need = replace(
                        fund_flow_need, observed_history_rows=min(fund_flow_need.history_rows, available),
                    )
            if tail and _fund_flow_needs_more(value, fund_flow_need, kline_day):
                value, paid, _tail_role = await self._fetch_fund_flow_tail(
                    code, canonical_symbol, requirements, fund_flow_need, tail, kline_day, value,
                )
            if isinstance(value, dict) and not value:
                value = _fetch_failure("fund_flow")
            fetched["fund_flow"] = value

            # 每次资金流查询的最终落点：哪个源给的、多少行、是否全量、止于哪天。
            # "网关补齐率"和"恢复后是否停止发送"都靠这行算；last_date 对 data_date
            # 是"资金流滞后"这个可观测量的唯一出处。
            #
            # paid：0＝后置闸门没开（主源已满足需求），skipped＝被空探测止损拦住，
            # gated＝走到网关这一级但被网关挡下（并发闸等不到 leader、冷却、认证不可用）、
            # 一个请求都没发，waited＝同标的单飞复用了别人的结果，
            # 1＝本次至少发出一次代理请求，含失败的发送，不是发送次数或扣分数。
            # 新凭据签发才扣分；复用旧凭据仍可发送，签发后也可能尚未发送就被取消。
            final = fetched.get("fund_flow")
            final_failed = final is None or _is_fetch_failure(final)
            request_id, _, _ = log_context()
            logger.info(
                "fund_flow_outcome request_id=%s symbol=%s need=%s final_source=%s "
                "rows=%s complete=%s last_date=%s data_date=%s paid=%s",
                request_id or "-",
                canonical_symbol,
                f"pinned:{fund_flow_need.pinned_date}"
                if fund_flow_need.pinned_date
                else (f"history:{fund_flow_need.history_rows}"
                      if fund_flow_need.history_rows else "today"),
                "-" if final_failed else final.get("provider", "-"),
                0 if final_failed else _fund_flow_rows(final),
                "-" if final_failed else final.get("complete", "-"),
                _fund_flow_last_date(final) or "-",
                kline_day or "-",
                paid,
            )
        # 资金流"没覆盖本次请求"的判定要等 K 线和日表都建好才能算（基准是同报告里的
        # K 线交易日数），见下面 ``fund_flow:partial`` 那一处。
        kline_data = fetched.get("kline")
        finance_data = fetched.get("finance")
        fund_flow_data = fetched.get("fund_flow")
        realtime_data = fetched.get("realtime")
        
        stock_data = StockData(symbol=canonical_symbol)
        stock_data.fetch_failures = [
            str(result[_FETCH_FAILURE_MARKER])
            for result in fetched.values()
            if _is_fetch_failure(result)
        ]

        if realtime_data and "info" in realtime_data:
            info = realtime_data["info"]
            stock_data.name = info.get("股票简称", "")
            
            total_shares = info.get("总股本", 0)
            stock_data.total_shares = np.array([self._safe_float(total_shares)])
            
            total_market_cap = info.get("总市值", 0)
            stock_data.total_market_cap = np.array([self._safe_float(total_market_cap)])
            
            float_market_cap = info.get("流通市值", 0)
            stock_data.float_market_cap = np.array([self._safe_float(float_market_cap)])
            
            latest_price = self._safe_float(info.get("最新价", 0))
            if latest_price > 0:
                float_shares = self._safe_float(float_market_cap) / latest_price
                stock_data.float_shares = np.array([float(float_shares)])
            else:
                stock_data.float_shares = np.array([0.0])
            
            pe_ttm = info.get("动态市盈率", 0)
            stock_data.pe_ttm = np.array([self._safe_float(pe_ttm)])

            pb = info.get("市净率", 0)
            stock_data.pb = np.array([self._safe_float(pb)])
        
        if kline_data:
            df_qfq = kline_data.get("adjusted")
            df_unadj = kline_data.get("unadj")
            
            if df_qfq is not None and not df_qfq.empty:
                stock_data.date = np.array([self._date_to_ns(d) for d in df_qfq["日期"]], dtype=np.int64)
                stock_data.open = df_qfq["开盘"].values.astype(np.float64)
                stock_data.high = df_qfq["最高"].values.astype(np.float64)
                stock_data.low = df_qfq["最低"].values.astype(np.float64)
                stock_data.close = df_qfq["收盘"].values.astype(np.float64)
                stock_data.volume = df_qfq["成交量"].values.astype(np.float64)
                stock_data.amount = df_qfq["成交额"].values.astype(np.float64)
                
                if df_unadj is not None and not df_unadj.empty:
                    stock_data.close_unadj = df_unadj["收盘"].values.astype(np.float64)
                else:
                    stock_data.close_unadj = stock_data.close.copy()
                
                n = len(stock_data.date)
                stock_data.given_cash = np.zeros(n, dtype=np.float64)
                stock_data.given_share = np.zeros(n, dtype=np.float64)
        
        if finance_data and "finance" in finance_data:
            df = finance_data["finance"]
            stock_data.finance_provider = str(finance_data.get("provider") or "")
            if not df.empty:
                try:
                    if "报告期" in df.columns:
                        stock_data.finance_date = np.array(
                            [self._date_to_ns(d) for d in df["报告期"]], 
                            dtype=np.int64
                        )
                    if "基本每股收益" in df.columns:
                        stock_data.eps = self._parse_numeric_column(df["基本每股收益"])
                    if "每股净资产" in df.columns:
                        stock_data.nav_per_share = self._parse_numeric_column(df["每股净资产"])
                    if "净资产收益率" in df.columns:
                        stock_data.roe = self._parse_numeric_column(df["净资产收益率"], is_percent=True)
                    if "营业总收入" in df.columns:
                        stock_data.main_revenue = self._parse_numeric_column(df["营业总收入"])
                    if "净利润" in df.columns:
                        stock_data.net_profit = self._parse_numeric_column(df["净利润"])
                except Exception as e:
                    logger.warning(f"处理财务数据失败: {e}")
                    stock_data.fetch_failures.append("finance")
        
        if fund_flow_data and "fund_flow" in fund_flow_data:
            df = fund_flow_data["fund_flow"]
            stock_data.is_market = fund_flow_data.get("is_market", False)
            if not df.empty:
                try:
                    # 一致性检测放咽喉点：主源和页面兜底都汇到这里，两种来路都查。
                    # 原始异常进入内部日志和缓存守卫，用户提示按展示阈值筛选。
                    # 保留原始数值与全部行，避免一致性提示改变数据完整性。
                    # 每条记录前缀上游端点：事后排查"这份坏数据是谁给的"不用再猜。
                    violations = fund_flow_source.consistency_violations(
                        df, rendered="page_fallback" in (fund_flow_data.get("provider") or ""))
                    if violations:
                        endpoint = fund_flow_source.provider_endpoint(
                            fund_flow_data.get("provider"))
                        stock_data.fund_flow_anomalies = [
                            f"[{endpoint}] {v}" for v in violations
                        ]
                        stock_data.fund_flow_warnings = [
                            f"[{endpoint}] {v}" for v in fund_flow_source.consistency_warnings(
                                df, rendered="page_fallback" in (fund_flow_data.get("provider") or ""))
                        ]
                        shown = stock_data.fund_flow_anomalies[0] \
                            if len(violations) == 1 \
                            else f"{stock_data.fund_flow_anomalies[0]} 等 {len(violations)} 行"
                        logger.warning(
                            "资金流向数据一致性可疑 %s: %s",
                            canonical_symbol, shown,
                        )
                    stock_data.fund_flow_history = self._build_fund_flow_history(
                        df, canonical_symbol, stock_data.is_market
                    )
                    if stock_data.fund_flow_history is None:
                        stock_data.fetch_failures.append("fund_flow")
                    # 报告里那句"只取到 N/M"和这里拦不拦缓存，是同一个 ``supply`` 算出来的：
                    # 输入完全一样（资金流日期数组 + 同报告的 K 线日期数组 + 同一个 limit +
                    # 钉的那一天），所以两边数不出两个答案。基准不是 ``need.history_rows``
                    # 而是 ``min(limit, K线交易日数)``——新股只有 20 个交易日、页面给满 20 行
                    # 时那是齐全，不是缺 40 行，拦它就是把没坏的东西冻在反复回源上。
                    #
                    # 页面也没补上、手里仍是 delay 那一行：报告照常渲染，但它是降级结果，
                    # 不能进跨请求缓存——下一次页面可能就成功了，缓存住等于把一行历史冻进
                    # 整个 CLOSED 纪元（cache-design §七 不变量 4）。用 fetch_failures 表达，
                    # 它唯一的用途就是拦缓存。
                    #
                    # **只对真的渲染历史表的查询成立**（``fund_flow_history_table``
                    # 或钉了日期）。brief / medium 只印"当日主力净流入"一行，1 行和
                    # 120 行对它们的输出完全一样，"行数不够"因此不是降级——拿它拦缓存是纯亏：
                    #   - partial 对它们是**永久状态**，不是"下次可能好"，等不到那个下次；
                    #   - 代价实测：2026-09-07 收盘后 brief 15 次调用 15 次 Report cache
                    #     skipped、0 次命中，每次都全额打上游；连续三次调用还会因为上游当日
                    #     行抖动给出三个不同的值。
                    # 这道门的外层条件曾经是 fund_flow_page——它从"full 或钉日期"改成
                    # 配置链推导之后对 brief/medium 恒为真，规则 2（complete=False）会把
                    # delay 供数的 brief 全部拦成永久回源。条件必须按"渲染不渲染历史表"
                    # 写，不能复用那个变了语义的字段。
                    # "当日那一行还没落地"这个真问题由另一道守卫管（cache.is_cacheable_report
                    # 的 fund_flow_lagging），和行数无关，不受这里影响。
                    supply = fund_flow_source.fund_flow_supply(
                        (stock_data.fund_flow_history or {}).get("DATE"),
                        stock_data.date,
                        # 只有真的渲染历史表的请求才有"该有几行"这回事。brief / medium
                        # 钉日期时也带着 fund_flow_page，但它一张表都不画，按行数判就会
                        # 把它拦成永久回源——那正是上面那段例外要躲开的坑。
                        requirements.fund_flow_rows if requirements.fund_flow_history_table else 0,
                        fund_flow_source.date_to_ns(requirements.fund_flow_pinned_date),
                    )
                    if (
                        requirements.fund_flow_history_table
                        or requirements.fund_flow_pinned_date
                    ) and _fund_flow_report_incomplete(
                        fund_flow_data, fund_flow_need, supply,
                    ):
                        stock_data.fetch_failures.append("fund_flow:partial")
                    latest = df.iloc[-1] if len(df) > 0 else None
                    if latest is not None:
                        # 字段映射表：(DataFrame字段名, StockData属性名, 是否为占比)
                        fields = [
                            ("主力净流入-净额", "fund_main_amount", False),
                            ("主力净流入-净占比", "fund_main_ratio", True),
                            ("超大单净流入-净额", "fund_xl_amount", False),
                            ("超大单净流入-净占比", "fund_xl_ratio", True),
                            ("大单净流入-净额", "fund_l_amount", False),
                            ("大单净流入-净占比", "fund_l_ratio", True),
                            ("中单净流入-净额", "fund_m_amount", False),
                            ("中单净流入-净占比", "fund_m_ratio", True),
                            ("小单净流入-净额", "fund_s_amount", False),
                            ("小单净流入-净占比", "fund_s_ratio", True),
                        ]
                        for df_col, attr, is_ratio in fields:
                            if df_col in df.columns:
                                val = latest.get(df_col, 0)
                                if is_ratio:
                                    val = val / 100.0  # 转换为 0.0-1.0
                                setattr(stock_data, attr, np.array([val], dtype=np.float64))
                except Exception as e:
                    logger.warning(f"处理资金流向数据失败: {e}")
                    stock_data.fetch_failures.append("fund_flow")

        stock_data.fetch_failures = list(dict.fromkeys(stock_data.fetch_failures))
        
        return stock_data
    
    async def fetch_stock_list(self) -> List[Dict[str, str]]:
        """获取股票列表"""
        def _fetch():
            df = ef.stock.get_realtime_quotes()
            result = []
            if df is not None and not df.empty:
                for _, row in df.iterrows():
                    code = str(row["股票代码"])
                    name = str(row["股票名称"])
                    prefix = "SH" if code.startswith(("6", "5")) else "SZ"
                    result.append({"code": f"{prefix}{code}", "name": name})
            return result
        
        return await _run_in_executor(_fetch)
