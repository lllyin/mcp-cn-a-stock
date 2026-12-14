"""无页面标的（科创50 等）的盘中实时资金流：push2delay 分钟线 provider 与报告接线。

样例分钟线是 2026-09-07 10:16 从接口抄的：科创50 46 行，最后一行五个净流入，无净占比。
"""

from __future__ import annotations

import datetime
import time
from io import StringIO

import numpy as np
import pytest

from finmcp import research
from finmcp.datasource import platform as pf
from finmcp.datasource import realtime_fund_flow_source as rt
from finmcp.datasource.fund_flow_source import FundFlowRequest
from finmcp.datasource.platforms.eastmoney import (
    EastmoneyDelayPlatform,
    EastmoneyGatewayPlatform,
    EastmoneyPlatform,
)

LAST = "2026-09-07 10:16,278061749.0,-444315993.0,166193970.0,-525206307.0,803268056.0"
PAYLOAD = {"rc": 0, "data": {"code": "000688", "name": "科创50", "klines": [
    "2026-09-07 09:31,95322128.0,-64627066.0,-31944784.0,-13920528.0,109242656.0", LAST]}}
INDEX_PAYLOAD = {**PAYLOAD, "data": {**PAYLOAD["data"], "code": "000001"}}
REQUEST = FundFlowRequest(code="000688", symbol="SH000688", is_index=True)


@pytest.fixture(autouse=True)
def fixed_market_clock(monkeypatch):
    from finmcp import market_session

    now = datetime.datetime(2026, 9, 7, 10, 16, 25, tzinfo=market_session.SHANGHAI_TZ)
    monkeypatch.setattr(market_session, "now_shanghai", lambda value=None: now if value is None else value)
    monkeypatch.setattr(market_session, "_is_trading_day", lambda day: day.weekday() < 5)
    monkeypatch.setattr(market_session, "_previous_trading_day", lambda day: datetime.date(2026, 9, 4))


def _serve(payload):
    return staticmethod(lambda secid: payload)


# --- provider -----------------------------------------------------------------


def test_the_last_minute_row_is_the_running_total(monkeypatch):
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve(PAYLOAD))
    flow = EastmoneyDelayPlatform().fetch_realtime_fund_flow(REQUEST)
    assert flow.time == "2026-09-07 10:16"
    # 列序与日线前六位相同：主力、小单、中单、大单、超大单
    assert (flow.main_net, flow.s_net, flow.m_net, flow.l_net, flow.xl_net) == (
        278061749.0, -444315993.0, 166193970.0, -525206307.0, 803268056.0)
    assert flow.name == "科创50" and flow.source == "eastmoney_delay"
    assert [k for k, _ in flow.rows()] == ["主力", "超大单", "大单", "中单", "小单"]


@pytest.mark.parametrize("source", ["eastmoney_delay", "eastmoney"])
def test_unclosed_tail_does_not_hide_latest_closed_minute(monkeypatch, source):
    payload = {**PAYLOAD, "data": {**PAYLOAD["data"], "klines": [
        LAST, "2026-09-07 10:17,290000000,-450000000,160000000,-520000000,810000000",
    ]}}
    monkeypatch.setattr(type(pf.get(source)), "_get_minutes", _serve(payload))

    flow = rt.resolve_stage(source, REQUEST, day=datetime.date(2026, 9, 7))

    assert flow is not None
    assert flow.time == "2026-09-07 10:16"
    assert flow.main_net == 278061749.0


@pytest.mark.parametrize("payload", [None, {}, {"data": None}, {"data": {"klines": []}},
                                     {"data": {"klines": ["2026-09-07 09:31,1,2"]}}])
def test_no_minute_rows_is_none(monkeypatch, payload):
    """盘外分钟线是空的；缺字段也当没有，不编数。"""
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve(payload))
    assert EastmoneyDelayPlatform().fetch_realtime_fund_flow(REQUEST) is None


def test_the_delay_platform_declares_the_capability():
    assert {"fund_flow", "realtime_fund_flow"} <= pf.get("eastmoney_delay").capabilities
    assert rt.DEFAULT_PROVIDER_ORDER == ("eastmoney_delay", "eastmoney")


# --- 第二分钟源：push2 与 push2delay 同口径 ---------------------------------------
#
# 2026-12-13 15:22 实测两主机同一份 240 行逐字节相同（上证、600519、399006、
# 510300、000688），最后一行也相同；push2his 的 klt=1 为空。push2 在伪装通道的
# 接管名单里，push2delay 被拒时它还有一条。


def test_the_main_platform_can_serve_minutes():
    """昨天之前只有 delay 声明实时能力，push2 明明同一个接口却接不进来。"""
    assert "realtime_fund_flow" in pf.get("eastmoney").capabilities


def test_the_main_platform_reads_the_same_minute_series(monkeypatch):
    monkeypatch.setattr(EastmoneyPlatform, "_get_minutes", _serve(PAYLOAD))
    flow = EastmoneyPlatform().fetch_realtime_fund_flow(REQUEST)
    assert flow is not None
    assert (flow.main_net, flow.xl_net, flow.l_net, flow.m_net, flow.s_net) == (
        278061749.0, 803268056.0, -525206307.0, 166193970.0, -444315993.0)
    assert flow.source == "eastmoney"


def test_both_minute_platforms_ask_their_own_host(monkeypatch):
    """两个平台打的是两台主机，不是同一台——否则第二源没有意义。"""
    asked = {}

    def record(platform, monkeypatch):
        def fake(secid):
            asked[platform] = secid
            return PAYLOAD
        monkeypatch.setattr(
            type(pf.get(platform)), "_get_minutes", staticmethod(fake)
        )

    record("eastmoney", monkeypatch)
    record("eastmoney_delay", monkeypatch)
    assert rt.resolve_stage("eastmoney", REQUEST).source == "eastmoney"
    assert rt.resolve_stage("eastmoney_delay", REQUEST).source == "eastmoney_delay"
    assert asked == {"eastmoney": "1.000688", "eastmoney_delay": "1.000688"}


def test_the_gateway_platform_declares_realtime():
    """付费网关的分钟线还没验证过，但它是链尾一级；不声明能力配置里写了也会被丢。"""
    assert "realtime_fund_flow" in pf.get("eastmoney_gateway").capabilities


def test_the_gateway_platform_asks_the_same_minute_endpoint_through_the_gateway(monkeypatch):
    """网关只换传输：URL、参数、解析与直连那两级完全一致。"""
    from finmcp.datasource import http_channel

    seen = {}

    class FakeResponse:
        def json(self):
            return PAYLOAD

    def fake_gateway_request(method, url, **kwargs):
        seen["method"], seen["url"] = method, url
        seen["params"] = kwargs.get("params") or {}
        return FakeResponse()

    monkeypatch.setattr(http_channel, "gateway_request", fake_gateway_request)
    flow = EastmoneyGatewayPlatform().fetch_realtime_fund_flow(REQUEST)
    assert seen["method"] == "GET"
    assert seen["url"] == "https://push2.eastmoney.com/api/qt/stock/fflow/kline/get"
    assert seen["params"]["klt"] == "1" and seen["params"]["secid"] == "1.000688"
    assert flow is not None and flow.source == "eastmoney_gateway"
    assert flow.main_net == 278061749.0


def test_an_unconfigured_gateway_yields_nothing(monkeypatch):
    """没配网关时链尾这一级拿到 None：不编数，调用方继续按"暂无"收尾。

    ``gateway_request`` 在没配网关时直接返回 None（不发网络请求），这里钉住的是
    "这一级不会因为网关缺席就给出一个假的五档"。
    """
    from finmcp.datasource import http_channel

    monkeypatch.setattr(http_channel, "gateway_request", lambda *a, **k: None)
    assert EastmoneyGatewayPlatform().fetch_realtime_fund_flow(REQUEST) is None


# --- 链总预算 -------------------------------------------------------------------
#
# AGENTS §三：任何「N × 单次超时」的结构都要有总预算，调小单次超时只是换个系数。
# 实时链现在默认有三条分钟线级（delay → push2 → 网关），没有这个函数就是 3×15s。


def test_chain_budget_includes_cache_wait_page_and_gateway_following(monkeypatch):
    from finmcp import cache, request_control
    from finmcp.datasource import gateway, http_channel, realtime_ff

    class FakeClient:
        def leader_budget(self, timeout):
            assert timeout == http_channel.EASTMONEY_FALLBACK_TIMEOUT_SECONDS
            return 80.0

    monkeypatch.setattr(gateway, "get_gateway_client", FakeClient)
    monkeypatch.setattr(http_channel, "installed_mode", lambda: "direct")
    direct = cache._INFLIGHT_WAIT_SECONDS + request_control.timeout_seconds(rt.MINUTE_STAGE_TIMEOUT_SECONDS)
    order = ("eastmoney_delay", "eastmoney_delay", "eastmoney", "fund_flow_page", "eastmoney_gateway")
    assert rt.chain_budget_seconds(order) == (
        2 * direct + realtime_ff.realtime_page_budget_seconds() + cache._INFLIGHT_WAIT_SECONDS + 160.0
    )


def test_unconfigured_gateway_does_not_inflate_deadline(monkeypatch):
    from finmcp.datasource import gateway

    monkeypatch.setattr(gateway, "get_gateway_client", lambda: None)
    assert rt.chain_budget_seconds(("eastmoney_gateway",)) == 0.0


def test_explicit_cap_can_shorten_but_zero_keeps_the_structural_deadline(monkeypatch):
    order = ("fund_flow_page", "eastmoney_delay")
    structural = rt.chain_budget_seconds(order)
    monkeypatch.setattr(rt, "FUND_FLOW_REALTIME_BUDGET_SECONDS", 0.0)
    assert rt.effective_budget_seconds(order) == structural
    monkeypatch.setattr(rt, "FUND_FLOW_REALTIME_BUDGET_SECONDS", 90.0)
    assert rt.effective_budget_seconds(order) == min(90.0, structural)
    assert rt.effective_budget_seconds(()) == 0.0


def test_cache_wait_does_not_restart_an_expired_stage(monkeypatch):
    from finmcp import cache as cache_module

    cache = cache_module.cache_for(rt.CACHE_NAMESPACE)
    cache.enabled, cache.disk_enabled = True, False
    key = cache_module.key_for(rt.CACHE_NAMESPACE, "1.000688:eastmoney_delay").digest()
    assert cache.claim(key) is None
    sends = []
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes",
                        staticmethod(lambda secid: sends.append(secid) or PAYLOAD))
    monkeypatch.setattr(cache_module, "_INFLIGHT_WAIT_SECONDS", 0.15)
    try:
        assert rt.resolve_stage("eastmoney_delay", REQUEST, deadline=time.monotonic() + 0.09) is None
        assert not sends
    finally:
        cache.release(key)


def test_direct_transport_gets_only_the_remaining_time(monkeypatch):
    import requests

    seen = []

    class Response:
        def json(self):
            return PAYLOAD

    def get(url, **kwargs):
        seen.append(kwargs["timeout"])
        return Response()

    monkeypatch.setattr(requests, "get", get)
    assert rt.resolve_stage("eastmoney_delay", REQUEST, deadline=time.monotonic() + 0.3)
    from finmcp import request_control
    assert 0 < request_control.timeout_seconds(seen[0]) <= 0.3


@pytest.mark.asyncio
async def test_page_wait_is_inside_the_realtime_deadline(monkeypatch, configured_realtime):
    import asyncio
    from finmcp.datasource import realtime_ff

    cancelled = []

    async def slow_page(*args, **kwargs):
        try:
            await asyncio.sleep(0.15)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(realtime_ff, "fetch_page_shared", slow_page)
    monkeypatch.setattr(rt, "FUND_FLOW_REALTIME_BUDGET_SECONDS", 0.08)
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(lambda _: pytest.fail("late send")))
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", configured_realtime)
    assert cancelled == [True]
    assert "盘中实时数据暂时不可用" in fp.getvalue()


@pytest.mark.asyncio
async def test_cancelled_report_signals_inflight_minute_worker(monkeypatch, configured_realtime):
    import asyncio
    import threading
    from finmcp import request_control

    entered, release, exited = (threading.Event() for _ in range(3))
    cancelled = []

    def get_minutes(secid):
        entered.set()
        try:
            release.wait(2)
            request_control.check_cancelled()
        except request_control.RequestCancelled:
            cancelled.append(True)
            raise
        finally:
            exited.set()
        return PAYLOAD

    monkeypatch.setenv("REALTIME_FUND_FLOW_PROVIDERS", "eastmoney_delay")
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(get_minutes))
    task = asyncio.create_task(research.build_trading_data(StringIO(), "SH000688", _raw_data()))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        assert await asyncio.to_thread(exited.wait, 2)
    assert cancelled == [True]


def test_a_stage_receives_the_remaining_budget(monkeypatch):
    """预算要真的穿到阻塞调用里，否则单级还是能跑满自己的最坏耗时。"""
    from finmcp import request_control

    seen = {}

    def record(secid):
        budget = request_control.current_budget()
        seen["remaining"] = None if budget is None else budget.remaining()
        return PAYLOAD

    monkeypatch.setenv("REALTIME_FUND_FLOW_PROVIDERS", "eastmoney_delay")
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(record))
    flow = rt.resolve_stage("eastmoney_delay", REQUEST, deadline=time.monotonic() + 4.0)
    assert flow is not None
    assert seen["remaining"] is not None and 0 < seen["remaining"] <= 4.0


def test_a_stage_past_its_deadline_does_not_send(monkeypatch):
    """截止时间已过就根本不发请求——不是发出去再等它超时。"""
    monkeypatch.setattr(
        EastmoneyDelayPlatform, "_get_minutes", staticmethod(lambda _: pytest.fail("不该发请求"))
    )
    assert rt.resolve_stage(
        "eastmoney_delay", REQUEST, deadline=time.monotonic() - 1.0
    ) is None


def test_the_degraded_push2_is_skipped_but_the_chain_continues(monkeypatch):
    """伪装通道暂停时 push2 那一级被跳过——这是实测过的门，不是新漏洞。

    ``EastmoneyPlatform.degraded()`` 在伪装通道冷却且没有凭据时返回 True：那几个
    主机被列进接管名单的理由正是它们拒绝原生请求，暂停期内是已知必败。跳过的代价
    是第二分钟源在这一段失效，好处是不为一条必败通道付满重试预算；链继续往下走到
    网关。这里钉住"跳过不吞掉整条链"，否则第二源会变成一个静默的洞。
    """
    from finmcp.datasource import http_channel, eastmoney_auth

    monkeypatch.setenv(
        "REALTIME_FUND_FLOW_PROVIDERS", "eastmoney_delay,eastmoney,eastmoney_gateway"
    )
    asked = []

    def fail_delay(secid):
        asked.append("eastmoney_delay")
        raise OSError("push2delay connection reset")

    def must_not_run(secid):
        asked.append("eastmoney")
        return PAYLOAD

    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(fail_delay))
    monkeypatch.setattr(EastmoneyPlatform, "_get_minutes", staticmethod(must_not_run))
    monkeypatch.setattr(http_channel, "impersonated_hosts_degraded", lambda: True)
    monkeypatch.setattr(eastmoney_auth, "has_credential", lambda: False)
    monkeypatch.setattr(
        EastmoneyGatewayPlatform, "fetch_realtime_fund_flow",
        lambda self, req: _flow(),
    )
    flow = rt.resolve_stage("eastmoney", REQUEST)
    assert flow is None
    assert asked == []
    # 单级跳过之后，整条链仍然到得了网关
    assert rt._fetch_within_budget(rt.configured_order(), REQUEST, None) is not None


def test_blocking_stage_checks_the_worker_budget(monkeypatch):
    """截止时间必须真的截断阻塞调用，而不是只在进循环时看一眼。

    用一个不会自己结束的发送端：它按 ``requests`` 的语义尊重 timeout 时应该
    在剩余预算内抛超时；这里的替身显式检查预算是否已被夹到剩余秒数。
    """
    from finmcp import request_control

    observed = {}

    def hanging(secid):
        budget = request_control.current_budget()
        observed["has_budget"] = budget is not None
        if budget is not None:
            observed["remaining"] = budget.remaining()
            raise request_control.BudgetExceeded("budget")
        return PAYLOAD

    monkeypatch.setenv("REALTIME_FUND_FLOW_PROVIDERS", "eastmoney_delay")
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(hanging))
    started = time.monotonic()
    flow = rt.resolve_stage("eastmoney_delay", REQUEST, deadline=started + 2.0)
    elapsed = time.monotonic() - started
    assert flow is None
    assert observed["has_budget"] is True
    assert 0 < observed["remaining"] <= 2.0
    assert elapsed < 1.0        # 没有退回去重试，也没有跑满单次超时


def test_resolve_stops_asking_when_the_chain_budget_is_spent(monkeypatch):
    """无页面的标的走 ``resolve``，它也必须受同一个总预算约束。

    没有这一条，默认三级就是 3 × 15s：调小单次超时只是换个系数（AGENTS §三）。
    """
    from finmcp import cache as cache_module

    monkeypatch.setenv(
        "REALTIME_FUND_FLOW_PROVIDERS", "eastmoney_delay,eastmoney,eastmoney_gateway"
    )
    asked = []

    def slow_delay(secid):
        asked.append("eastmoney_delay")
        time.sleep(0.35)
        return {"data": None}          # 空结果，链要继续往下走

    def never(secid):
        asked.append("eastmoney")
        return PAYLOAD

    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(slow_delay))
    monkeypatch.setattr(EastmoneyPlatform, "_get_minutes", staticmethod(never))
    monkeypatch.setattr(
        EastmoneyGatewayPlatform, "fetch_realtime_fund_flow", lambda self, req: never(req.secid)
    )
    # 预算只够第一级：它慢过这个值之后，后面的级不该再发请求
    monkeypatch.setattr(rt, "chain_budget_seconds", lambda order: 0.2)

    cache = cache_module.cache_for(rt.CACHE_NAMESPACE)
    cache.clear(); cache.enabled, cache.disk_enabled = True, False
    try:
        assert rt.resolve(REQUEST) is None
    finally:
        cache.clear()
        cache.enabled = False
    assert asked == ["eastmoney_delay"]


# --- resolve ------------------------------------------------------------------


def test_resolve_goes_through_the_registry(monkeypatch):
    monkeypatch.delenv("REALTIME_FUND_FLOW_PROVIDERS", raising=False)
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve(PAYLOAD))
    flow = rt.resolve(REQUEST)
    assert flow is not None and flow.main_net == 278061749.0 and flow.source == "eastmoney_delay"


def test_the_tier_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("REALTIME_FUND_FLOW_PROVIDERS", "off")
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve(PAYLOAD))
    assert rt.configured_order() == ()
    assert rt.resolve(REQUEST) is None


def test_resolve_stage_asks_only_the_named_platform(monkeypatch):
    """报告层按显式顺序编排时，每一级单独取——不能被别的平台的结果顶掉。"""
    from finmcp import cache as cache_module

    calls = []

    def get_minutes(secid):
        calls.append(secid)
        return PAYLOAD

    monkeypatch.delenv("REALTIME_FUND_FLOW_PROVIDERS", raising=False)
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(get_minutes))
    cache = cache_module.cache_for(rt.CACHE_NAMESPACE)
    cache.clear(); cache.enabled, cache.disk_enabled = True, False
    try:
        assert rt.resolve_stage("eastmoney_delay", REQUEST) is not None
        assert rt.resolve_stage("not_a_platform", REQUEST) is None
        # 同名第二问走秒级缓存，不再打上游
        rt.resolve_stage("eastmoney_delay", REQUEST)
        assert calls == ["1.000688"]
    finally:
        cache.clear()
        cache.enabled = False


def test_a_repeat_within_the_window_does_not_hit_the_host_again(monkeypatch):
    """同一批指数 brief / medium / full 先后各渲染一次，只该问一次 push2delay。"""
    from finmcp import cache as cache_module

    calls = []

    def get_minutes(secid):
        calls.append(secid)
        return PAYLOAD

    monkeypatch.delenv("REALTIME_FUND_FLOW_PROVIDERS", raising=False)
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(get_minutes))
    cache = cache_module.cache_for(rt.CACHE_NAMESPACE)
    cache.clear()
    cache.enabled, cache.disk_enabled = True, False
    try:
        rt.resolve(REQUEST)
        rt.resolve(REQUEST)
        assert calls == ["1.000688"]
    finally:
        cache.clear()
        cache.enabled = False


# --- 报告接线 --------------------------------------------------------------------


def _raw_data(amount: float = 3.0535e10):
    return {
        "SYMBOL": "SH000688",
        "NAME": "科创50",
        "DATE": np.array([int(datetime.datetime(2026, 9, 7).timestamp() * 1e9)]),
        "OPEN": np.array([1596.58]), "HIGH": np.array([1600.24]), "LOW": np.array([1579.02]),
        "CLOSE": np.array([1594.63]), "VOLUME": np.array([2447800.0]), "AMOUNT": np.array([amount]),
    }


def _flow():
    return rt.RealtimeFundFlow(
        time="2026-09-07 10:16", main_net=278061749.0, xl_net=803268056.0, l_net=-525206307.0,
        m_net=166193970.0, s_net=-444315993.0, name="科创50", source="eastmoney_delay",
    )


@pytest.mark.asyncio
async def test_a_symbol_without_a_page_gets_its_five_lines_from_the_provider(monkeypatch):
    monkeypatch.setattr(research, "is_realtime_fund_flow_window", lambda now=None: True)
    monkeypatch.setattr(research.realtime_fund_flow_source, "resolve", lambda request, **_: _flow())
    fp = StringIO()
    await research.build_trading_data(fp, "SH000688", _raw_data())
    text = fp.getvalue()
    assert "- 标的名称: 科创50" in text
    # 净占比 = 净流入 / 当日成交额（305.35 亿），与页面口径同一种写法
    assert "- 当日主力净流入: 2.78亿  主力净占比: 0.91%" in text
    assert "- 当日超大单净流入: 8.03亿  超大单净占比: 2.63%" in text
    assert "- 当日大单净流入: -5.25亿  大单净占比: -1.72%" in text
    assert "- 当日中单净流入: 1.66亿  中单净占比: 0.54%" in text
    assert "- 当日小单净流入: -4.44亿  小单净占比: -1.46%" in text
    assert "暂无实时资金流向" not in text


@pytest.mark.asyncio
async def test_without_turnover_the_ratio_is_left_blank(monkeypatch):
    monkeypatch.setattr(research, "is_realtime_fund_flow_window", lambda now=None: True)
    monkeypatch.setattr(research.realtime_fund_flow_source, "resolve", lambda request, **_: _flow())
    fp = StringIO()
    await research.build_trading_data(fp, "SH000688", _raw_data(amount=0.0))
    assert "- 当日主力净流入: 2.78亿  主力净占比: --" in fp.getvalue()


@pytest.mark.asyncio
async def test_nothing_from_the_provider_keeps_the_old_wording(monkeypatch):
    monkeypatch.setattr(research, "is_realtime_fund_flow_window", lambda now=None: True)
    monkeypatch.setattr(research.realtime_fund_flow_source, "resolve", lambda request, **_: None)
    fp = StringIO()
    await research.build_trading_data(fp, "SH000688", _raw_data())
    assert "- 暂无实时资金流向" in fp.getvalue()


@pytest.mark.asyncio
async def test_a_provider_error_is_not_fatal(monkeypatch):
    monkeypatch.setattr(research, "is_realtime_fund_flow_window", lambda now=None: True)

    def boom(request, **_):
        raise RuntimeError("push2delay down")

    monkeypatch.setattr(research.realtime_fund_flow_source, "resolve", boom)
    fp = StringIO()
    await research.build_trading_data(fp, "SH000688", _raw_data())
    assert "- 暂无实时资金流向" in fp.getvalue()


@pytest.mark.asyncio
async def test_an_api_today_row_still_wins(monkeypatch):
    """API 日线有当天行时输出逐字不变，provider 一次都不问。"""
    monkeypatch.setattr(research, "is_realtime_fund_flow_window", lambda now=None: True)
    monkeypatch.setattr(research, "print_api_fund_flow_if_today",
                        lambda fp, data, today=None: print("- 当日主力净流入: 1.00亿  主力净占比: 1.00%", file=fp) or True)
    asked = []
    monkeypatch.setattr(research.realtime_fund_flow_source, "resolve",
                        lambda request, **_: asked.append(request) or _flow())
    fp = StringIO()
    await research.build_trading_data(fp, "SH000688", _raw_data())
    assert asked == []
    assert "- 当日主力净流入: 1.00亿" in fp.getvalue()


@pytest.mark.asyncio
async def test_symbols_with_a_page_are_untouched(monkeypatch):
    """有页面的标的仍走浏览器，不问 provider。"""
    monkeypatch.setattr(research, "is_realtime_fund_flow_window", lambda now=None: True)
    asked = []
    monkeypatch.setattr(research.realtime_fund_flow_source, "resolve",
                        lambda request, **_: asked.append(request) or _flow())

    async def fake_get_fund_flow(targets, **_):
        return '{"000001": {"标的名称": "上证指数", "主力净流入": "1亿", "主力净比(%)": 1}}'

    monkeypatch.setattr(research, "get_fund_flow", fake_get_fund_flow)
    data = _raw_data(); data["SYMBOL"] = "SH000001"; data["NAME"] = "上证指数"
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", data)
    assert asked == []
    assert "上证指数" in fp.getvalue()


@pytest.fixture
def configured_realtime(monkeypatch):
    from finmcp import market_session

    monkeypatch.setenv("REALTIME_FUND_FLOW_PROVIDERS", "fund_flow_page,eastmoney_delay")
    monkeypatch.setattr(research, "is_realtime_fund_flow_window", lambda: True)
    now = datetime.datetime(2026, 9, 7, 10, 16, 25, tzinfo=market_session.SHANGHAI_TZ)
    monkeypatch.setattr(market_session, "now_shanghai", lambda *_: now)
    monkeypatch.setattr(rt, "expected_minute_time", lambda *_: last_minute_time())
    data = _raw_data()
    data.update(SYMBOL="SH000001", NAME="上证指数")
    return data


def last_minute_time():
    return datetime.datetime(2026, 9, 7, 10, 16)


@pytest.mark.asyncio
@pytest.mark.parametrize("prefetch", [False, True])
async def test_opt_in_page_failure_reaches_direct_minutes(monkeypatch, configured_realtime, prefetch):
    from finmcp.datasource import realtime_ff

    attempted = []

    async def failed_page(symbol, **_):
        attempted.append("page")
        raise realtime_ff.FundFlowPageUnavailable("no today panel")

    def get_minutes(secid):
        attempted.append(secid)
        return INDEX_PAYLOAD

    async def legacy_page_failure(symbols, **_):
        return '{"000001": {"error": "no today panel"}}'

    monkeypatch.setattr(research, "get_fund_flow", legacy_page_failure)
    monkeypatch.setattr(realtime_ff, "fetch_page_shared", failed_page)
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(get_minutes))
    live = research.start_realtime_fund_flow_prefetch("SH000001") if prefetch else None
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", configured_realtime, realtime_fund_flow=live)
    assert "当日主力净流入: 2.78亿  主力净占比: 0.91%" in fp.getvalue()
    assert "当日小单净流入: -4.44亿" in fp.getvalue()
    assert attempted == ["page", "1.000001"]


def _install_page(monkeypatch, *, missing=(), attempted=None):
    from finmcp.datasource import realtime_ff
    from finmcp.datasource.fund_flow_page import TODAY_FIELDS, parse_fund_flow_page

    cells = "".join(
        f'<td data-field="{field}">'
        f'{"--" if field in missing else ("1.00亿" if field == "f62" else "0.00")}'
        f"</td>"
        for field in TODAY_FIELDS
    )
    html = (
        '<div class="title">上证指数(000001)</div>'
        f"<table><tr>{cells}</tr></table>"
    )
    page = parse_fund_flow_page(html)

    async def load_page(symbol, **_):
        if attempted is not None:
            attempted.append("page")
        return page

    async def legacy_page(symbols, **_):
        import json

        return json.dumps({"000001": realtime_ff._page_to_realtime_dict("000001", page)})

    monkeypatch.setattr(realtime_ff, "fetch_page_shared", load_page)
    monkeypatch.setattr(research, "get_fund_flow", legacy_page)
    return page


@pytest.mark.asyncio
async def test_page_first_consumes_completed_prefetch_without_reopening_page(monkeypatch, configured_realtime):
    import asyncio
    from finmcp.datasource import realtime_ff

    page = _install_page(monkeypatch)
    loads = 0

    async def fetch_once(symbol, **kwargs):
        nonlocal loads
        loads += 1
        return page

    async def legacy(*args, **kwargs):
        raise AssertionError("configured renderer must use parsed prefetch")

    async def load_direct(symbol, **kwargs):
        nonlocal loads
        loads += 1
        return None

    monkeypatch.setattr(realtime_ff, "fetch_realtime_page", fetch_once)
    monkeypatch.setattr(research, "get_fund_flow", legacy)
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve(None))
    live = research.start_realtime_fund_flow_prefetch("SH000001")
    assert live is not None
    await live.task
    monkeypatch.setattr(realtime_ff, "fetch_page_shared", load_direct)
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", configured_realtime, realtime_fund_flow=live)
    assert "当日主力净流入: 1.00亿  主力净占比: 0.00%" in fp.getvalue()
    assert loads == 1


def test_implicit_realtime_gateway_requires_operator_opt_in(monkeypatch):
    monkeypatch.delenv(rt.PROVIDER_ORDER_ENV, raising=False)
    monkeypatch.setattr(rt.pf, "configured_order", lambda *args: (*rt.DEFAULT_PROVIDER_ORDER, "eastmoney_gateway"))
    monkeypatch.setenv("AKSHARE_PROXY_ENABLED", "0")
    assert "eastmoney_gateway" not in rt.configured_order()
    monkeypatch.setenv(rt.PROVIDER_ORDER_ENV, "eastmoney_delay,eastmoney_gateway")
    assert rt.configured_order()[-1] == "eastmoney_gateway"


@pytest.mark.asyncio
async def test_complete_page_with_real_zero_short_circuits(monkeypatch, configured_realtime):
    _install_page(monkeypatch)
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(lambda _: pytest.fail("page was complete")))
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", configured_realtime)
    assert "当日主力净流入: 1.00亿  主力净占比: 0.00%" in fp.getvalue()
    for tier in ("超大单", "大单", "中单", "小单"):
        assert f"当日{tier}净流入: 0.00  {tier}净占比: 0.00%" in fp.getvalue()


@pytest.mark.asyncio
async def test_page_placeholder_cannot_short_circuit_minutes(monkeypatch, configured_realtime):
    _install_page(monkeypatch, missing=("f84",))
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve(INDEX_PAYLOAD))
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", configured_realtime)
    assert "当日小单净流入: -4.44亿" in fp.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [LAST.replace("10:16", "09:35"), LAST.replace("-07", "-04"),
                                  LAST.replace("278061749.0", "nan"), LAST.replace("10:16", "garbage")])
async def test_unusable_minutes_do_not_replace_partial_page(monkeypatch, configured_realtime, row):
    _install_page(monkeypatch, missing=("f84", "f184"))
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve({**INDEX_PAYLOAD, "data": {**INDEX_PAYLOAD["data"], "klines": [row]}}))
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", configured_realtime)
    assert "当日主力净流入: 1.00亿  主力净占比: --" in fp.getvalue()
    assert "当日小单净流入" not in fp.getvalue()
    assert "当日资金流只取到部分档" in fp.getvalue()


def test_lunch_break_does_not_age_the_latest_morning_bar():
    from dataclasses import replace
    from finmcp.market_session import SHANGHAI_TZ

    flow = replace(_flow(), time="2026-09-07 11:30")
    now = datetime.datetime(2026, 9, 7, 13, 4, tzinfo=SHANGHAI_TZ)
    assert rt.is_usable(flow, now.date(), now=now)


@pytest.mark.asyncio
async def test_minute_first_configuration_does_not_prefetch_page(monkeypatch, configured_realtime):
    monkeypatch.setenv("REALTIME_FUND_FLOW_PROVIDERS", "eastmoney_delay,fund_flow_page")
    attempted = []
    _install_page(monkeypatch, attempted=attempted)
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve(INDEX_PAYLOAD))
    assert research.start_realtime_fund_flow_prefetch("SH000001") is None
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", configured_realtime)
    assert "当日小单净流入: -4.44亿" in fp.getvalue()
    assert attempted == []


@pytest.mark.asyncio
async def test_exhausted_realtime_chain_keeps_aligned_daily(monkeypatch, configured_realtime):
    from finmcp.datasource import realtime_ff

    async def empty_page(symbol, **_):
        raise realtime_ff.FundFlowPageUnavailable("no live data")

    async def legacy_error(symbols, **_):
        return '{"000001": {"error": "no live data"}}'

    monkeypatch.setattr(realtime_ff, "fetch_page_shared", empty_page)
    monkeypatch.setattr(research, "get_fund_flow", legacy_error)
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve({"data": None}))
    configured_realtime["_DS_FUND_FLOW"] = {
        "DATE": configured_realtime["DATE"],
        "A_A": np.array([100000000.0]), "A_R": np.array([0.01]),
    }
    configured_realtime.update(A_A=np.array([100000000.0]), A_R=np.array([0.01]))
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", configured_realtime)
    assert "当日主力净流入: 1.00亿  主力净占比: 1.00%" in fp.getvalue()


def test_stock_minute_rejects_significant_amount_inconsistency(monkeypatch):
    payload = {**PAYLOAD, "data": {**PAYLOAD["data"], "code": "600519", "market": 1}}
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve(payload))
    request = FundFlowRequest(code="600519", symbol="SH600519")
    assert EastmoneyDelayPlatform().fetch_realtime_fund_flow(request) is None


@pytest.mark.parametrize("changes", [
    {"rc": 1},
    {"data": {**PAYLOAD["data"], "code": "600519"}},
    {"data": {**PAYLOAD["data"], "market": 0}},
])
def test_minute_provider_rejects_mismatched_business_response(monkeypatch, changes):
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve({**PAYLOAD, **changes}))
    assert EastmoneyDelayPlatform().fetch_realtime_fund_flow(REQUEST) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_row", [
    LAST.replace("-07", "-04"), LAST.replace("10:16", "14:00"),
    LAST.replace("278061749.0", "nan"),
])
async def test_no_page_tries_next_source_after_unusable_minutes(monkeypatch, configured_realtime, bad_row):
    monkeypatch.setenv("REALTIME_FUND_FLOW_PROVIDERS", "eastmoney_delay,eastmoney")
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes",
                        _serve({**PAYLOAD, "data": {**PAYLOAD["data"], "klines": [bad_row]}}))
    monkeypatch.setattr(EastmoneyPlatform, "_get_minutes",
                        _serve({**PAYLOAD, "data": {**PAYLOAD["data"], "name": "科创50（有效）"}}))
    fp = StringIO()
    await research.build_trading_data(fp, "SH000688", {**_raw_data(), "NAME": ""})
    assert "- 标的名称: 科创50（有效）" in fp.getvalue()
    assert fp.getvalue().count("小单净流入:") == 1


@pytest.mark.asyncio
async def test_ratio_only_page_cannot_hide_aligned_daily_amounts(monkeypatch, configured_realtime):
    _install_page(monkeypatch, missing=("f62", "f66", "f72", "f78", "f84"))
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", _serve({"data": None}))
    daily = {f"{tier}_{field}": np.array([value]) for tier in ("A", "XL", "L", "M", "S")
             for field, value in (("A", 100000000.0), ("R", 0.01))}
    configured_realtime.update(daily, _DS_FUND_FLOW={"DATE": configured_realtime["DATE"], **daily})
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", configured_realtime)
    assert "当日主力净流入: 1.00亿  主力净占比: 1.00%" in fp.getvalue()
    assert "当日小单净流入: 1.00亿" in fp.getvalue()


# --- 默认路径必须逐字不变 ---------------------------------------------------------


def test_the_harness_does_not_let_the_local_env_pick_the_realtime_order():
    """部署用的 ``.env`` 不能决定测试走哪条分支。

    ``finmcp.config`` 导入期会 ``load_dotenv()``，所以 ``.env`` 里写了什么，测试就
    按什么跑。实际踩过：把 ``fund_flow_page`` 加进实时链之后，断言"有页面的标的走
    原页面路径"的那组测试整批失败，而代码本身没变。conftest 的 autouse fixture 负责
    把它清回代码默认值，这条测试钉住那个保证。

    只在 ``.env`` 真的写了这一项时才有东西可测：没有它，环境本来就干净，断言通过
    什么也证明不了。判据放在 ``.env`` 上，所以在哪个环境跑都是同一句话——"这台机器
    上的部署配置没有漏进测试"。
    """
    import os
    from pathlib import Path

    env_file = Path(__file__).resolve().parents[1] / ".env"
    if not env_file.exists():
        pytest.skip("当前环境没有 .env，没有可泄漏的部署配置")
    documented = {
        line.split("=", 1)[0].strip()
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    if "REALTIME_FUND_FLOW_PROVIDERS" not in documented:
        pytest.skip(".env 没有覆盖实时资金流顺序")
    assert "REALTIME_FUND_FLOW_PROVIDERS" not in os.environ
    assert rt.configured_order() == rt.DEFAULT_PROVIDER_ORDER


@pytest.mark.asyncio
async def test_default_configuration_keeps_the_legacy_page_render(monkeypatch):
    """默认配置（无 fund_flow_page）仍走原来的页面路径：同一份页面输出逐字相同。"""
    from finmcp.datasource import realtime_ff

    monkeypatch.delenv("REALTIME_FUND_FLOW_PROVIDERS", raising=False)
    monkeypatch.setattr(research, "is_realtime_fund_flow_window", lambda now=None: True)
    page = _install_page(monkeypatch, missing=("f84",))
    legacy = realtime_ff._page_to_realtime_dict("000001", page)
    monkeypatch.setattr(EastmoneyDelayPlatform, "_get_minutes", staticmethod(lambda _: pytest.fail("default path must not ask minutes")))
    data = _raw_data(); data.update(SYMBOL="SH000001", NAME="上证指数")
    fp = StringIO()
    await research.build_trading_data(fp, "SH000001", data)
    # 默认路径照旧把占位符渲染成 "0"：这是既有输出，本次不改。
    assert "当日小单净流入: 0  小单净占比: 0.00%" in fp.getvalue()
    assert set(legacy) == {"标的名称", "主力净流入", "主力净比(%)", "超大单净流入",
                           "超大单净比(%)", "大单净流入", "大单净比(%)", "中单净流入",
                           "中单净比(%)", "小单净流入", "小单净比(%)"}


# --- 分钟线可用性 ---------------------------------------------------------------


def test_usable_requires_finite_values_the_report_day_and_recent_time():
    base = dict(main_net=278061749.0, xl_net=803268056.0, l_net=-525206307.0,
                m_net=166193970.0, s_net=-444315993.0, name="科创50",
                source="eastmoney_delay")
    day = datetime.date(2026, 9, 7)
    expected = datetime.datetime(2026, 9, 7, 10, 16)

    assert rt.is_usable(rt.RealtimeFundFlow(time="2026-09-07 10:16", **base), day, now=expected)
    # 零是真值
    assert rt.is_usable(rt.RealtimeFundFlow(time="2026-09-07 10:16", **{**base, "main_net": 0.0}), day, now=expected)
    # 非有限值
    assert not rt.is_usable(rt.RealtimeFundFlow(time="2026-09-07 10:16", **{**base, "main_net": float("nan")}), day, now=expected)
    assert not rt.is_usable(rt.RealtimeFundFlow(time="2026-09-07 10:16", **{**base, "xl_net": float("inf")}), day, now=expected)
    # 不是报告数据日
    assert not rt.is_usable(rt.RealtimeFundFlow(time="2026-09-04 10:16", **base), day, now=expected)
    # 落后此刻应到的那一根太多（软过期端回来的旧值）
    assert not rt.is_usable(rt.RealtimeFundFlow(time="2026-09-07 09:35", **base), day, now=expected)
    # 时间戳本身解析不了
    assert not rt.is_usable(rt.RealtimeFundFlow(time="garbage", **base), day, now=expected)
    # 没有数据日期时不判日期，但仍挡陈旧值
    assert rt.is_usable(rt.RealtimeFundFlow(time="2026-09-07 10:16", **base), None, now=expected)
    assert not rt.is_usable(rt.RealtimeFundFlow(time="2026-09-04 10:16", **base), None, now=expected)


@pytest.mark.parametrize("moment,expected", [
    (datetime.datetime(2026, 9, 7, 10, 16, 25), datetime.datetime(2026, 9, 7, 10, 16)),
    (datetime.datetime(2026, 9, 7, 9, 20), datetime.datetime(2026, 9, 4, 15, 0)),
    (datetime.datetime(2026, 9, 7, 12, 0), datetime.datetime(2026, 9, 7, 11, 30)),
    (datetime.datetime(2026, 9, 7, 13, 5), datetime.datetime(2026, 9, 7, 13, 5)),
    (datetime.datetime(2026, 9, 6, 10, 0), datetime.datetime(2026, 9, 4, 15, 0)),
])
def test_expected_minute_time_follows_the_session(moment, expected):
    shanghai = datetime.timezone(datetime.timedelta(hours=8))
    assert rt.expected_minute_time(moment.replace(tzinfo=shanghai)) == expected
