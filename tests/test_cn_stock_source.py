"""
CN stock data source tests.
"""

import asyncio
import datetime
import threading
import time

import pandas as pd
import pytest

from finmcp.datasource import cn_stock_source as source_module
from finmcp.datasource import kline_source
from finmcp.datasource.platforms import tencent as tencent_module
from finmcp.datasource.cn_stock_source import CNStockDataSource
from finmcp.datasource.base import DataSource, FetchRequirements, StockData
from finmcp import datafeed


@pytest.fixture(autouse=True)
def _pin_kline_order(monkeypatch):
    """这个文件桩的都是腾讯和新浪，把 K 线源的顺序钉到这两家。

    默认顺序里同花顺排第一，不钉的话它会真发网络请求，测的就不是这里想测的东西了。
    同花顺自己的行为归 test_kline_source.py 和平台层的测试管。
    """
    monkeypatch.setenv("KLINE_PROVIDERS", "tencent,sina")
    # These tests provide historical frames; do not fetch a live bar to upsert
    # into them. Intraday normalization has its own provider tests.
    from finmcp.datasource import intraday_quote
    monkeypatch.setattr(intraday_quote, "resolve", lambda *a, **kw: None)

def _sample_kline_frame():
    return pd.DataFrame(
        [
            {
                "日期": pd.Timestamp("2026-06-16").date(),
                "开盘": 10.0,
                "收盘": 10.2,
                "最高": 10.5,
                "最低": 9.8,
                "成交量": 1_000_000,
                "成交额": 10_200_000.0,
                "振幅": 7.0,
                "涨跌幅": 2.0,
                "涨跌额": 0.2,
                "换手率": 1.0,
            }
        ]
    )


@pytest.mark.asyncio
async def test_executor_in_flight_limit_bounds_submitted_work(monkeypatch):
    active = 0
    peak = 0
    lock = threading.Lock()

    def blocking_call():
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with lock:
            active -= 1

    slots = asyncio.Semaphore(2)
    monkeypatch.setattr(source_module, "_get_data_fetch_slots", lambda: slots)

    await asyncio.gather(*(source_module._run_in_executor(blocking_call) for _ in range(8)))

    assert peak == 2


@pytest.mark.asyncio
async def test_executor_cancellation_holds_slot_until_thread_finishes(monkeypatch):
    slots = asyncio.Semaphore(1)
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()

    def first_call():
        first_started.set()
        release_first.wait(timeout=1)

    def second_call():
        second_started.set()

    monkeypatch.setattr(source_module, "_get_data_fetch_slots", lambda: slots)

    first = asyncio.create_task(source_module._run_in_executor(first_call))
    while not first_started.is_set():
        await asyncio.sleep(0.001)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(source_module._run_in_executor(second_call))
    await asyncio.sleep(0.02)
    assert not second_started.is_set()

    release_first.set()
    await second
    assert second_started.is_set()


@pytest.mark.asyncio
async def test_executor_cancellation_signals_the_worker(monkeypatch):
    slots = asyncio.Semaphore(1)
    started = threading.Event()
    stopped = threading.Event()

    def worker():
        cancel_event = source_module.gateway.current_request_cancel_event()
        assert cancel_event is not None
        started.set()
        while not cancel_event.is_set():
            time.sleep(0.005)
        stopped.set()

    monkeypatch.setattr(source_module, "_get_data_fetch_slots", lambda: slots)
    task = asyncio.create_task(source_module._run_in_executor(worker))
    while not started.is_set():
        await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert stopped.wait(0.5)


def test_executor_limiter_can_be_reused_across_event_loops(monkeypatch):
    monkeypatch.setattr(source_module, "FETCH_MAX_IN_FLIGHT", 1)

    def blocking_call():
        time.sleep(0.005)

    async def run_wave():
        await asyncio.gather(
            source_module._run_in_executor(blocking_call),
            source_module._run_in_executor(blocking_call),
        )

    asyncio.run(run_wave())
    asyncio.run(run_wave())


@pytest.mark.asyncio
async def test_executor_tasks_carry_the_request_context():
    """同步函数内部打的日志也要带 request_id。

    线程池 worker 有自己的一份 contextvars。不补绑的话，"获取K线数据失败" 和
    "Source breaker opened" 这类最需要串起来的行，request_id/tool/symbol 全是
    "-"，生产日志里就是这样。
    """
    from finmcp.observability import bind_log_context, log_context

    seen = []

    def worker():
        seen.append(log_context())

    with bind_log_context(request_id="req-1", tool="brief", symbol="SZ300408"):
        await source_module._run_in_executor(worker)

    assert seen == [("req-1", "brief", "SZ300408")]


@pytest.mark.asyncio
async def test_technical_requirements_skip_unused_sources(monkeypatch):
    datasource = CNStockDataSource()
    calls = []

    def fake_kline(code, start_date, end_date, adjust, symbol, include_unadjusted, *args):
        calls.append(("kline", include_unadjusted))
        frame = _sample_kline_frame()
        frame.loc[frame.index[-1], "日期"] = datetime.date.fromisoformat(end_date)
        return {"adjusted": frame, "unadj": frame, "adjust_type": adjust}

    def fake_realtime(code, symbol):
        calls.append(("realtime", symbol))
        return {"info": {"股票简称": "测试股票", "最新价": 10.2}}

    def unexpected(*args, **kwargs):
        raise AssertionError("unused data source should not be called")

    monkeypatch.setattr(datasource, "_fetch_kline_sync", fake_kline)
    monkeypatch.setattr(datasource, "_fetch_realtime_sync", fake_realtime)
    monkeypatch.setattr(datasource, "_fetch_finance_sync", unexpected)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", unexpected)

    result = await datasource.fetch_stock_data_with_requirements(
        "SH600000",
        "2024-01-01",
        "2026-06-17",
        requirements=FetchRequirements.technical(),
    )

    assert sorted(name for name, _ in calls) == ["kline", "realtime"]
    assert ("kline", False) in calls
    assert result.name == "测试股票"
    assert result.close.tolist() == [10.2]


@pytest.mark.asyncio
async def test_requirements_fall_back_for_legacy_datasource(monkeypatch):
    calls = []

    class LegacyDataSource(DataSource):
        @property
        def name(self):
            return "legacy"

        async def fetch_stock_data(self, symbol, start_date, end_date):
            calls.append((symbol, start_date, end_date))
            return StockData(symbol=symbol)

        async def fetch_stock_list(self):
            return []

    monkeypatch.setattr(datafeed, "get_datasource", lambda: LegacyDataSource())

    result = await datafeed.load_data_msd(
        "SH600000",
        "2026-01-01",
        "2026-01-02",
        requirements=FetchRequirements.technical(),
    )

    assert result == {}
    assert calls == [("SH600000", "2026-01-01", "2026-01-02")]


@pytest.mark.asyncio
async def test_default_requirements_keep_complete_fetch_plan(monkeypatch):
    datasource = CNStockDataSource()
    calls = []

    def fake_kline(code, start_date, end_date, adjust, symbol, include_unadjusted, *args):
        calls.append(("kline", include_unadjusted))
        frame = _sample_kline_frame()
        return {"adjusted": frame, "unadj": frame, "adjust_type": adjust}

    def fake_finance(code, symbol):
        calls.append(("finance", symbol))
        return None

    def fake_fund_flow(code, symbol, *args):
        calls.append(("fund_flow", symbol))
        return None

    def fake_realtime(code, symbol):
        calls.append(("realtime", symbol))
        return {"info": {"股票简称": "测试股票", "最新价": 10.2}}

    monkeypatch.setattr(datasource, "_fetch_kline_sync", fake_kline)
    monkeypatch.setattr(datasource, "_fetch_finance_sync", fake_finance)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", fake_fund_flow)
    monkeypatch.setattr(datasource, "_fetch_realtime_sync", fake_realtime)

    await datasource.fetch_stock_data("SH600000", "2024-01-01", "2026-06-17")

    assert sorted(name for name, _ in calls) == [
        "finance",
        "fund_flow",
        "kline",
        "realtime",
    ]
    assert ("kline", True) in calls


@pytest.mark.asyncio
async def test_source_failure_is_propagated_for_cache_safety(monkeypatch):
    datasource = CNStockDataSource()

    def fake_kline(code, start_date, end_date, adjust, symbol, include_unadjusted, *args):
        frame = _sample_kline_frame()
        return {"adjusted": frame, "unadj": frame, "adjust_type": adjust}

    monkeypatch.setattr(datasource, "_fetch_kline_sync", fake_kline)
    monkeypatch.setattr(
        datasource,
        "_fetch_finance_sync",
        lambda code, symbol: source_module._fetch_failure("finance"),
    )
    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", lambda code, symbol, *args: None)
    monkeypatch.setattr(
        datasource,
        "_fetch_realtime_sync",
        lambda code, symbol: {"info": {"股票简称": "测试股票", "最新价": 10.2}},
    )

    result = await datasource.fetch_stock_data("SH600123", "2024-01-01", "2026-06-17")

    assert result.fetch_failures == ["finance"]
    assert result.to_dict()["_DS_FETCH_FAILURES"] == ["finance"]


@pytest.mark.asyncio
async def test_etf_unsupported_finance_is_not_a_fetch_failure(monkeypatch):
    datasource = CNStockDataSource()

    def fake_kline(code, start_date, end_date, adjust, symbol, include_unadjusted, *args):
        frame = _sample_kline_frame()
        return {"adjusted": frame, "unadj": frame, "adjust_type": adjust}

    monkeypatch.setattr(datasource, "_fetch_kline_sync", fake_kline)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", lambda code, symbol, *args: None)
    monkeypatch.setattr(
        datasource,
        "_fetch_realtime_sync",
        lambda code, symbol: {"info": {"股票简称": "ETF", "最新价": 1.2}},
    )

    result = await datasource.fetch_stock_data("SZ159326", "2024-01-01", "2026-06-17")

    assert result.fetch_failures == []
    assert "_DS_FETCH_FAILURES" not in result.to_dict()


def test_simple_kline_skips_unadjusted_copy(monkeypatch):
    datasource = CNStockDataSource()
    seen = {}

    def fake_kline(code, start_date, end_date, adjust, symbol, include_unadjusted, *args):
        seen["include_unadjusted"] = include_unadjusted
        frame = _sample_kline_frame()
        return {"adjusted": frame, "unadj": frame, "adjust_type": adjust}

    monkeypatch.setattr(datasource, "_fetch_kline_sync", fake_kline)

    result = datasource.fetch_kline_simple_sync(
        "SH600000", "2026-06-16", "2026-06-16", "qfq"
    )

    assert seen["include_unadjusted"] is False
    assert result["data"][0]["收盘"] == 10.2




#: akshare.stock_individual_fund_flow 真实返回的 13 列里，下面几个假表没写的那 8 列。
#: 平台层按全部 13 列校验契约，假表得和真表一样齐。
_REST_OF_FUND_FLOW_COLUMNS = {
    "超大单净流入-净额": 0.0, "超大单净流入-净占比": 0.0,
    "大单净流入-净额": 0.0, "大单净流入-净占比": 0.0,
    "中单净流入-净额": 0.0, "中单净流入-净占比": 0.0,
    "小单净流入-净额": 0.0, "小单净流入-净占比": 0.0,
}

def _tencent_kline(code, start_date, end_date, adjust, symbol=None):
    """直接问腾讯这个平台要一段行情，绕开编排层。"""
    return kline_source.provider("tencent").fetch_kline(
        kline_source.KlineRequest(
            code=code, start_date=start_date, end_date=end_date,
            adjust=adjust, symbol=symbol,
        )
    )


def _stub_tencent_provider(monkeypatch, fetch):
    """把腾讯这个平台换成假的。接缝在平台的能力方法上，不在编排层。"""
    monkeypatch.setattr(kline_source.provider("tencent"), "fetch_kline", fetch)


def test_simple_kline_uses_tencent_fallback_after_provider_failure(monkeypatch):
    datasource = CNStockDataSource()

    def provider_failure(*args, **kwargs):
        raise TypeError("unexpected impersonate")

    monkeypatch.setattr(source_module.ef.stock, "get_quote_history", provider_failure)
    _stub_tencent_provider(monkeypatch, lambda request: _sample_kline_frame())

    result = datasource.fetch_kline_simple_sync(
        "SH600000", "2026-06-16", "2026-06-16", "qfq"
    )

    assert result["data"][0]["收盘"] == 10.2


def test_tencent_kline_fallback_normalizes_columns(monkeypatch):
    datasource = CNStockDataSource()
    monkeypatch.setattr(
        tencent_module,
        "_history_frame",
        lambda *args, **kwargs: pd.DataFrame([
            {
                "date": "2026-06-15", "open": 10.0, "close": 10.0,
                "high": 10.2, "low": 9.8, "volume": 1000,
                "amount": 10000.0, "turnover": 0.01,
            },
            {
                "date": "2026-06-16", "open": 10.1, "close": 11.0,
                "high": 11.2, "low": 10.0, "volume": 2000,
                "amount": 21000.0, "turnover": 0.02,
            },
        ]),
    )

    frame = _tencent_kline(
        "600000", "2026-06-15", "2026-06-16", "qfq", "SH600000"
    )

    assert list(frame.columns) == [
        "日期", "开盘", "收盘", "最高", "最低", "成交量", "成交额",
        "振幅", "涨跌幅", "涨跌额", "换手率",
    ]
    assert frame.iloc[1]["涨跌幅"] == pytest.approx(10.0)
    assert frame.iloc[1]["换手率"] == pytest.approx(2.0)


def test_etf_fund_flow_uses_stock_individual_fund_flow(monkeypatch):
    datasource = CNStockDataSource()
    seen = {}

    def fake_stock_individual_fund_flow(stock, market):
        seen["stock"] = stock
        seen["market"] = market
        return pd.DataFrame(
            [
                {
                    "日期": pd.Timestamp("2026-06-16").date(),
                    "收盘价": 2.137,
                    "涨跌幅": 3.59,
                    "主力净流入-净额": 186277584.0,
                    "主力净流入-净占比": 11.80,
                    **_REST_OF_FUND_FLOW_COLUMNS,
                }
            ]
        )

    import akshare as ak

    monkeypatch.setattr(ak, "stock_individual_fund_flow", fake_stock_individual_fund_flow)

    result = datasource._fetch_fund_flow_sync("159326", "SZ159326")

    assert seen == {"stock": "159326", "market": "sz"}
    assert result is not None
    assert result["is_market"] is False
    assert len(result["fund_flow"]) == 1


def test_etf_finance_and_dividend_still_skipped():
    datasource = CNStockDataSource()

    assert datasource._fetch_finance_sync("159326", "SZ159326") is None
    assert datasource._fetch_dividend_sync("159326") is None


def test_core_index_fund_flow_uses_specific_index_flow(monkeypatch):
    datasource = CNStockDataSource()
    seen = {}

    def fake_stock_individual_fund_flow(stock, market):
        seen["stock"] = stock
        seen["market"] = market
        return pd.DataFrame(
            [
                {
                    "日期": pd.Timestamp("2026-06-16").date(),
                    "收盘价": 4102.94,
                    "涨跌幅": 1.72,
                    "主力净流入-净额": 3294404608.0,
                    "主力净流入-净占比": 0.39,
                    "超大单净流入-净额": 3213139968.0,
                    "超大单净流入-净占比": 0.38,
                    "大单净流入-净额": 81264640.0,
                    "大单净流入-净占比": 0.01,
                    "中单净流入-净额": -1892114432.0,
                    "中单净流入-净占比": -0.23,
                    "小单净流入-净额": -1402290176.0,
                    "小单净流入-净占比": -0.17,
                }
            ]
        )

    def fake_stock_market_fund_flow():
        raise AssertionError("stock_market_fund_flow should not be used for SZ399006")

    import akshare as ak

    monkeypatch.setattr(ak, "stock_individual_fund_flow", fake_stock_individual_fund_flow)
    monkeypatch.setattr(ak, "stock_market_fund_flow", fake_stock_market_fund_flow)

    result = datasource._fetch_fund_flow_sync("399006", "SZ399006")

    assert seen == {"stock": "399006", "market": "sz"}
    assert result is not None
    assert result["is_market"] is False

    history = datasource._build_fund_flow_history(
        result["fund_flow"],
        "SZ399006",
        result["is_market"],
    )
    assert history is not None
    assert history["CLOSE"][0] == 4102.94
    assert history["PCT_CHG"][0] == 0.0172
    assert history["A_A"][0] == 3294404608.0


def test_small_index_fund_flow_is_enabled(monkeypatch):
    datasource = CNStockDataSource()
    seen = {}

    def fake_stock_individual_fund_flow(stock, market):
        seen["stock"] = stock
        seen["market"] = market
        return pd.DataFrame(
            [
                {
                    "日期": pd.Timestamp("2026-06-16").date(),
                    "收盘价": 1730.99,
                    "涨跌幅": 3.82,
                    "主力净流入-净额": 2929126656.0,
                    "主力净流入-净占比": 4.76,
                    **_REST_OF_FUND_FLOW_COLUMNS,
                }
            ]
        )

    import akshare as ak

    monkeypatch.setattr(ak, "stock_individual_fund_flow", fake_stock_individual_fund_flow)

    result = datasource._fetch_fund_flow_sync("000688", "SH000688")

    assert seen == {"stock": "000688", "market": "sh"}
    assert result is not None
    assert result["is_market"] is False

    history = datasource._build_fund_flow_history(
        result["fund_flow"],
        "SH000688",
        result["is_market"],
    )
    assert history is not None
    assert history["CLOSE"][0] == 1730.99
    assert history["PCT_CHG"][0] == 0.0382


@pytest.mark.asyncio
async def test_finance_cache_hit_bypasses_executor_and_returns_copy(monkeypatch):
    datasource = CNStockDataSource()
    calls = 0
    source_module._finance_cache.clear()

    async def fake_run_in_executor(func, *args):
        nonlocal calls
        calls += 1
        return {"finance": pd.DataFrame([{"报告期": "2025-12-31", "净利润": "1亿"}])}

    monkeypatch.setattr(source_module, "_run_in_executor", fake_run_in_executor)

    first = await datasource._fetch_finance_cached("600001", "SH600001")
    first["finance"].loc[0, "净利润"] = "已修改"
    second = await datasource._fetch_finance_cached("600001", "SH600001")

    assert calls == 1
    assert second["finance"].loc[0, "净利润"] == "1亿"
    assert first["finance"] is not second["finance"]


@pytest.mark.asyncio
async def test_finance_cold_cache_singleflight(monkeypatch):
    datasource = CNStockDataSource()
    calls = 0
    release = asyncio.Event()
    source_module._finance_cache.clear()

    async def fake_run_in_executor(func, *args):
        nonlocal calls
        calls += 1
        await release.wait()
        return {"finance": pd.DataFrame([{"净利润": "1亿"}])}

    monkeypatch.setattr(source_module, "_run_in_executor", fake_run_in_executor)

    first = asyncio.create_task(datasource._fetch_finance_cached("600002", "SH600002"))
    second = asyncio.create_task(datasource._fetch_finance_cached("600002", "SH600002"))
    await asyncio.sleep(0)
    release.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert calls == 1
    assert first_result["finance"].equals(second_result["finance"])
    assert first_result["finance"] is not second_result["finance"]


@pytest.mark.asyncio
async def test_finance_background_fetch_populates_cache_after_caller_cancellation(monkeypatch):
    datasource = CNStockDataSource()
    release = asyncio.Event()
    source_module._finance_cache.clear()

    async def fake_run_in_executor(func, *args):
        await release.wait()
        return {"finance": pd.DataFrame([{"净利润": "1亿"}])}

    monkeypatch.setattr(source_module, "_run_in_executor", fake_run_in_executor)

    caller = asyncio.create_task(
        datasource._fetch_finance_cached("600004", "SH600004")
    )
    await asyncio.sleep(0)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert source_module._finance_cache["SH600004"][1]["finance"].empty is False


@pytest.mark.asyncio
async def test_finance_cache_separates_markets_for_same_code(monkeypatch):
    datasource = CNStockDataSource()
    calls = []
    source_module._finance_cache.clear()

    async def fake_run_in_executor(func, code, symbol):
        calls.append(symbol)
        return {"finance": pd.DataFrame([{"市场": symbol[:2]}])}

    monkeypatch.setattr(source_module, "_run_in_executor", fake_run_in_executor)

    sh_result = await datasource._fetch_finance_cached("000001", "SH000001")
    sz_result = await datasource._fetch_finance_cached("000001", "SZ000001")

    assert calls == ["SH000001", "SZ000001"]
    assert sh_result["finance"].loc[0, "市场"] == "SH"
    assert sz_result["finance"].loc[0, "市场"] == "SZ"


@pytest.mark.asyncio
async def test_finance_cache_expiry_refetches(monkeypatch):
    datasource = CNStockDataSource()
    calls = 0
    source_module._finance_cache.clear()
    monkeypatch.setattr(source_module, "FINANCE_CACHE_TTL_SECONDS", 21600)
    source_module._finance_cache["SH600001"] = (
        100.0,
        {"finance": pd.DataFrame([{"净利润": "旧值"}])},
    )

    async def fake_run_in_executor(func, *args):
        nonlocal calls
        calls += 1
        return {"finance": pd.DataFrame([{"净利润": "新值"}])}

    monkeypatch.setattr(source_module.time, "monotonic", lambda: 100.0 + 21601)
    monkeypatch.setattr(source_module, "_run_in_executor", fake_run_in_executor)

    result = await datasource._fetch_finance_cached("600001", "SH600001")

    assert calls == 1
    assert result["finance"].loc[0, "净利润"] == "新值"


@pytest.mark.asyncio
@pytest.mark.parametrize("upstream_result", [None, {"finance": pd.DataFrame()}])
async def test_finance_cache_does_not_store_failed_or_empty_results(monkeypatch, upstream_result):
    datasource = CNStockDataSource()
    source_module._finance_cache.clear()

    async def fake_run_in_executor(func, *args):
        return upstream_result

    monkeypatch.setattr(source_module, "_run_in_executor", fake_run_in_executor)

    await datasource._fetch_finance_cached("600001", "SH600001")

    assert "SH600001" not in source_module._finance_cache


@pytest.mark.asyncio
async def test_finance_cache_prunes_expired_and_oldest_entries(monkeypatch):
    datasource = CNStockDataSource()
    source_module._finance_cache.clear()
    monkeypatch.setattr(source_module, "FINANCE_CACHE_TTL_SECONDS", 21600)
    monkeypatch.setattr(source_module, "FINANCE_CACHE_MAX_ENTRIES", 2)
    monkeypatch.setattr(source_module.time, "monotonic", lambda: 30000.0)
    source_module._finance_cache.update(
        {
            "expired": (1.0, {"finance": pd.DataFrame([{"值": 1}])}),
            "older": (29000.0, {"finance": pd.DataFrame([{"值": 2}])}),
            "newer": (29500.0, {"finance": pd.DataFrame([{"值": 3}])}),
        }
    )

    async def fake_run_in_executor(func, *args):
        return {"finance": pd.DataFrame([{"值": 4}])}

    monkeypatch.setattr(source_module, "_run_in_executor", fake_run_in_executor)

    await datasource._fetch_finance_cached("fresh", "SH600003")

    assert set(source_module._finance_cache) == {"newer", "SH600003"}


# --- 腾讯 fallback 的成交量单位 ---------------------------------------------


def _tencent_frame(volume, amount=841972900.0, close=9.27, rows=3):
    """构造归一化前的腾讯行情帧；默认取 sh600000 2026-09-03 的实测数值。"""
    import pandas as pd

    return pd.DataFrame(
        {
            "日期": pd.date_range("2026-09-01", periods=rows).date,
            "开盘": [close] * rows,
            "收盘": [close] * rows,
            "最高": [close] * rows,
            "最低": [close] * rows,
            "成交量": [volume] * rows,
            "成交额": [amount] * rows,
        }
    )


def test_tencent_volume_in_shares_is_converted_to_lots():
    """sh600000 实测：volume 89,817,200 与 成交额/收盘价 同量级，即单位是股。"""
    frame = source_module._normalize_volume_to_lots(
        _tencent_frame(89817200.0), "600000"
    )

    assert frame["成交量"].iloc[0] == pytest.approx(898172.0)


def test_tencent_volume_already_in_lots_is_left_alone():
    """sz000333 实测：volume 148,596 约为 成交额/收盘价 的百分之一，已是手。"""
    frame = source_module._normalize_volume_to_lots(
        _tencent_frame(148596.0, amount=1302253100.0, close=87.25), "000333"
    )

    assert frame["成交量"].iloc[0] == pytest.approx(148596.0)


def test_tencent_volume_decision_survives_close_vwap_gap():
    """用收盘价代替 VWAP 的误差远小于 100 倍的判定间隔。"""
    for close_bias in (0.9, 1.1):
        frame = source_module._normalize_volume_to_lots(
            _tencent_frame(89817200.0, close=9.27 * close_bias), "600000"
        )
        assert frame["成交量"].iloc[0] == pytest.approx(898172.0)


def test_tencent_volume_ignores_rows_without_turnover():
    """停牌行的成交额为 0，不能参与判定。"""
    import pandas as pd

    frame = _tencent_frame(89817200.0, rows=4)
    frame.loc[0, ["成交量", "成交额"]] = 0.0
    frame.loc[1, "成交额"] = 0.0

    result = source_module._normalize_volume_to_lots(frame, "600000")

    assert result["成交量"].iloc[2] == pytest.approx(898172.0)
    assert result["成交量"].iloc[0] == pytest.approx(0.0)


def test_tencent_volume_untouched_when_nothing_traded():
    frame = _tencent_frame(0.0, amount=0.0)

    result = source_module._normalize_volume_to_lots(frame, "600000")

    assert result["成交量"].tolist() == [0.0, 0.0, 0.0]


def test_tencent_volume_logs_an_unexpected_magnitude(caplog):
    """量级既不像股也不像手时要留下痕迹，而不是静默猜一个。"""
    import logging

    caplog.set_level(logging.WARNING, logger="finmcp")
    source_module._normalize_volume_to_lots(_tencent_frame(89817200.0 / 8), "600000")

    assert "成交量量级异常" in caplog.text


def test_forward_adjusted_close_biases_the_ratio_but_not_the_verdict():
    """前复权把收盘缩放了、成交额没有，ratio 会被整体压低。

    SH512480 实测：ratio(qfq)=0.5007 而 ratio(none)=0.9999，正好是它那次 1:2
    拆分的 2 倍。两簇相距 71 倍，压低 2 倍仍不改判。
    """
    for scale in (1.0, 0.5, 0.2):
        frame = _tencent_frame(89817200.0, close=9.27 * scale)
        result = source_module._normalize_volume_to_lots(frame, "600000")
        assert result["成交量"].iloc[0] == pytest.approx(898172.0)


def test_a_ratio_pushed_across_the_boundary_cannot_be_silent(caplog):
    """压低到 10 倍以上会改判成"手"，但一定会打 WARNING，不会静默错到 100 倍。"""
    import logging

    caplog.set_level(logging.WARNING, logger="finmcp")
    # 收盘被压到 1/20，ratio 从 ~1 掉到 ~0.05，越过 0.1 判成"手"
    frame = _tencent_frame(89817200.0, close=9.27 / 20)
    result = source_module._normalize_volume_to_lots(frame, "600000")

    assert result["成交量"].iloc[0] == pytest.approx(89817200.0)  # 改判成手，不再除 100
    assert "成交量量级异常" in caplog.text                        # 但留下了痕迹


# --- 指数的成交量单位 -------------------------------------------------------
# 指数的"收盘"是点位不是股价，成交额/点位 算不出股数，所以个股那条推断在这里
# 完全失效。下面几个标的的数值都是 2026-09-03 腾讯接口的实测值。

INDEX_SAMPLES = {
    # 代码: (点位, 成交量列, 成交额, 按手换算出的成分股均价)
    "sh000001": (3942.09, 496990189.0, 8.198824e11, 16.50),
    "sz399001": (13625.12, 585378201.0, 9.390340e11, 16.04),
    "sz399006": (3312.54, 161532447.0, 4.306778e11, 26.66),
    "sh000688": (1611.17, 6044152.0, 5.663536e10, 93.70),
}


@pytest.mark.parametrize("prefixed", sorted(INDEX_SAMPLES))
def test_index_volume_is_left_in_lots(prefixed):
    """指数成交量原样保留。

    走个股那条推断的话，这四个标的的 ratio 分别是 8.09、2.68、1.18、0.19——
    全都大于 0.1，于是全被判成"股"再除以 100，指数成交量小两个数量级。
    """
    close, volume, amount, _ = INDEX_SAMPLES[prefixed]
    frame = _tencent_frame(volume, amount=amount, close=close)

    result = source_module._normalize_volume_to_lots(
        frame, prefixed[2:], is_index=True
    )

    assert result["成交量"].iloc[0] == pytest.approx(volume)


@pytest.mark.parametrize("prefixed", sorted(INDEX_SAMPLES))
def test_index_volume_is_quiet_when_the_implied_price_is_plausible(prefixed, caplog):
    """按手换算出的成分股均价说得通时不该告警。"""
    import logging

    close, volume, amount, avg_price = INDEX_SAMPLES[prefixed]
    assert 1.0 <= avg_price <= 1000.0

    caplog.set_level(logging.WARNING, logger="finmcp")
    source_module._normalize_volume_to_lots(
        _tencent_frame(volume, amount=amount, close=close),
        prefixed[2:],
        is_index=True,
    )

    assert caplog.text == ""


def test_index_volume_warns_when_the_implied_price_is_absurd(caplog):
    """腾讯哪天把指数成交量改成股，均价会变成 1650 元，这条要叫出来。"""
    import logging

    close, volume, amount, _ = INDEX_SAMPLES["sh000001"]
    caplog.set_level(logging.WARNING, logger="finmcp")
    source_module._normalize_volume_to_lots(
        _tencent_frame(volume / 100, amount=amount, close=close),
        "000001",
        is_index=True,
    )

    assert "指数成交量" in caplog.text


@pytest.mark.parametrize(
    "prefixed,expected",
    [
        ("sh000001", True),   # 上证指数
        ("sh000688", True),   # 科创 50
        ("sz399001", True),   # 深证成指
        ("bj899050", True),   # 北证 50
        ("sz000001", False),  # 平安银行，与上证指数同码不同市场
        ("sz000333", False),  # 美的集团
        ("sh600000", False),  # 浦发银行
        ("sh603986", False),  # 兆易创新
        ("sz300408", False),  # 三环集团
        ("sh510300", False),  # 沪深 300 ETF
        ("sz159915", False),  # 创业板 ETF
        ("", False),
    ],
)
def test_index_code_detection(prefixed, expected):
    assert source_module._is_index_code(prefixed) is expected


# --- 腾讯 fallback 的派生列 -------------------------------------------------


def _fake_tx_frame():
    """腾讯接口的原始列名，含请求区间之前的一行。"""
    import pandas as pd

    return pd.DataFrame(
        {
            "date": [
                datetime.date(2026, 8, 31),
                datetime.date(2026, 9, 1),
                datetime.date(2026, 9, 2),
            ],
            "open": [10.0, 10.2, 10.6],
            "close": [10.0, 10.5, 11.0],
            "high": [10.1, 10.6, 11.2],
            "low": [9.9, 10.1, 10.5],
            "volume": [1000.0, 1000.0, 1000.0],
            "amount": [1000000.0, 1050000.0, 1100000.0],
            "turnover": [0.01, 0.01, 0.01],
        }
    )


def _patch_tx(monkeypatch, frame=None, seen=None):
    """腾讯平台自己发请求了，接缝在它的 _history_frame（和 AkShare 同一套入参写法）。"""

    def fake_tx(symbol, start_date, end_date, adjust="", **kwargs):
        if seen is not None:
            seen["start_date"] = start_date
            seen["end_date"] = end_date
        source = (_fake_tx_frame() if frame is None else frame).copy()
        # 与真实接口一致地按区间裁剪，否则测不出"加宽取数"这一步
        lower = datetime.datetime.strptime(start_date, "%Y%m%d").date()
        upper = datetime.datetime.strptime(end_date, "%Y%m%d").date()
        return source[(source["date"] >= lower) & (source["date"] <= upper)]

    monkeypatch.setattr(tencent_module, "_history_frame", fake_tx)


def test_tencent_fallback_widens_the_fetch_window(monkeypatch):
    """首行的前收盘价必须来自请求区间之前的交易日。"""
    seen = {}
    _patch_tx(monkeypatch, seen=seen)

    _tencent_kline(
        "600000", "2026-09-01", "2026-09-02", "qfq", "SH600000"
    )

    assert seen["start_date"] == "20260812"
    assert seen["end_date"] == "20260902"


def test_tencent_fallback_derives_first_row_from_the_prior_close(monkeypatch):
    _patch_tx(monkeypatch)

    frame = _tencent_kline(
        "600000", "2026-09-01", "2026-09-02", "qfq", "SH600000"
    )

    # 前置行被裁掉，但它的收盘价参与了首行的派生计算。
    assert frame["日期"].tolist() == [datetime.date(2026, 9, 1), datetime.date(2026, 9, 2)]
    assert frame["涨跌额"].iloc[0] == pytest.approx(0.5)
    assert frame["涨跌幅"].iloc[0] == pytest.approx(5.0)
    assert frame["振幅"].iloc[0] == pytest.approx(5.0)


def test_tencent_fallback_single_day_is_not_zeroed(monkeypatch):
    """kline_daily 只请求一天，修复前这三列恒为 0。"""
    _patch_tx(monkeypatch)

    frame = _tencent_kline(
        "600000", "2026-09-02", "2026-09-02", "qfq", "SH600000"
    )

    assert len(frame) == 1
    assert frame["涨跌额"].iloc[0] == pytest.approx(0.5)
    assert frame["涨跌幅"].iloc[0] == pytest.approx(4.7619, abs=1e-4)


def test_tencent_fallback_returns_none_when_window_has_no_rows(monkeypatch):
    _patch_tx(monkeypatch)

    assert (
        _tencent_kline(
            "600000", "2026-09-10", "2026-09-11", "qfq", "SH600000"
        )
        is None
    )


# --- 东财取数熔断 -----------------------------------------------------------


@pytest.fixture
def kline_breaker():
    breaker = source_module._KLINE_BREAKER
    breaker.reset()
    yield breaker
    breaker.reset()


def _failing_eastmoney(monkeypatch, calls):
    """让东财那一级必然失败，并记录被调用次数。"""

    def boom(*args, **kwargs):
        calls.append("eastmoney")
        raise RuntimeError("push2his refused")

    monkeypatch.setattr(source_module.ef.stock, "get_quote_history", boom)


def test_breaker_opens_after_threshold_and_skips_eastmoney(monkeypatch, kline_breaker):
    calls = []
    _failing_eastmoney(monkeypatch, calls)
    _stub_tencent_provider(monkeypatch, lambda request: _sample_kline_frame())
    datasource = CNStockDataSource()

    for _ in range(kline_breaker.threshold):
        assert datasource._fetch_kline_sync(
            "600000", "2026-09-01", "2026-09-03", "qfq", "SH600000", False
        ) is not None
    assert len(calls) == kline_breaker.threshold
    assert kline_breaker.is_open is True

    # 熔断后不再触碰东财，但仍然返回腾讯数据
    for _ in range(5):
        assert datasource._fetch_kline_sync(
            "600000", "2026-09-01", "2026-09-03", "qfq", "SH600000", False
        ) is not None
    assert len(calls) == kline_breaker.threshold


def test_breaker_stays_closed_below_threshold(monkeypatch, kline_breaker):
    calls = []
    _failing_eastmoney(monkeypatch, calls)
    _stub_tencent_provider(monkeypatch, lambda request: _sample_kline_frame())
    datasource = CNStockDataSource()

    for _ in range(kline_breaker.threshold - 1):
        datasource._fetch_kline_sync(
            "600000", "2026-09-01", "2026-09-03", "qfq", "SH600000", False
        )

    assert kline_breaker.is_open is False
    assert len(calls) == kline_breaker.threshold - 1


def test_a_success_clears_the_failure_streak(monkeypatch, kline_breaker):
    """零散失败不该累积成熔断——历史基线本来就有约 1.5% 的失败率。"""
    outcomes = ["fail"] * (kline_breaker.threshold - 1) + ["ok"] + ["fail"] * (
        kline_breaker.threshold - 1
    )

    def flaky(*args, **kwargs):
        if outcomes.pop(0) == "fail":
            raise RuntimeError("transient")
        return _sample_kline_frame()

    monkeypatch.setattr(source_module.ef.stock, "get_quote_history", flaky)
    _stub_tencent_provider(monkeypatch, lambda request: _sample_kline_frame())
    datasource = CNStockDataSource()

    while outcomes:
        datasource._fetch_kline_sync(
            "600000", "2026-09-01", "2026-09-03", "qfq", "SH600000", False
        )

    assert kline_breaker.is_open is False


def test_half_open_probe_closes_the_breaker_on_recovery(monkeypatch, kline_breaker):
    calls = []
    state = {"healthy": False}

    def provider(*args, **kwargs):
        calls.append("eastmoney")
        if not state["healthy"]:
            raise RuntimeError("push2his refused")
        return _sample_kline_frame()

    monkeypatch.setattr(source_module.ef.stock, "get_quote_history", provider)
    _stub_tencent_provider(monkeypatch, lambda request: _sample_kline_frame())
    datasource = CNStockDataSource()
    fetch = lambda: datasource._fetch_kline_sync(
        "600000", "2026-09-01", "2026-09-03", "qfq", "SH600000", False
    )

    for _ in range(kline_breaker.threshold):
        fetch()
    assert kline_breaker.is_open is True
    opened_calls = len(calls)

    # 冷却未到：所有请求都跳过东财
    fetch()
    assert len(calls) == opened_calls

    # 冷却到期：只放行一个探测请求
    kline_breaker._open_until = time.monotonic() - 0.001
    state["healthy"] = True
    fetch()
    assert len(calls) == opened_calls + 1
    assert kline_breaker.is_open is False

    # 已恢复：后续请求正常走东财
    fetch()
    assert len(calls) == opened_calls + 2


def test_failed_probe_buys_another_cooldown(monkeypatch, kline_breaker):
    calls = []
    _failing_eastmoney(monkeypatch, calls)
    _stub_tencent_provider(monkeypatch, lambda request: _sample_kline_frame())
    datasource = CNStockDataSource()
    fetch = lambda: datasource._fetch_kline_sync(
        "600000", "2026-09-01", "2026-09-03", "qfq", "SH600000", False
    )

    for _ in range(kline_breaker.threshold):
        fetch()
    kline_breaker._open_until = time.monotonic() - 0.001

    fetch()  # 探测，仍然失败
    assert len(calls) == kline_breaker.threshold + 1
    assert kline_breaker.is_open is True

    fetch()  # 新的冷却期内不再探测
    assert len(calls) == kline_breaker.threshold + 1


def test_breaker_can_be_disabled(monkeypatch, kline_breaker):
    calls = []
    _failing_eastmoney(monkeypatch, calls)
    _stub_tencent_provider(monkeypatch, lambda request: _sample_kline_frame())
    from finmcp.datasource import breaker as breaker_module

    # 开关由 breaker 模块自己读；抽出去之后要 patch 那边，不是 cn_stock_source 的转发名
    monkeypatch.setattr(breaker_module, "SOURCE_BREAKER_ENABLED", False)
    datasource = CNStockDataSource()

    for _ in range(kline_breaker.threshold + 3):
        datasource._fetch_kline_sync(
            "600000", "2026-09-01", "2026-09-03", "qfq", "SH600000", False
        )

    assert kline_breaker.is_open is False
    assert len(calls) == kline_breaker.threshold + 3


def test_skipped_fetch_returns_the_same_shape(monkeypatch, kline_breaker):
    """跳过东财后的返回结构必须和正常路径一致。"""
    _stub_tencent_provider(monkeypatch, lambda request: _sample_kline_frame())
    datasource = CNStockDataSource()
    kline_breaker._open_until = time.monotonic() + 60

    result = datasource._fetch_kline_sync(
        "600000", "2026-09-01", "2026-09-03", "qfq", "SH600000", True
    )

    assert set(result) == {"adjusted", "unadj", "adjust_type"}
    assert result["adjust_type"] == "qfq"
    assert not result["adjusted"].empty


def test_breaker_does_not_touch_fund_flow_or_finance(monkeypatch, kline_breaker):
    """熔断只覆盖 K 线；资金流和财务没有等价兜底，不能被跳过。"""
    kline_breaker._open_until = time.monotonic() + 60
    seen = []
    monkeypatch.setattr(
        source_module.CNStockDataSource,
        "_fetch_fund_flow_sync",
        lambda self, code, symbol=None: seen.append("fund_flow"),
    )
    monkeypatch.setattr(
        source_module.CNStockDataSource,
        "_fetch_finance_sync",
        lambda self, code, symbol=None: seen.append("finance"),
    )
    datasource = CNStockDataSource()

    datasource._fetch_fund_flow_sync("600000", "SH600000")
    datasource._fetch_finance_sync("600000", "SH600000")

    assert seen == ["fund_flow", "finance"]


# --- 新浪第三级兜底 ---------------------------------------------------------


def _sina_frame():
    """新浪 stock_zh_a_daily 的原始列名与口径：volume 为股，turnover 为小数。"""
    return pd.DataFrame(
        {
            "date": pd.date_range("2026-08-31", periods=3).date,
            "open": [102.0, 102.5, 102.49],
            "high": [103.0, 103.2, 103.59],
            "low": [99.0, 99.5, 99.5],
            "close": [102.0, 102.4, 102.29],
            "volume": [2000000.0, 2500000.0, 2538601.0],
            "amount": [204000000.0, 256000000.0, 258183863.0],
            "outstanding_share": [139394050.0] * 3,
            "turnover": [0.0143, 0.0179, 0.0182],
        }
    )


def test_sina_fallback_serves_symbols_tencent_rejects(monkeypatch):
    """腾讯对多数北交所代码抛 KeyError，新浪能取到，缺了这一级就会返回"未找到"。"""
    import akshare

    monkeypatch.setattr(
        tencent_module, "_history_frame", lambda *a, **k: (_ for _ in ()).throw(KeyError("day"))
    )
    monkeypatch.setattr(akshare, "stock_zh_a_daily", lambda **k: _sina_frame())

    status = {}
    frame = CNStockDataSource()._fetch_fallback_kline_sync(
        "920438", "2026-09-01", "2026-09-03", "qfq", "BJ920438", status
    )

    assert frame is not None and not frame.empty
    assert status.get("unsupported") is None
    assert list(frame.columns) == source_module.FALLBACK_FRAME_COLUMNS


def test_sina_volume_is_normalised_to_lots(monkeypatch):
    import akshare

    monkeypatch.setattr(
        tencent_module, "_history_frame", lambda *a, **k: (_ for _ in ()).throw(KeyError("day"))
    )
    monkeypatch.setattr(akshare, "stock_zh_a_daily", lambda **k: _sina_frame())

    # 假数据的最后一行是 2026-09-02
    frame = CNStockDataSource()._fetch_fallback_kline_sync(
        "920438", "2026-09-02", "2026-09-02", "qfq", "BJ920438"
    )

    # 258,183,863 / 102.29 ≈ 2,524,038 股，说明原始列是股 → 应换成手
    assert frame["成交量"].iloc[-1] == pytest.approx(25386.01)
    assert frame["换手率"].iloc[-1] == pytest.approx(1.82, abs=0.01)


def test_unsupported_only_when_every_fallback_rejects(monkeypatch):
    import akshare

    monkeypatch.setattr(
        tencent_module, "_history_frame", lambda *a, **k: (_ for _ in ()).throw(IndexError("oob"))
    )
    monkeypatch.setattr(
        akshare, "stock_zh_a_daily", lambda **k: (_ for _ in ()).throw(KeyError("date"))
    )

    status = {}
    assert CNStockDataSource()._fetch_fallback_kline_sync(
        "113707", "2026-09-01", "2026-09-03", "qfq", "SZ113707", status
    ) is None
    assert status["unsupported"] is True


def test_empty_window_is_not_reported_as_unsupported(monkeypatch):
    """两个源都能服务这个标的、只是区间内没有交易，不能说成"不支持"。"""
    import akshare

    empty = pd.DataFrame()
    monkeypatch.setattr(tencent_module, "_history_frame", lambda *a, **k: empty)
    monkeypatch.setattr(akshare, "stock_zh_a_daily", lambda **k: empty)

    status = {}
    assert CNStockDataSource()._fetch_fallback_kline_sync(
        "600000", "2026-09-01", "2026-09-03", "qfq", "SH600000", status
    ) is None
    assert status.get("unsupported") is None


def test_simple_kline_reports_unsupported_distinctly(monkeypatch):
    import akshare

    monkeypatch.setattr(source_module.ef.stock, "get_quote_history", lambda *a, **k: None)
    monkeypatch.setattr(akshare, "stock_zh_a_hist", lambda **k: pd.DataFrame())
    monkeypatch.setattr(
        tencent_module, "_history_frame", lambda *a, **k: (_ for _ in ()).throw(KeyError("day"))
    )
    monkeypatch.setattr(
        akshare, "stock_zh_a_daily", lambda **k: (_ for _ in ()).throw(KeyError("date"))
    )

    result = CNStockDataSource().fetch_kline_simple_sync(
        "BJ920438", "2026-09-01", "2026-09-03", "qfq"
    )

    assert result is not None
    assert result["unsupported"] is True
    assert result["data"] == []


def test_simple_kline_returns_none_for_a_quiet_window(monkeypatch):
    import akshare

    monkeypatch.setattr(source_module.ef.stock, "get_quote_history", lambda *a, **k: None)
    monkeypatch.setattr(akshare, "stock_zh_a_hist", lambda **k: pd.DataFrame())
    monkeypatch.setattr(tencent_module, "_history_frame", lambda *a, **k: pd.DataFrame())
    monkeypatch.setattr(akshare, "stock_zh_a_daily", lambda **k: pd.DataFrame())

    assert CNStockDataSource().fetch_kline_simple_sync(
        "SH600000", "2026-09-01", "2026-09-03", "qfq"
    ) is None


# --- 资金流向页面兜底 --------------------------------------------------------


def _page_fallback_datasource(monkeypatch, fund_flow_result, *, end_date="2026-06-16"):
    """装好一个除资金流向外都成功的数据源。"""
    datasource = CNStockDataSource()

    def fake_kline(code, start_date, end_date, adjust, symbol, include_unadjusted, *args):
        frame = _sample_kline_frame()
        return {"adjusted": frame, "unadj": frame, "adjust_type": adjust}

    monkeypatch.setattr(datasource, "_fetch_kline_sync", fake_kline)
    monkeypatch.setattr(datasource, "_fetch_finance_sync", lambda code, symbol: None)
    monkeypatch.setattr(
        datasource,
        "_fetch_realtime_sync",
        lambda code, symbol: {"info": {"股票简称": "三环集团", "最新价": 110.91}},
    )
    monkeypatch.setattr(
        datasource, "_fetch_fund_flow_sync", lambda code, symbol, *args: fund_flow_result
    )
    return datasource


def _captured_page():
    from pathlib import Path

    from finmcp.datasource.fund_flow_page import parse_fund_flow_page

    fixture = Path(__file__).parent / "fixtures" / "eastmoney_zjlx_300408.html"
    return parse_fund_flow_page(fixture.read_text(encoding="utf-8"))


@pytest.mark.asyncio
async def test_page_for_another_security_is_rejected_and_gateway_fallback_continues(monkeypatch):
    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow"), end_date="2026-09-03"
    )
    from finmcp.datasource import realtime_ff
    from finmcp.datasource.fund_flow_page import parse_fund_flow_page

    from pathlib import Path
    html = (Path(__file__).parent / "fixtures" / "eastmoney_zjlx_300408.html").read_text(encoding="utf-8")
    wrong = parse_fund_flow_page(html)
    assert wrong.code == "300408"
    attempts = []

    async def wrong_page(symbol):
        attempts.append("page")
        return wrong

    monkeypatch.setattr(realtime_ff, "fetch_history_page", wrong_page)
    monkeypatch.setattr(realtime_ff, "fetch_today_page", wrong_page)
    monkeypatch.setenv("FUND_FLOW_PROVIDERS", "fund_flow_page,eastmoney_gateway")

    def gateway(code, symbol, need=None, order=None):
        if order == ("eastmoney_gateway",):
            attempts.append("gateway")
            return {"fund_flow": _fund_flow_frame_of(4), "complete": True,
                    "provider": "eastmoney_gateway"}
        return source_module._fetch_failure("fund_flow")

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", gateway)
    result = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2026-06-13", "2026-09-03",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=4),
    )
    assert attempts == ["page", "gateway"]
    assert result.fund_flow_history["DATE"] is not None


def test_frame_last_date_skips_null_rows_and_future_dates(monkeypatch):
    import pandas as pd

    monkeypatch.setattr(
        "finmcp.market_session.now_shanghai",
        lambda: datetime.datetime(2026, 6, 16, 12, 0, tzinfo=datetime.timezone.utc),
    )
    frame = pd.DataFrame({"日期": ["2026-06-15", None, "2026-06-17"]})

    assert source_module._frame_last_date(frame) == datetime.date(2026, 6, 15)


def test_fund_flow_supply_ignores_future_rows_without_a_pinned_date(monkeypatch):
    from finmcp.datasource import fund_flow_source

    monkeypatch.setattr(
        "finmcp.market_session.now_shanghai",
        lambda: datetime.datetime(2026, 6, 16, 12, 0, tzinfo=datetime.timezone.utc),
    )
    dates = [fund_flow_source.date_to_ns(day) for day in
             ("2026-06-15", "2026-06-16", "2026-06-17")]
    supply = fund_flow_source.fund_flow_supply(dates, dates[:2], 2)

    assert supply.indices == (1, 0)


def test_fund_flow_supply_ignores_rows_after_the_query_date():
    from finmcp.datasource import fund_flow_source

    future = fund_flow_source.date_to_ns("2026-06-17")
    query = fund_flow_source.date_to_ns("2026-06-16")
    supply = fund_flow_source.fund_flow_supply(
        [fund_flow_source.date_to_ns(day) for day in
         ("2026-06-15", "2026-06-16", "2026-06-17")],
        [fund_flow_source.date_to_ns(day) for day in ("2026-06-15", "2026-06-16")],
        2,
        query,
    )
    assert supply.rows == 2
    assert future not in supply.indices


@pytest.mark.asyncio
async def test_page_fallback_is_not_used_while_the_api_works(monkeypatch):
    """主源正常时一次页面都不该加载——兜底不能变成常态开销。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(
        monkeypatch, {"fund_flow": pd.DataFrame(_captured_page().history_records())}
    )

    async def unexpected(symbol):
        raise AssertionError(f"主源可用时不应加载页面: {symbol}")

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", unexpected)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", unexpected)

    result = await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")

    assert result.fetch_failures == []
    assert result.fund_flow_history is not None


@pytest.mark.asyncio
async def test_page_fallback_supplies_history_and_clears_the_failure(monkeypatch):
    """兜底成功后不能再留失败标记，否则报告整体不进缓存。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )
    page = _captured_page()
    loaded = []

    async def fake_page(symbol, today_date=None, **kwargs):
        loaded.append(symbol)
        return page

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", fake_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", fake_page)

    result = await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")

    assert loaded == ["SZ300408"]
    assert result.fetch_failures == []
    assert len(result.fund_flow_history["DATE"]) == 121
    # 今日数值取历史表最后一行，与主源同一条路径。
    assert result.fund_main_amount[-1] == pytest.approx(1.59e8)
    assert result.fund_main_ratio[-1] == pytest.approx(0.0337)
    assert result.is_market is False


# --- HTTP 层只拿到 delay 的当日一行（complete=False）时 ---------------------------


def _partial_fund_flow_result():
    """eastmoney_delay 给的那一行：push2delay 2026-09-06 对 0.399006 的原样返回。"""
    from finmcp.datasource.platforms import eastmoney

    frame = eastmoney._fund_flow_frame([
        "2026-09-04,-7200599040.0,8721076224.0,-1520476160.0,-3684253696.0,-3516345344.0,"
        "-1.43,1.73,-0.30,-0.73,-0.70,3286.55,-0.78,0.00,0.00"
    ])
    return {"fund_flow": frame, "is_market": False, "complete": False}


@pytest.mark.asyncio
async def test_partial_fund_flow_still_goes_to_the_page_and_takes_its_history(monkeypatch):
    """delay 只有一行，有页面的标的仍去页面把 120 行补回来。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(monkeypatch, _partial_fund_flow_result())
    page = _captured_page()
    loaded = []

    async def fake_page(symbol, today_date=None, **kwargs):
        loaded.append(symbol)
        return page

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", fake_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", fake_page)

    result = await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")

    assert loaded == ["SZ300408"]
    # 并集合并：页面 121 行（止于 09-03）+ delay 的 09-04 那一行，两边都留住。
    assert len(result.fund_flow_history["DATE"]) == 122
    assert result.fetch_failures == []           # 页面补齐了，报告可以进缓存


@pytest.mark.asyncio
async def test_partial_fund_flow_survives_a_failed_page_but_blocks_the_cache(monkeypatch):
    """页面没补上：当日那一行留着（有比没有强），但报告不能进跨请求缓存。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(monkeypatch, _partial_fund_flow_result())

    async def failing_page(symbol, today_date=None, **kwargs):
        raise RuntimeError("风控滑块")

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", failing_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", failing_page)

    result = await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")

    assert len(result.fund_flow_history["DATE"]) == 1
    assert result.fund_main_amount[-1] == pytest.approx(-7200599040.0)
    assert result.fetch_failures == ["fund_flow:partial"]


@pytest.mark.asyncio
async def test_partial_fund_flow_for_a_symbol_without_a_page_skips_the_browser(monkeypatch):
    """科创 50 没有资金流向页面：不开浏览器，直接用 delay 那一行，同样不进缓存。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(monkeypatch, _partial_fund_flow_result())
    loaded = []

    async def fake_page(symbol, today_date=None, **kwargs):
        loaded.append(symbol)
        return _captured_page()

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", fake_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", fake_page)

    result = await datasource.fetch_stock_data("SH000688", "2024-01-01", "2026-09-03")

    assert loaded == []
    assert len(result.fund_flow_history["DATE"]) == 1
    assert result.fetch_failures == ["fund_flow:partial"]


@pytest.mark.asyncio
async def test_a_complete_fund_flow_never_pays_for_a_page(monkeypatch):
    """主源给的全份——哪怕只有几行——不再去页面，行为和迁移前一样。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    complete = dict(_partial_fund_flow_result(), complete=True)
    datasource = _page_fallback_datasource(monkeypatch, complete)
    loaded = []

    async def fake_page(symbol, today_date=None, **kwargs):
        loaded.append(symbol)
        return _captured_page()

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", fake_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", fake_page)

    result = await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")

    assert loaded == []
    assert result.fetch_failures == []


@pytest.mark.asyncio
async def test_page_fallback_is_skipped_when_the_browser_tier_is_full(monkeypatch):
    """没有空位就直接放弃：排队会把"缺一段"换成"整体变慢"。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )

    exhausted = asyncio.Semaphore(1)
    await exhausted.acquire()
    monkeypatch.setattr(source_module, "_get_fund_flow_page_slots", lambda: exhausted)
    monkeypatch.setattr(source_module, "FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS", 0.01)

    async def unexpected(symbol):
        raise AssertionError("没有空位时不应加载页面")

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", unexpected)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", unexpected)

    result = await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")

    assert result.fetch_failures == ["fund_flow"]


@pytest.mark.asyncio
async def test_page_fallback_can_be_disabled(monkeypatch):
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )
    monkeypatch.setattr(source_module, "FUND_FLOW_PAGE_ENABLED", False)

    async def unexpected(symbol):
        raise AssertionError("开关关闭时不应加载页面")

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", unexpected)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", unexpected)

    result = await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")

    assert result.fetch_failures == ["fund_flow"]


@pytest.mark.asyncio
async def test_page_fallback_survives_a_page_error(monkeypatch):
    """页面加载失败要退回今天的行为，不能把异常抛给调用方。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )

    async def failing(symbol):
        raise TimeoutError("Timeout 25000ms exceeded")

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", failing)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", failing)

    result = await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")

    assert result.fetch_failures == ["fund_flow"]
    assert result.fund_flow_history is None


@pytest.mark.asyncio
async def test_page_fallback_releases_its_slot_after_a_failure(monkeypatch):
    """失败也要归还名额，否则一次超时就永久关掉了兜底。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(source_module, "_get_fund_flow_page_slots", lambda: slots)

    async def failing(symbol):
        raise TimeoutError("boom")

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", failing)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", failing)

    await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")

    assert not slots.locked()


@pytest.mark.asyncio
async def test_page_fallback_ignores_an_empty_history(monkeypatch):
    from finmcp.datasource import realtime_ff as realtime_ff_module
    from finmcp.datasource.fund_flow_page import FundFlowPage

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )

    async def empty_page(symbol):
        return FundFlowPage(name="三环集团", code="300408")

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", empty_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", empty_page)

    result = await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")

    assert result.fetch_failures == ["fund_flow"]


@pytest.mark.asyncio
async def test_page_fallback_is_attempted_on_every_request(monkeypatch):
    """页面兜底不熔断：每次主源失败都必须真试一次页面。

    它是付费网关之前的最后一级免费途径。熔断它省的是一次可能徒劳的页面加载，
    代价是请求直接落到网关付积分——而页面被拒是逐次随机的，下一次仍可能成功。
    """
    from finmcp.datasource import realtime_ff as realtime_ff_module
    from finmcp.datasource.fund_flow_page import FundFlowPageError

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )
    attempts = []

    async def futile(symbol):
        attempts.append(symbol)
        raise FundFlowPageError("页面既无今日数据也无历史表")

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", futile)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", futile)

    rounds = 7
    for _ in range(rounds):
        result = await datasource.fetch_stock_data(
            "SZ300408", "2024-01-01", "2026-09-03"
        )
        assert result.fetch_failures == ["fund_flow"]

    # 没有任何熔断：每一次请求都真的加载了页面。
    assert len(attempts) == rounds


@pytest.mark.asyncio
async def test_page_fallback_ignores_symbols_without_a_page(monkeypatch):
    """没有资金流向页面的标的干净地记一次失败，不影响别的标的。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )

    async def unavailable(symbol):
        raise realtime_ff_module.FundFlowPageUnavailable(symbol)

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", unavailable)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", unavailable)

    result = await datasource.fetch_stock_data("SH000688", "2024-01-01", "2026-09-03")

    assert result.fetch_failures == ["fund_flow"]


@pytest.mark.asyncio
async def test_page_fallback_success_after_failures(monkeypatch):
    """前几次失败不挡后面的成功：同一标的先败后成，成功那次必须拿到数据。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module
    from finmcp.datasource.fund_flow_page import FundFlowPageError

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )
    page = _captured_page()
    attempts = []

    async def flaky(symbol):
        attempts.append(symbol)
        if len(attempts) <= 3:
            raise FundFlowPageError("页面既无今日数据也无历史表")
        return page

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", flaky)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", flaky)

    for _ in range(3):
        result = await datasource.fetch_stock_data(
            "SZ300408", "2024-01-01", "2026-09-03"
        )
        assert result.fetch_failures == ["fund_flow"]

    result = await datasource.fetch_stock_data("SZ300408", "2024-01-01", "2026-09-03")
    assert result.fetch_failures == []
    assert len(attempts) == 4


# --- 北交所代码归属 ----------------------------------------------------------


class TestBeijingExchangeMapping:
    """北交所必须映射到 bj。

    2026-09-04 实测：BJ430047 被判成 sz，于是腾讯被问 sz430047、新浪同理，两家
    都抛 KeyError，三级 K 线全挂，整只票返回"未找到相关行情数据"。而腾讯本身是
    支持的——直接请求 param=bj430047 能拿到真实日 K。
    """

    def _map(self, symbol):
        source = CNStockDataSource()
        code, market = source._symbol_to_akshare(symbol)
        return code, market, source._get_canonical_symbol(code, market)

    @pytest.mark.parametrize(
        "symbol,code",
        [
            ("BJ430047", "430047"),
            ("BJ831195", "831195"),
            ("BJ871981", "871981"),
            ("BJ889999", "889999"),
            ("BJ920819", "920819"),
        ],
    )
    def test_beijing_codes_map_to_bj(self, symbol, code):
        assert self._map(symbol) == (code, "bj", f"BJ{code}")

    @pytest.mark.parametrize(
        "symbol,market",
        [
            ("SH600547", "sh"),
            ("SH688981", "sh"),
            ("SZ000001", "sz"),
            ("SZ300408", "sz"),
            ("SZ002594", "sz"),
            ("SH510300", "sh"),
            ("SZ159915", "sz"),
        ],
    )
    def test_other_markets_are_unchanged(self, symbol, market):
        assert self._map(symbol)[1] == market

    def test_index_correction_still_works(self):
        """SH000333 之类写错前缀的仍要纠正到 sz。"""
        assert self._map("SH000333")[1] == "sz"
        assert self._map("SH000001")[1] == "sh"   # 上证指数在名单里

    def test_akshare_to_symbol_round_trips_bj(self):
        source = CNStockDataSource()
        assert source._akshare_to_symbol("430047", "bj") == "BJ430047"
        assert source._akshare_to_symbol("600547", "sh") == "SH600547"
        assert source._akshare_to_symbol("300408", "sz") == "SZ300408"


# --- P3：熔断器的滑动窗口口径 ---------------------------------------------
# 连续计数在"逐次随机被拒"的上游下两头都不准：两次噪声就能凑满阈值把整层停掉，
# 而真的持续半通时又总有一次成功把它清零。


class TestSourceBreakerWindow:
    def test_consecutive_is_still_the_default(self):
        """window=0 保持原语义，K 线那个熔断器依赖它。"""
        breaker = source_module.SourceBreaker("t", threshold=2, cooldown=60)
        breaker.record(success=False)
        breaker.record(success=True)          # 成功清零
        breaker.record(success=False)
        assert not breaker.is_open

    def test_a_window_does_not_let_a_success_erase_the_evidence(self):
        """成功不清零，只靠时间过期——否则窗口就退化成连续计数。"""
        breaker = source_module.SourceBreaker(
            "t", threshold=2, cooldown=60, window=60
        )
        breaker.record(success=False)
        breaker.record(success=True)
        breaker.record(success=False)
        assert breaker.is_open

    def test_failures_older_than_the_window_do_not_count(self, monkeypatch):
        breaker = source_module.SourceBreaker(
            "t", threshold=2, cooldown=60, window=10
        )
        clock = [1000.0]
        monkeypatch.setattr(source_module.time, "monotonic", lambda: clock[0])

        breaker.record(success=False)
        clock[0] += 11                        # 第一次失败已经出窗
        breaker.record(success=False)
        assert not breaker.is_open

        breaker.record(success=False)         # 窗口内累计两次
        assert breaker.is_open

    def test_a_sustained_block_opens_it_quickly(self, monkeypatch):
        """持续被拒时窗口口径不会比连续口径慢——全失败时两者一样。"""
        breaker = source_module.SourceBreaker(
            "t", threshold=4, cooldown=60, window=60
        )
        for _ in range(3):
            breaker.record(success=False)
            assert not breaker.is_open
        breaker.record(success=False)
        assert breaker.is_open

    def test_reset_clears_the_window(self):
        breaker = source_module.SourceBreaker(
            "t", threshold=2, cooldown=60, window=60
        )
        breaker.record(success=False)
        breaker.reset()
        breaker.record(success=False)
        assert not breaker.is_open

    def test_the_fund_flow_page_fallback_has_no_breaker(self):
        # 页面兜底是付费网关前的最后一级免费途径，不能有熔断器——它的存在本身
        # 就是这次要钉住的行为（历史编排层曾经有一个，2026-09-21 移除）。
        assert not hasattr(source_module, "_FUND_FLOW_PAGE_BREAKER")
        # K 线那个仍在，且是连续口径：它的上游是"要么全通要么全封"。
        assert source_module._KLINE_BREAKER.window == 0


# --- P1：兜底名额的等待改成按请求计预算 -----------------------------------
# 要解决的是"同一个请求里的标的在互相抢名额"：mcp_app 对 raw_symbols 是全并发，
# 4 个标的各自独立去抢，输给自己兄弟的那几个在碰到上游之前就被判了缺数据。


class TestFallbackRequestBudget:
    @pytest.mark.asyncio
    async def test_symbols_of_one_request_share_one_budget(self, monkeypatch):
        monkeypatch.setattr(
            source_module, "FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS", 8.0
        )
        monkeypatch.setattr(source_module, "FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS", 3.0)
        clock = [1000.0]
        monkeypatch.setattr(source_module.time, "monotonic", lambda: clock[0])

        first = source_module._fund_flow_page_wait_budget("req-1")
        assert first == pytest.approx(3.0)     # 单标的上限先咬住

        clock[0] += 6                          # 这一批已经花了 6 秒
        second = source_module._fund_flow_page_wait_budget("req-1")
        assert second == pytest.approx(2.0)    # 只剩 2 秒预算

        clock[0] += 3                          # 预算用尽
        assert source_module._fund_flow_page_wait_budget("req-1") == 0.0

    @pytest.mark.asyncio
    async def test_a_different_request_gets_its_own_budget(self, monkeypatch):
        """一个批次把预算花光，不能连累下一个批次。"""
        monkeypatch.setattr(
            source_module, "FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS", 8.0
        )
        monkeypatch.setattr(source_module, "FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS", 3.0)
        clock = [2000.0]
        monkeypatch.setattr(source_module.time, "monotonic", lambda: clock[0])

        source_module._fund_flow_page_wait_budget("req-a")
        clock[0] += 9
        assert source_module._fund_flow_page_wait_budget("req-a") == 0.0
        assert source_module._fund_flow_page_wait_budget("req-b") == pytest.approx(3.0)

    @pytest.mark.asyncio
    async def test_a_missing_request_id_does_not_share_a_budget(self, monkeypatch):
        """request_id 缺失时每个标的独享，别让互不相关的调用互相扣预算。"""
        monkeypatch.setattr(
            source_module, "FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS", 8.0
        )
        monkeypatch.setattr(source_module, "FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS", 3.0)
        clock = [3000.0]
        monkeypatch.setattr(source_module.time, "monotonic", lambda: clock[0])

        assert source_module._fund_flow_page_wait_budget("-") == pytest.approx(3.0)
        clock[0] += 100
        assert source_module._fund_flow_page_wait_budget("-") == pytest.approx(3.0)
        assert source_module._fund_flow_page_wait_budget("") == pytest.approx(3.0)

    @pytest.mark.asyncio
    async def test_zero_switches_the_request_budget_off(self, monkeypatch):
        monkeypatch.setattr(
            source_module, "FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS", 0.0
        )
        monkeypatch.setattr(source_module, "FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS", 3.0)
        clock = [4000.0]
        monkeypatch.setattr(source_module.time, "monotonic", lambda: clock[0])

        assert source_module._fund_flow_page_wait_budget("req-z") == pytest.approx(3.0)
        clock[0] += 1000
        assert source_module._fund_flow_page_wait_budget("req-z") == pytest.approx(3.0)

    @pytest.mark.asyncio
    async def test_the_budget_table_does_not_grow_without_bound(self, monkeypatch):
        monkeypatch.setattr(
            source_module, "FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS", 8.0
        )
        monkeypatch.setattr(source_module, "FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS", 3.0)
        loop = asyncio.get_running_loop()
        setattr(loop, source_module._FUND_FLOW_PAGE_BUDGET_ATTR, {})

        for i in range(source_module._FUND_FLOW_PAGE_BUDGET_MAX_ENTRIES * 2):
            source_module._fund_flow_page_wait_budget(f"req-{i}")

        budgets = getattr(loop, source_module._FUND_FLOW_PAGE_BUDGET_ATTR)
        assert len(budgets) <= source_module._FUND_FLOW_PAGE_BUDGET_MAX_ENTRIES

    @pytest.mark.asyncio
    async def test_an_exhausted_budget_skips_the_page_without_loading_it(
        self, monkeypatch
    ):
        """预算用尽就直接跳过，不许再付一次页面加载。"""
        from finmcp.datasource import realtime_ff as realtime_ff_module

        datasource = _page_fallback_datasource(
            monkeypatch, source_module._fetch_failure("fund_flow")
        )
        monkeypatch.setattr(source_module, "_fund_flow_page_wait_budget", lambda _: 0.0)

        async def unexpected(symbol):
            raise AssertionError("预算用尽时不应加载页面")

        monkeypatch.setattr(realtime_ff_module, "fetch_history_page", unexpected)

        monkeypatch.setattr(realtime_ff_module, "fetch_today_page", unexpected)

        result = await datasource.fetch_stock_data(
            "SZ300408", "2024-01-01", "2026-09-03"
        )
        assert result.fetch_failures == ["fund_flow"]

    @pytest.mark.asyncio
    async def test_a_symbol_still_waits_when_the_budget_allows(self, monkeypatch):
        """名额短暂占满、预算还有，就该等到并拿到数据——这是 P1 的正收益。"""
        from finmcp.datasource import realtime_ff as realtime_ff_module

        datasource = _page_fallback_datasource(
            monkeypatch, source_module._fetch_failure("fund_flow")
        )
        page = _captured_page()

        busy = asyncio.Semaphore(1)
        await busy.acquire()
        monkeypatch.setattr(source_module, "_get_fund_flow_page_slots", lambda: busy)
        monkeypatch.setattr(source_module, "FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS", 3.0)

        async def working(symbol):
            return page

        monkeypatch.setattr(realtime_ff_module, "fetch_history_page", working)

        monkeypatch.setattr(realtime_ff_module, "fetch_today_page", working)

        async def free_it_soon():
            await asyncio.sleep(0.05)
            busy.release()

        asyncio.get_running_loop().create_task(free_it_soon())
        result = await datasource.fetch_stock_data(
            "SZ300408", "2024-01-01", "2026-09-03"
        )

        # 老行为（等 0.5s 就放弃）在这里也会通过，所以关键断言是"真的拿到了"。
        assert result.fetch_failures == []
        assert len(result.fund_flow_history["DATE"]) == 121


# --- O1：通道降级时，依赖它的源直接停手 -----------------------------------
# 伪装通道一进冷却，对 IMPERSONATED_HOSTS 的请求就退回原生 requests，而那几台
# 主机被列进名单的理由正是它们拒绝原生 requests。冷却期内每次尝试都是已知必败。


class TestBreakerDegradedPredicate:
    def test_degraded_skips_without_any_failure_recorded(self):
        """不用先失败几次再"发现"——判据说必败就直接跳过。"""
        degraded = {"on": True}
        breaker = source_module.SourceBreaker(
            "t", threshold=3, cooldown=60, degraded=lambda: degraded["on"]
        )
        assert breaker.should_skip()
        assert not breaker.is_open          # 跳过不等于熔断打开，两件事

    def test_recovers_the_moment_the_channel_does(self):
        degraded = {"on": True}
        breaker = source_module.SourceBreaker(
            "t", threshold=3, cooldown=60, degraded=lambda: degraded["on"]
        )
        assert breaker.should_skip()
        degraded["on"] = False
        assert not breaker.should_skip()

    def test_degraded_also_blocks_the_half_open_probe(self):
        """半开探测也走同一条降级的通道，放它出去只是白付一次。"""
        degraded = {"on": False}
        breaker = source_module.SourceBreaker(
            "t", threshold=1, cooldown=0.001, degraded=lambda: degraded["on"]
        )
        breaker.record(success=False)
        assert breaker.is_open
        time.sleep(0.01)
        assert not breaker.should_skip()     # 冷却过了，正常会放一次探测
        breaker.reset(); breaker.record(success=False)
        degraded["on"] = True
        time.sleep(0.01)
        assert breaker.should_skip()         # 通道降级时不放

    def test_a_broken_predicate_does_not_break_fetching(self):
        """判据自己抛异常，不能连累取数——退回按失败计数走。"""
        def boom():
            raise RuntimeError("x")
        breaker = source_module.SourceBreaker("t", threshold=2, cooldown=60, degraded=boom)
        assert not breaker.should_skip()

    def test_the_kline_breaker_consults_the_channel(self):
        from finmcp.datasource import http_channel
        assert source_module._KLINE_BREAKER.degraded is http_channel.impersonated_hosts_degraded


# --- O2：没有资金流页面的标的，抢名额之前就跳过 ----------------------------


@pytest.mark.asyncio
async def test_a_symbol_without_a_page_never_waits_for_a_slot(monkeypatch):
    """SH000688 没有资金流向页面，不该占用等待窗口。

    它等满一个窗口再被判"名额已满"，那段等待是从整个请求的预算里扣的，等于替
    同批的兄弟把预算花掉。2026-09-05 线上日志里就是这样：SH000688 等 3.0s 之后
    被跳过，同批的另外三个也跟着没排到。
    """
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )
    waited = []

    def slots_must_not_be_touched():
        waited.append(True)
        raise AssertionError("没有页面的标的不该去抢名额")

    monkeypatch.setattr(source_module, "_get_fund_flow_page_slots", slots_must_not_be_touched)

    async def unexpected(symbol):
        raise AssertionError("没有页面的标的不该加载页面")

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", unexpected)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", unexpected)

    result = await datasource._fetch_fund_flow_from_page("SH000688")

    assert result is None
    assert waited == []


@pytest.mark.asyncio
async def test_a_symbol_with_a_page_still_goes_through_the_slot(monkeypatch):
    """提前跳过只针对"根本没有页面"，别顺手把正常路径也短路了。"""
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )
    page = _captured_page()
    used = []
    real_slots = source_module._get_fund_flow_page_slots

    def counting_slots():
        used.append(True)
        return real_slots()

    monkeypatch.setattr(source_module, "_get_fund_flow_page_slots", counting_slots)

    async def working(symbol):
        return page

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", working)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", working)

    result = await datasource._fetch_fund_flow_from_page("SZ300408")

    assert result is not None
    assert used == [True]


@pytest.mark.asyncio
async def test_brief_never_pays_for_the_page_history(monkeypatch):
    """brief 不渲染历史表，资金流历史取不到也不去打浏览器页面。

    09-07 盘中实测 15 只标的 95 次页面加载，一半以上是 brief 触发的历史兜底重试；这些
    加载喂出的滑块把同一浏览器上的当日实时一起拒掉。取当日实时那条路不受此项影响。
    """
    from finmcp.datasource import realtime_ff as realtime_ff_module

    datasource = _page_fallback_datasource(
        monkeypatch, source_module._fetch_failure("fund_flow")
    )

    async def unexpected(symbol):
        raise AssertionError("brief 不该为历史表加载页面")

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", unexpected)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", unexpected)

    result = await datasource.fetch_stock_data_with_requirements(
        "SZ300408", "2024-01-01", "2026-09-03",
        requirements=FetchRequirements(fund_flow_page=False),
    )

    assert result.fetch_failures == ["fund_flow"]


# --- 资金流编排：页面与网关按配置顺序执行 -----------------------------------------


def _fund_flow_frame_of(rows: int, end: "datetime.date | None" = None):
    from finmcp.datasource.platforms import eastmoney

    # 帧的最后一行对齐 K 线桩的最后一根（2026-06-16）：编排层有"资金流最后一行
    # == 数据日期"的对齐门，帧止于别的日期会被判成滞后，继续往链尾走。
    # 要造"滞后"的形态就传 end= 更早的日期。
    end = end or datetime.date(2026, 6, 16)
    start = end - datetime.timedelta(days=rows - 1)
    klines = [
        f"{start + datetime.timedelta(days=i)},"
        "-100.0,50.0,25.0,15.0,10.0,-1.43,1.73,-0.30,-0.73,-0.70,"
        "3286.55,-0.78,0.00,0.00"
        for i in range(rows)
    ]
    return eastmoney._fund_flow_frame(klines)


def _fund_flow_orchestration_stubs(monkeypatch, datasource):
    """kline/realtime 打桩，只留资金流这条链路可变。"""
    frame = _sample_kline_frame()

    def fake_kline(code, start_date, end_date, adjust, symbol, include_unadjusted, *args):
        return {"adjusted": frame, "unadj": frame, "adjust_type": adjust}

    monkeypatch.setattr(datasource, "_fetch_kline_sync", fake_kline)
    monkeypatch.setattr(
        datasource, "_fetch_realtime_sync",
        lambda code, symbol: {"info": {"股票简称": "测试", "最新价": 10.2}},
    )
    monkeypatch.setattr(datasource, "_fetch_finance_sync", lambda *a: None)


@pytest.mark.asyncio
async def test_small_fund_flow_anomaly_is_logged_and_filtered_for_display(monkeypatch, caplog):
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    frame = _fund_flow_frame_of(1)
    for column, value in {
        "主力净流入-净额": 56175000., "超大单净流入-净额": 47753100.,
        "大单净流入-净额": 8421900., "中单净流入-净额": 3869700.,
        "小单净流入-净额": -59968832.,
    }.items():
        frame[column] = value
    monkeypatch.setattr(
        datasource, "_fetch_fund_flow_sync", lambda *args: {
            "fund_flow": frame, "provider": "eastmoney", "complete": True,
        },
    )
    with caplog.at_level("WARNING", logger="finmcp"):
        result = await datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-17",
            requirements=FetchRequirements(finance=False, realtime=False, fund_flow_page=False),
        )
    assert result.fund_flow_anomalies
    assert result.fund_flow_warnings == []
    assert "差" in result.fund_flow_anomalies[0] or "四档之和" in result.fund_flow_anomalies[0]
    assert "资金流向数据一致性可疑 SH600519" in caplog.text
    assert "75868" in caplog.text
    assert result.fund_s_amount.tolist() == [-59968832.]


@pytest.mark.asyncio
async def test_gateway_runs_only_after_the_page_also_fails(monkeypatch):
    """目标顺序 eastmoney → delay → 页面 → 网关：页面也没满足需求才付费。"""
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page", "eastmoney_gateway"),
    )
    calls = []

    def fake_fetch(code, symbol, need=None, order=None):
        calls.append(order)
        if order == ("eastmoney_gateway",):
            return {"fund_flow": _fund_flow_frame_of(99), "is_market": False,
                    "complete": True, "provider": "eastmoney_gateway"}
        return source_module._fetch_failure("fund_flow")

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", fake_fetch)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", lambda symbol, today_date=None, **kwargs: asyncio.sleep(0))
    stored = []
    monkeypatch.setattr(source_module, "store_fund_flow", lambda s, v: stored.append(v))

    result = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-17",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
    )

    # 页面前段失败 → 页面失败 → 网关给全量历史
    assert calls == [("eastmoney", "eastmoney_delay"), ("eastmoney_gateway",)]
    assert result is not None and len(stored) == 1


@pytest.mark.asyncio
async def test_gateway_is_not_paid_when_the_page_satisfies(monkeypatch):
    """页面补上了 120 行、满足 full 的 60 行需求：网关一次都不调。"""
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page", "eastmoney_gateway"),
    )
    calls = []

    def fake_fetch(code, symbol, need=None, order=None):
        calls.append(order)
        return source_module._fetch_failure("fund_flow")

    async def fake_page(symbol, today_date=None, **kwargs):
        return {"fund_flow": _fund_flow_frame_of(120), "is_market": False,
                "provider": "page_fallback"}

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", fake_fetch)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", fake_page)
    monkeypatch.setattr(source_module, "store_fund_flow", lambda s, v: None)

    await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-17",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
    )

    assert calls == [("eastmoney", "eastmoney_delay")]  # 网关一次都没被调到


@pytest.mark.asyncio
@pytest.mark.parametrize("gateway_sent,expected_paid", [(1, "1"), (0, "gated")])
async def test_paid_counts_real_gateway_sends_not_reaching_the_tier(
    monkeypatch, caplog, gateway_sent, expected_paid,
):
    """paid=1 只在真发出网关请求时记。走到网关这一级却被网关挡下（并发闸等不到
    leader、冷却中）时一个请求都没发，记 gated——记成 1 会把积分账算多。"""
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page", "eastmoney_gateway"),
    )
    counter = {"sends": 0}
    monkeypatch.setattr(
        source_module.gateway, "gateway_sends_in_current_thread", lambda: counter["sends"])

    def fake_fetch(code, symbol, need=None, order=None):
        if order == ("eastmoney_gateway",):
            counter["sends"] += gateway_sent
            if gateway_sent:
                return {"fund_flow": _fund_flow_frame_of(99), "is_market": False,
                        "complete": True, "provider": "eastmoney_gateway"}
        return source_module._fetch_failure("fund_flow")

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", fake_fetch)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", lambda symbol, today_date=None, **kwargs: asyncio.sleep(0))
    monkeypatch.setattr(source_module, "store_fund_flow", lambda s, v: None)

    with caplog.at_level("INFO", logger="finmcp"):
        await datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-17",
            requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
        )

    outcomes = [r.getMessage() for r in caplog.records if "fund_flow_outcome" in r.getMessage()]
    assert outcomes and f"paid={expected_paid}" in outcomes[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario, order, expected, paid", [
    ("aligned", "eastmoney,eastmoney_delay,eastmoney_gateway,fund_flow_page",
     ["free", "gateway"], "1"),
    ("lagging", "eastmoney,eastmoney_delay,eastmoney_gateway,fund_flow_page",
     ["free", "gateway", "page"], "1"),
    ("free_lagging", "eastmoney,eastmoney_delay,eastmoney_gateway,fund_flow_page",
     ["free", "gateway"], "1"),
    ("page_satisfies", "eastmoney_gateway,fund_flow_page,eastmoney_gateway",
     ["gateway", "page"], "1"),
    ("repeat", "eastmoney_gateway,fund_flow_page,eastmoney_gateway",
     ["gateway", "page", "gateway"], "1"),
    ("disabled_page", "fund_flow_page,eastmoney_gateway", ["gateway"], "1"),
])
async def test_configured_fund_flow_stage_order(monkeypatch, caplog, scenario, order, expected, paid):
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setenv("FUND_FLOW_PROVIDERS", order)
    monkeypatch.setattr(source_module, "_settled_trading_day", lambda: datetime.date(2026, 6, 16))
    monkeypatch.setattr(source_module.market_session, "now_shanghai",
                        lambda now=None: datetime.datetime(2026, 6, 16, 16, 30))
    monkeypatch.setattr(source_module, "_empty_probe_fresh", lambda *args: None)
    monkeypatch.setattr(source_module, "_record_empty_probe", lambda *args: None)
    if scenario == "disabled_page":
        monkeypatch.setattr(source_module, "FUND_FLOW_PAGE_ENABLED", False)
    calls = []
    sends = 0
    monkeypatch.setattr(source_module.gateway, "gateway_sends_in_current_thread", lambda: sends)

    def result(provider, lagging=False):
        frame = _fund_flow_frame_of(4, end=datetime.date(2026, 6, 15 if lagging else 16))
        return {"fund_flow": frame, "is_market": False,
                **({"complete": True} if provider != "page_fallback" else {}),
                "provider": provider}

    def sync(code, symbol, need=None, order=None):
        nonlocal sends
        if order == ("eastmoney", "eastmoney_delay") or order == ():
            calls.append("free")
            if scenario == "free_lagging":
                return result("eastmoney", lagging=True)
            return source_module._fetch_failure("fund_flow")
        if scenario == "free_lagging" and order != ("eastmoney_gateway",):
            calls.append("free")
            return result("eastmoney", lagging=True)
        assert "eastmoney_gateway" in order
        calls.append("gateway")
        sends += 1
        if scenario in {"page_satisfies", "repeat"} and sends == 1:
            return source_module._fetch_failure("fund_flow")
        return result("eastmoney_gateway", lagging=scenario == "lagging")

    async def page(symbol, **kwargs):
        calls.append("page")
        return None if scenario == "repeat" else result("page_fallback")

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", sync)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", page)
    with caplog.at_level("INFO", logger="finmcp"):
        stock = await datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-16",
            requirements=FetchRequirements(finance=False, realtime=False, fund_flow_rows=4),
        )
    assert calls == expected
    assert not stock.fetch_failures
    assert len(stock.fund_flow_history["DATE"]) == (5 if scenario in {"lagging", "free_lagging"} else 4)
    assert stock.fund_main_amount[-1] == -100.0
    outcome = next(r.getMessage() for r in caplog.records if "fund_flow_outcome" in r.getMessage())
    assert f"last_date=2026-06-16 data_date=2026-06-16 paid={paid}" in outcome


@pytest.mark.asyncio
async def test_lagging_free_prefix_resumes_at_the_untried_position(monkeypatch):
    from finmcp.datasource.platforms import eastmoney
    from finmcp.datasource.fund_flow_source import FundFlowHistory

    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setenv(
        "FUND_FLOW_PROVIDERS", "eastmoney,eastmoney_delay,eastmoney_gateway,fund_flow_page",
    )
    monkeypatch.setattr(source_module.market_session, "now_shanghai",
                        lambda now=None: datetime.datetime(2026, 6, 16, 16, 30))
    calls = []

    def primary(*args):
        calls.append("eastmoney")
        return FundFlowHistory(_fund_flow_frame_of(4, datetime.date(2026, 6, 15)))

    def delay(*args):
        calls.append("eastmoney_delay")
        return FundFlowHistory(_fund_flow_frame_of(1), complete=False)

    monkeypatch.setattr(eastmoney.EastmoneyPlatform, "degraded", lambda self: False)
    monkeypatch.setattr(eastmoney.EastmoneyPlatform, "fetch_fund_flow", primary)
    monkeypatch.setattr(eastmoney.EastmoneyDelayPlatform, "fetch_fund_flow", delay)
    stock = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16",
        requirements=FetchRequirements(finance=False, realtime=False, fund_flow_rows=4),
    )
    assert calls == ["eastmoney", "eastmoney_delay"]
    assert len(stock.fund_flow_history["DATE"]) == 5
    assert not stock.fetch_failures


@pytest.mark.asyncio
@pytest.mark.parametrize("first_sends, learned, expected_paid", [
    (1, False, "1"), (0, False, "gated"), (0, True, "skipped"),
])
async def test_repeated_gateway_accounts_for_all_configured_positions(
    monkeypatch, first_sends, learned, expected_paid,
):
    datasource = CNStockDataSource()
    pending = ("eastmoney_gateway", "fund_flow_page", "eastmoney_gateway")
    day = datetime.date(2026, 6, 16)
    monkeypatch.setattr(source_module, "_empty_probe_fresh",
                        lambda symbol, target, leg: time.monotonic() if learned and leg == "gateway" else None)
    calls = []
    sends = 0

    def gateway(*args):
        nonlocal sends
        if not calls:
            sends += first_sends
        calls.append("gateway")
        return source_module._fetch_failure("fund_flow")

    async def page(*args, **kwargs):
        calls.append("page")

    monkeypatch.setattr(source_module.gateway, "gateway_sends_in_current_thread", lambda: sends)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", gateway)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", page)
    _, paid = await datasource._run_fund_flow_tail_inner(
        "600519", "SH600519", FetchRequirements(),
        source_module.fund_flow_source.FundFlowNeed(), pending, day, {},
    )
    assert calls == (["page"] if learned else ["gateway", "page", "gateway"])
    assert paid == expected_paid


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["pinned_day", "tier", "history", "older_tier", "older_close", "infinite"])
async def test_gateway_first_does_not_skip_a_page_that_can_fill_data(monkeypatch, missing):
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setenv("FUND_FLOW_PROVIDERS", "eastmoney_gateway,fund_flow_page")
    monkeypatch.setattr(source_module, "_empty_probe_fresh", lambda *args: None)
    complete = _fund_flow_frame_of(4)
    gap = complete.copy()
    if missing == "history":
        kline = pd.concat([_sample_kline_frame().assign(日期=day) for day in complete["日期"]])
        monkeypatch.setattr(datasource, "_fetch_kline_sync",
                            lambda *args: {"adjusted": kline, "unadj": kline})
        gap = gap.tail(1)
    elif missing == "pinned_day":
        gap = gap[gap["日期"] != datetime.date(2026, 6, 15)]
    elif missing == "older_close":
        gap.loc[gap.index[-2], "收盘价"] = float("nan")
    else:
        index = gap.index[-2 if missing == "older_tier" else -1]
        gap.loc[index, "小单净流入-净占比"] = float("inf" if missing == "infinite" else "nan")
    pages = []

    def gateway(*args):
        return {"fund_flow": gap, "complete": True, "provider": "eastmoney_gateway"}

    async def page(symbol, **kwargs):
        pages.append(symbol)
        return {"fund_flow": complete, "provider": "page_fallback"}

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", gateway)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", page)
    stock = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16",
        requirements=FetchRequirements(
            finance=False, realtime=False, fund_flow_rows=4,
            fund_flow_pinned_date="2026-06-15" if missing == "pinned_day" else None,
        ),
    )
    assert pages == ["SH600519"]
    assert len(stock.fund_flow_history["DATE"]) == 4
    assert stock.fund_flow_history["S_R"].tolist() == pytest.approx([0.0173] * 4)
    assert stock.fund_flow_history["CLOSE"].tolist() == pytest.approx([3286.55] * 4)


@pytest.mark.asyncio
async def test_gateway_and_page_stop_when_they_fill_a_short_kline_window(monkeypatch):
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setenv("FUND_FLOW_PROVIDERS", "eastmoney_gateway,fund_flow_page,eastmoney_gateway")
    monkeypatch.setattr(source_module, "_empty_probe_fresh", lambda *args: None)
    days = _fund_flow_frame_of(2)
    kline = pd.concat([_sample_kline_frame().assign(日期=day) for day in days["日期"]])
    monkeypatch.setattr(datasource, "_fetch_kline_sync", lambda *args: {"adjusted": kline, "unadj": kline})
    calls = []

    def gateway(*args):
        calls.append("gateway")
        return {"fund_flow": days.tail(1), "complete": True, "provider": "eastmoney_gateway"}

    async def page(symbol, **kwargs):
        return {"fund_flow": days.head(1), "provider": "page_fallback"}

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", gateway)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", page)
    result = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16",
        requirements=FetchRequirements(finance=False, realtime=False, fund_flow_rows=4),
    )
    assert calls == ["gateway"]
    assert len(result.fund_flow_history["DATE"]) == 2
    assert not result.fetch_failures


@pytest.mark.asyncio
async def test_gateway_only_order_reuses_warm_fund_flow_cache(monkeypatch):
    from finmcp import cache

    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setenv("FUND_FLOW_PROVIDERS", "eastmoney_gateway")
    monkeypatch.setitem(cache._caches, "fund_flow", cache.Cache(
        cache.FUND_FLOW_NAMESPACE, enabled=True, disk_enabled=False,
    ))
    calls = []

    def fetch(code, symbol, need=None, order=None):
        calls.append(order)
        return {"fund_flow": _fund_flow_frame_of(4), "complete": True,
                "provider": "eastmoney_gateway"}

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", fetch)
    requirements = FetchRequirements(finance=False, realtime=False, fund_flow_rows=4)
    results = [await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16", requirements,
    ) for _ in range(2)]
    assert calls == [("eastmoney_gateway",)]
    assert results[0].fund_flow_history["DATE"].tolist() == results[1].fund_flow_history["DATE"].tolist()
    assert not results[1].fetch_failures


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_disabled_fund_flow_keeps_existing_cache_and_failure_semantics(monkeypatch, warm):
    from finmcp import cache

    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setenv("FUND_FLOW_PROVIDERS", "off")
    monkeypatch.setitem(cache._caches, "fund_flow", cache.Cache(
        cache.FUND_FLOW_NAMESPACE, enabled=True, disk_enabled=False,
    ))
    if warm:
        cache.put_value("fund_flow", "SH600519", {
            "fund_flow": _fund_flow_frame_of(4), "complete": True, "provider": "eastmoney",
        })

    def unexpected(*args, **kwargs):
        pytest.fail("disabled fund flow sent an upstream request")

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", unexpected)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", unexpected)
    result = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16",
        requirements=FetchRequirements(finance=False, realtime=False, fund_flow_rows=4),
    )
    assert result.fetch_failures == ([] if warm else ["fund_flow"])
    assert bool(result.fund_flow_history) == warm


# --- 资金流最后一行必须对齐数据日期（K 线最后一根） --------------------------
#
# 报告只写一个"数据日期"，资金流那段没有自己的日期：对不上就是错的数据。
# 对齐门挂在 gather 之后的两道兜底闸门上（页面、网关），基准是 K 线最后一根——
# 不是墙钟今天：周末/盘前的数据日期本来就是上一个交易日，delay 的旧行是正确
# 答案，不该为它付页面加载，更不付网关积分。


@pytest.mark.asyncio
async def test_a_stale_complete_frame_still_goes_to_the_page(monkeypatch, caplog):
    """主源给"止于昨天的一整份"（complete=True）：行数和全量都满足，但和
    数据日期对不上——complete 的短路不能盖住日期对齐门，页面必须照常走。"""
    import logging

    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)  # K 线止于 2026-06-16
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page"),
    )
    # 盘后当日行还没落地的形态：complete=True，但最后一行是 06-15。
    monkeypatch.setattr(
        datasource, "_fetch_fund_flow_sync",
        lambda code, symbol, need=None, order=None: {
            "fund_flow": _fund_flow_frame_of(99, end=datetime.date(2026, 6, 15)),
            "is_market": False, "complete": True, "provider": "eastmoney"},
    )
    loaded = []

    async def fake_page(symbol, today_date=None, **kwargs):
        loaded.append(symbol)
        return {"fund_flow": _fund_flow_frame_of(120), "is_market": False,
                "provider": "page_fallback"}

    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", fake_page)
    monkeypatch.setattr(source_module, "store_fund_flow", lambda s, v: None)

    with caplog.at_level(logging.INFO, logger="finmcp"):
        await datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-17",
            requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
        )

    assert loaded == ["SH600519"]  # complete 短路没盖住日期门
    # 触发原因要落日志：事后分析"为什么往链尾走"靠它区分"主源失败"和"帧滞后"
    assert any(
        "资金流止于 2026-06-15，落后于数据日期 2026-06-16" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_the_date_gate_stays_disarmed_during_the_realtime_window(monkeypatch):
    """数据日期是今天且还没过 final：不武装。窗口内五档走实时路径，不读帧的
    最后一行，"帧止于昨天"在该时段不构成不一致，不该为它付页面加载。"""
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)  # K 线止于 2026-06-16
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page"),
    )
    # 此刻 = 2026-06-16 10:00：K 线桩的最后一根就是"今天"，且没过 FINAL_TIME。
    fake_now = datetime.datetime(2026, 6, 16, 10, 0)
    monkeypatch.setattr(
        source_module.market_session, "now_shanghai", lambda now=None: fake_now
    )
    monkeypatch.setattr(
        datasource, "_fetch_fund_flow_sync",
        lambda code, symbol, need=None, order=None: {
            "fund_flow": _fund_flow_frame_of(99, end=datetime.date(2026, 6, 15)),
            "is_market": False, "complete": True, "provider": "eastmoney"},
    )

    async def unexpected(symbol):
        raise AssertionError("实时窗口内不该为日期对齐付页面加载")

    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", unexpected)

    await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-17",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
    )
    # 不炸就是没走页面


@pytest.mark.asyncio
async def test_the_merge_keeps_the_aligned_row_when_the_page_is_longer_but_stale(monkeypatch):
    """并集合并：delay 给对齐的当天 1 行，页面给 120 行止于前天——"行数多的赢"
    会把对齐那行换成不对齐的一整份；并集两边都留，最后一行仍对齐数据日期。"""
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)  # K 线止于 2026-06-16
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page"),
    )
    # delay：对齐的当天单行（complete=False，行数不满足 full 的 60 行需求 → 走页面）
    monkeypatch.setattr(
        datasource, "_fetch_fund_flow_sync",
        lambda code, symbol, need=None, order=None: {
            "fund_flow": _fund_flow_frame_of(1),  # 止于 2026-06-16，对齐
            "is_market": False, "complete": False, "provider": "eastmoney_delay"},
    )

    async def fake_page(symbol, today_date=None, **kwargs):
        # 页面 120 行止于 06-13：更长但滞后
        return {"fund_flow": _fund_flow_frame_of(120, end=datetime.date(2026, 6, 13)),
                "is_market": False, "provider": "page_fallback"}

    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", fake_page)
    stored = []
    monkeypatch.setattr(source_module, "store_fund_flow", lambda s, v: stored.append(v))

    result = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-17",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
    )

    history = result.fund_flow_history["DATE"]
    assert len(history) == 121                      # 120 + delay 对齐的那一行
    last = datetime.datetime.fromtimestamp(history[-1] / 1e9).date()
    assert last == datetime.date(2026, 6, 16)       # 最后一行仍对齐数据日期
    assert stored and len(stored) == 1              # 合并结果写回了缓存


@pytest.mark.asyncio
async def test_delay_served_brief_is_not_blocked_from_the_cache(monkeypatch):
    """brief 不渲染历史表：delay 的单行（complete=False）不能把它拦成永久回源。

    缓存闸门的外层条件曾经复用 fund_flow_page——它改成配置链推导之后对 brief
    恒为真，规则 2 会把 delay 供数的 brief 全部拦下（09-07 那组 15 次调用
    15 次 skipped 的回归）。条件必须按"渲染不渲染历史表"写。
    """
    datasource = _page_fallback_datasource(monkeypatch, _partial_fund_flow_result())

    result = await datasource.fetch_stock_data_with_requirements(
        "SZ300408", "2024-01-01", "2026-09-03",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_history_table=False),
    )

    assert "fund_flow:partial" not in result.fetch_failures


# --- 合并帧的行级来路（_src）与空探测止损 ------------------------------------


def test_the_merge_marks_each_row_with_its_source_and_judges_tolerances_per_row():
    """合并帧的每行带来路：页面行按页面容差、API 行按严格容差，互不放松。

    帧级 rendered 在合并后就破了——真实页面 fixture 的 121 行在严格容差下有
    86 条误报，而它们全部是真数据。
    """
    from pathlib import Path

    from finmcp.datasource.fund_flow_page import parse_fund_flow_page

    page = parse_fund_flow_page(
        Path(__file__).parent.joinpath("fixtures", "eastmoney_zjlx_300408.html")
        .read_text(encoding="utf-8"))
    current = {"fund_flow": _empty_probes_delay_frame(), "is_market": False,
               "complete": False, "provider": "eastmoney_delay"}
    new = {"fund_flow": pd.DataFrame(page.history_records()),
           "is_market": False, "provider": "page_fallback"}

    merged = source_module._merge_fund_flow(current, new)

    frame = merged["fund_flow"]
    assert "_src" in frame.columns
    assert set(frame["_src"]) == {"eastmoney_delay", "page_fallback"}
    # 86 条误报一条都不该有；delay 那行精确值也不该被页面容差放松
    assert source_module.fund_flow_source.consistency_violations(frame) == []


def test_the_merge_fills_missing_fields_from_a_same_day_later_source():
    current_frame = _empty_probes_delay_frame()
    current_frame.loc[0, "中单净流入-净额"] = None
    current_frame.loc[0, "中单净流入-净占比"] = None
    current_frame.loc[0, "小单净流入-净额"] = None
    current_frame.loc[0, "小单净流入-净占比"] = None
    current_frame.loc[0, "主力净流入-净额"] = -100.0

    new_frame = _empty_probes_delay_frame().copy()
    new_frame.loc[0, "主力净流入-净额"] = -200.0
    new_frame.loc[0, "中单净流入-净额"] = -3_000_000_000.0
    new_frame.loc[0, "中单净流入-净占比"] = -30.0
    new_frame.loc[0, "小单净流入-净额"] = 3_100_000_000.0
    new_frame.loc[0, "小单净流入-净占比"] = 31.0

    merged = source_module._merge_fund_flow(
        {"fund_flow": current_frame, "provider": "page_fallback", "is_market": False},
        {
            "fund_flow": new_frame,
            "provider": "eastmoney_gateway",
            "complete": True,
            "is_market": False,
        },
    )

    assert merged is not None
    row = merged["fund_flow"].iloc[0]
    assert row["主力净流入-净额"] == -100.0  # 先到的非空值优先
    assert row["中单净流入-净额"] == -3_000_000_000.0
    assert row["小单净流入-净额"] == 3_100_000_000.0
    assert "page_fallback" in row["_src"]
    assert "eastmoney_gateway" in row["_src"]
    assert merged["complete"] is True


def _empty_probes_delay_frame(rows=1, end=datetime.date(2026, 6, 15)):
    """对齐门测试用的 delay 帧：rows 行，最后一行 end。"""
    from finmcp.datasource.platforms import eastmoney

    start = end - datetime.timedelta(days=rows - 1)
    return eastmoney._fund_flow_frame([
        f"{start + datetime.timedelta(days=i)},-7200599040.0,8721076224.0,"
        "-1520476160.0,-3684253696.0,-3516345344.0,-1.43,1.73,-0.30,-0.73,"
        "-0.70,3286.55,-0.78,0.00,0.00"
        for i in range(rows)
    ])


def _empty_probe_datasource(monkeypatch):
    """上游不生成目标日（2026-06-16）的行的数据源：delay 和页面都止于前一天。"""
    source_module._fund_flow_empty_probes.clear()
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)  # K 线止于 2026-06-16
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page", "eastmoney_gateway"),
    )
    calls = {"page": 0, "gateway": 0}

    def fake_sync(code, symbol, need=None, order=None):
        if order == ("eastmoney_gateway",):
            calls["gateway"] += 1
            return {"fund_flow": _empty_probes_delay_frame(rows=120),
                    "is_market": False, "complete": True,
                    "provider": "eastmoney_gateway"}
        return {"fund_flow": _empty_probes_delay_frame(),
                "is_market": False, "complete": False, "provider": "eastmoney_delay"}

    async def fake_page(symbol, today_date=None, **kwargs):
        calls["page"] += 1
        return {"fund_flow": _empty_probes_delay_frame(rows=120),
                "is_market": False, "provider": "page_fallback"}

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", fake_sync)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", fake_page)
    monkeypatch.setattr(source_module, "store_fund_flow", lambda s, v: None)
    return datasource, calls


@pytest.mark.asyncio
async def test_a_proven_missing_row_is_not_probed_again_within_the_ttl(monkeypatch):
    """第一次探明目标日的行不存在后，TTL 内页面和网关都不再重试。"""
    datasource, calls = _empty_probe_datasource(monkeypatch)

    for _ in range(3):
        await datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-17",
            requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
        )

    # 修复前是 3 次页面 + 3 次网关；止损后只有第一次真试
    assert calls == {"page": 1, "gateway": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, leg", [("fund_flow_page", "page"), ("eastmoney_gateway", "gateway")])
async def test_identical_lagging_response_still_records_empty_probe(monkeypatch, provider, leg):
    datasource = CNStockDataSource()
    monkeypatch.setattr(source_module, "_fund_flow_empty_probes", source_module.collections.OrderedDict())
    day = datetime.date(2026, 6, 16)
    lagging = {"fund_flow": _fund_flow_frame_of(4, day - datetime.timedelta(days=1)),
               "complete": True, "provider": "eastmoney"}
    response = {**lagging, "provider": provider}
    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", lambda *args: response)

    async def page(*args, **kwargs):
        return response

    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", page)
    await datasource._run_fund_flow_tail_inner(
        "600519", "SH600519", FetchRequirements(), source_module.fund_flow_source.FundFlowNeed(),
        (provider,), day, lagging,
    )
    assert source_module._empty_probe_fresh("SH600519", day, leg) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned_query", [False, True])
async def test_history_need_ignores_unrelated_live_day_empty_probe(monkeypatch, pinned_query):
    datasource = CNStockDataSource()
    monkeypatch.setattr(source_module, "_fund_flow_empty_probes", source_module.collections.OrderedDict())
    day = datetime.date(2026, 6, 16)
    pinned = day - datetime.timedelta(days=1)
    source_module._record_empty_probe("SH600519", day, "gateway")
    response = {"fund_flow": _fund_flow_frame_of(4, pinned),
                "complete": True, "provider": "eastmoney_gateway"}
    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", lambda *args: response)
    current = {} if pinned_query else {
        "fund_flow": _fund_flow_frame_of(1, day), "complete": False, "provider": "eastmoney_delay",
    }
    result, _ = await datasource._run_fund_flow_tail_inner(
        "600519", "SH600519", FetchRequirements(),
        source_module.fund_flow_source.FundFlowNeed(
            history_rows=4, pinned_date=pinned.isoformat() if pinned_query else None,
        ),
        ("eastmoney_gateway",), day, current,
    )
    assert len(result["fund_flow"]) == (4 if pinned_query else 5)


@pytest.mark.parametrize("provider", ["eastmoney", "page_fallback", "eastmoney_gateway"])
def test_daily_target_with_missing_amount_needs_another_source(provider):
    day = datetime.date(2026, 6, 16)
    frame = _fund_flow_frame_of(2, day)
    frame.loc[frame.index[-1], "小单净流入-净额"] = float("nan")
    assert source_module._fund_flow_needs_more(
        {"fund_flow": frame, "provider": provider, "complete": True},
        source_module.fund_flow_source.FundFlowNeed(), day,
    )


def test_pinned_history_only_counts_rows_through_the_target_day():
    day = datetime.date(2026, 6, 16)
    source = source_module.fund_flow_source
    history = source.FundFlowHistory(_fund_flow_frame_of(10, day + datetime.timedelta(days=9)), False)
    assert not source.satisfies(history, source.FundFlowNeed(history_rows=4, pinned_date=day.isoformat()))


@pytest.mark.asyncio
async def test_empty_target_probe_does_not_suppress_available_history(monkeypatch):
    ds = CNStockDataSource()
    monkeypatch.setattr(source_module, "_fund_flow_empty_probes", source_module.collections.OrderedDict())
    day = datetime.date(2026, 6, 16)
    previous = day - datetime.timedelta(days=1)
    source_module._record_empty_probe("SH600519", day, "gateway")
    result = {"fund_flow": _fund_flow_frame_of(2, previous), "provider": "eastmoney_gateway"}
    monkeypatch.setattr(ds, "_fetch_fund_flow_sync", lambda *args: result)
    actual, _ = await ds._run_fund_flow_tail_inner(
        "600519", "SH600519", FetchRequirements(),
        source_module.fund_flow_source.FundFlowNeed(history_rows=4),
        ("eastmoney_gateway",), day, {},
    )
    assert len(actual["fund_flow"]) == 2


@pytest.mark.asyncio
async def test_a_refused_page_is_not_recorded_and_the_next_request_retries(monkeypatch):
    """被拒 = 什么都没学到，不记空探测：下一个请求照常重试页面。"""
    source_module._fund_flow_empty_probes.clear()
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page"),
    )
    monkeypatch.setattr(
        datasource, "_fetch_fund_flow_sync",
        lambda code, symbol, need=None, order=None: {
            "fund_flow": _empty_probes_delay_frame(),
            "is_market": False, "complete": False, "provider": "eastmoney_delay"},
    )
    calls = []

    # _fetch_fund_flow_from_page 内部把异常吃掉、返回 None——模拟"什么都没学到"
    async def failing_page(symbol, today_date=None, **kwargs):
        calls.append(symbol)
        return None

    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page", failing_page)
    monkeypatch.setattr(source_module, "store_fund_flow", lambda s, v: None)

    for _ in range(2):
        await datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-17",
            requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
        )

    assert calls == ["SH600519", "SH600519"]  # 每次都重试，没被止损


@pytest.mark.asyncio
async def test_an_expired_probe_retries(monkeypatch):
    """TTL 过了就重试：行落地后不能让一条旧记录把数据挡在外面。"""
    datasource, calls = _empty_probe_datasource(monkeypatch)
    monkeypatch.setattr(source_module, "FUND_FLOW_EMPTY_PROBE_SECONDS", 0.0)

    for _ in range(2):
        await datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-17",
            requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
        )

    assert calls == {"page": 2, "gateway": 2}  # TTL=0：每次都重试


def test_the_probe_store_is_bounded(monkeypatch):
    """空探测结构有界：LRU 封顶，过期项顺手清。"""
    monkeypatch.setattr(source_module, "_FUND_FLOW_EMPTY_PROBE_MAX", 8)
    source_module._fund_flow_empty_probes.clear()
    for i in range(20):
        source_module._record_empty_probe(f"SZ{i:06d}", "2026-06-16", "page")
    assert len(source_module._fund_flow_empty_probes) <= 8

    # 过期的项被查出来（TTL 很短时 fresh 判定为 False）
    monkeypatch.setattr(source_module, "FUND_FLOW_EMPTY_PROBE_SECONDS", 0.0)
    assert source_module._empty_probe_fresh("SZ000019", "2026-06-16", "page") is None


# --- 页面今日栏兜底：历史表被拒、今日栏有值时，need=today 不落到付费网关 ----------


def _today_only_page_stub():
    """今日=True 历史=0 的页面：历史表被拒，但今日栏填得好好的（22-43 服务器实测形态）。"""
    from finmcp.datasource.fund_flow_page import FundFlowPage

    page = FundFlowPage()
    page.today = {
        "主力净流入-净额": 3.062e9, "主力净流入-净占比": 0.32,
        "超大单净流入-净额": 2.961e9, "超大单净流入-净占比": 0.31,
        "大单净流入-净额": 1.0e8, "大单净流入-净占比": 0.01,
        "中单净流入-净额": -5.833e9, "中单净流入-净占比": -0.62,
        "小单净流入-净额": 2.771e9, "小单净流入-净占比": 0.29,
    }
    page.quote_text = {"最新价": "3949.91", "涨跌幅": "0.97%"}
    return page


def _today_block_orchestration_stubs(monkeypatch, datasource):
    """同步链全挂、K 线止于 2026-06-16（且把"现在"钉在这一天）。"""
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page", "eastmoney_gateway"),
    )
    monkeypatch.setattr(
        source_module.market_session, "now_shanghai",
        lambda now=None: datetime.datetime(2026, 6, 16, 16, 30),
    )
    calls = {"gateway": 0}

    def fake_sync(code, symbol, need=None, order=None):
        if order == ("eastmoney_gateway",):
            calls["gateway"] += 1
        return source_module._fetch_failure("fund_flow")

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", fake_sync)
    monkeypatch.setattr(source_module, "store_fund_flow", lambda s, v: None)
    source_module._fund_flow_empty_probes.clear()
    return calls


@pytest.mark.asyncio
async def test_today_block_saves_a_today_only_query_from_the_gateway(monkeypatch):
    """历史表被拒、今日栏有值：brief/medium 拿今日栏合成的一行，一次网关都不调。"""
    datasource = CNStockDataSource()
    calls = _today_block_orchestration_stubs(monkeypatch, datasource)
    page = _today_only_page_stub()

    async def fake_page(symbol, today_date=None, **kwargs):
        return page

    from finmcp.datasource import realtime_ff as realtime_ff_module

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", fake_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", fake_page)

    result = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_history_table=False),
    )

    assert calls["gateway"] == 0                      # 今日栏接住了，没付费
    assert result.fund_main_amount[-1] == pytest.approx(3.062e9)
    assert result.fetch_failures == []                # 当日五档齐了，报告可缓存


@pytest.mark.asyncio
async def test_full_still_goes_to_the_gateway_when_only_the_today_block_is_there(monkeypatch):
    """full 要的是历史表：今日栏满足不了它，网关照常走；但网关也失败时，
    当日五档要靠今日栏留住——实测一轮验证里 5 个 full 标的因网关冷却连当日
    资金流一起丢掉，而同一时刻页面今日栏是有值的。"""
    datasource = CNStockDataSource()
    calls = _today_block_orchestration_stubs(monkeypatch, datasource)

    from finmcp.datasource import realtime_ff as realtime_ff_module

    async def fake_page(symbol, today_date=None, **kwargs):
        return _today_only_page_stub()

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", fake_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", fake_page)

    result = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
    )

    assert calls["gateway"] == 1   # 今日栏不是历史需求的答案，照付
    # 网关（这里桩成失败）没补上历史，但当日那一行来自今日栏：五档不该空，
    # 历史表只有这一行（报告会写"只取到 1/60"，不进缓存）
    assert result.fund_main_amount[-1] == pytest.approx(3.062e9)
    assert len(result.fund_flow_history["DATE"]) == 1


@pytest.mark.asyncio
async def test_full_unions_the_today_block_with_the_gateway_history(monkeypatch):
    """网关成功时并集合并：历史行来自网关，当天那一行已在，行数是并集不是替换。"""
    datasource = CNStockDataSource()
    calls = _today_block_orchestration_stubs(monkeypatch, datasource)

    def gateway_gives_history(code, symbol, need=None, order=None):
        if order == ("eastmoney_gateway",):
            calls["gateway"] += 1
            return {"fund_flow": _fund_flow_frame_of(120), "is_market": False,
                    "complete": True, "provider": "eastmoney_gateway"}
        return source_module._fetch_failure("fund_flow")

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", gateway_gives_history)

    from finmcp.datasource import realtime_ff as realtime_ff_module

    async def fake_page(symbol, today_date=None, **kwargs):
        return _today_only_page_stub()

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", fake_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", fake_page)

    result = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_rows=60),
    )

    assert calls["gateway"] == 1
    # 网关的 120 行里已含当天：并集不多不少，历史表齐了
    assert len(result.fund_flow_history["DATE"]) == 120
    assert result.fund_main_amount[-1] == pytest.approx(3.062e9)  # 同一天留链序靠前的页面行


# --- P0-2/P0-3：缓存只增不减 + 尾部单飞 ---------------------------------------


def test_store_fund_flow_never_shrinks_the_cache(monkeypatch):
    """1 行的当日合成帧不能把缓存里的 120 行换小；更多行才准写（只增不减）。"""
    writes = []

    class _StubCache:
        def get(self, key):
            return {"fund_flow": _empty_probes_delay_frame(rows=120),
                    "is_market": False}

    monkeypatch.setattr(source_module.cache, "cache_for", lambda ns: _StubCache())
    monkeypatch.setattr(source_module.cache, "key_for", lambda ns, key: key)
    monkeypatch.setattr(
        source_module.cache, "put_value", lambda ns, key, value: writes.append(value)
    )

    source_module.store_fund_flow(
        "SH600519",
        {"fund_flow": _empty_probes_delay_frame(rows=1), "is_market": False},
    )
    assert writes == []  # 1 < 120：不写

    source_module.store_fund_flow(
        "SH600519",
        {"fund_flow": _empty_probes_delay_frame(rows=121), "is_market": False},
    )
    assert len(writes) == 1 and len(writes[0]["fund_flow"]) == 121  # 只增


def _singleflight_stubs(monkeypatch, datasource, gateway_frame):
    """同步链全挂、网关腿很慢（线程里睡 50ms），便于制造并发重叠。"""
    import threading

    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page", "eastmoney_gateway"),
    )
    monkeypatch.setattr(
        source_module.market_session, "now_shanghai",
        lambda now=None: datetime.datetime(2026, 6, 16, 16, 30),
    )
    gateway_calls = []

    def fake_sync(code, symbol, need=None, order=None):
        if order == ("eastmoney_gateway",):
            gateway_calls.append(symbol)
            time.sleep(0.05)
            return {"fund_flow": gateway_frame, "is_market": False,
                    "complete": False, "provider": "eastmoney_gateway"}
        return source_module._fetch_failure("fund_flow")

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", fake_sync)
    monkeypatch.setattr(datasource, "_fetch_fund_flow_from_page",
                        lambda symbol, today_date=None, **kwargs: asyncio.sleep(0))
    monkeypatch.setattr(source_module, "store_fund_flow", lambda s, v: None)
    source_module._fund_flow_empty_probes.clear()
    return gateway_calls


@pytest.mark.asyncio
async def test_one_gateway_payment_serves_two_concurrent_same_symbol_requests(monkeypatch):
    """同标的并发：leader 付一次，follower 等着复用（paid=waited），不付第二份。"""
    datasource = CNStockDataSource()
    frame = _empty_probes_delay_frame(rows=1, end=datetime.date(2026, 6, 16))
    gateway_calls = _singleflight_stubs(monkeypatch, datasource, frame)

    req = FetchRequirements(fund_flow_page=True, fund_flow_history_table=False)
    results = await asyncio.gather(
        datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-16", requirements=req),
        datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-16", requirements=req),
    )

    assert gateway_calls == ["SH600519"]          # 一次付费，两份报告
    assert all(not r.fetch_failures for r in results)


@pytest.mark.asyncio
async def test_a_follower_with_a_bigger_need_runs_its_own_tail(monkeypatch):
    """follower 需求更大（full 要 60 行历史）：leader 的 1 行今日帧满足不了它，
    它自己再跑一份——不能为别人省钱把自己的数据弄少。"""
    datasource = CNStockDataSource()
    gateway_calls = _singleflight_stubs(
        monkeypatch, datasource,
        _empty_probes_delay_frame(rows=1, end=datetime.date(2026, 6, 16)),
    )

    kline = pd.concat([_sample_kline_frame().assign(日期=day)
                       for day in _fund_flow_frame_of(2)["日期"]])
    monkeypatch.setattr(datasource, "_fetch_kline_sync", lambda *args: {"adjusted": kline, "unadj": kline})
    brief_req = FetchRequirements(fund_flow_page=True, fund_flow_history_table=False)
    full_req = FetchRequirements(fund_flow_page=True, fund_flow_rows=60)
    await asyncio.gather(
        datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-16", requirements=brief_req),
        datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-16", requirements=full_req),
    )

    assert gateway_calls == ["SH600519", "SH600519"]  # leader 一次 + full 自己一次


@pytest.mark.asyncio
async def test_a_leader_failure_does_not_take_the_follower_down(monkeypatch):
    """leader 的腿抛异常：follower 不连坐（改动前的行为是各跑各的、坏一个），
    回落到自己再跑一份并成功。CancelledError 不拦——自己的取消照常传达。"""
    datasource = CNStockDataSource()
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    # 同步链直接失败：两个请求在毫秒级走到尾部单飞；走真网络的话第二个请求
    # 到达尾部时 leader 早失败完了，会变成新 leader，follower 路径根本没被测到。
    monkeypatch.setattr(
        datasource, "_fetch_fund_flow_sync",
        lambda code, symbol, need=None, order=None: source_module._fetch_failure("fund_flow"),
    )
    source_module._fund_flow_empty_probes.clear()
    attempts = []
    good = {"fund_flow": _empty_probes_delay_frame(rows=1, end=datetime.date(2026, 6, 16)),
            "is_market": False, "provider": "eastmoney_gateway"}

    follower_joined = asyncio.Event()

    async def flaky_inner(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            # 等 follower 真的挂上单飞再失败；否则它到场时任务已完成，
            # 它会自己当新 leader——follower 路径根本没被测到。
            await follower_joined.wait()
            raise RuntimeError("注入：leader 第一次失败")
        return good, "1"

    monkeypatch.setattr(datasource, "_run_fund_flow_tail_inner", flaky_inner)

    # 在 wrapper 上探出 follower 的到场：registry 里已有未完成任务的那次调用就是。
    original_tail = CNStockDataSource._fetch_fund_flow_tail

    async def tail_hook(self, code, canonical_symbol, *args, **kwargs):
        flight = source_module._get_fund_flow_tail_inflight().get(canonical_symbol)
        if flight is not None and not flight.task.done():
            follower_joined.set()
        return await original_tail(self, code, canonical_symbol, *args, **kwargs)

    monkeypatch.setattr(CNStockDataSource, "_fetch_fund_flow_tail", tail_hook)
    # 等待预算放大到秒级：无 log context 时 follower 的等待预算可能只有 0.1s，
    # 和事件释放点撞线——follower 会因自己的超时而落败，"异常连坐"路径根本没
    # 被走到，这条断言就假绿了。
    monkeypatch.setattr(source_module, "_fund_flow_page_wait_budget", lambda rid: 5.0)
    req = FetchRequirements(fund_flow_page=True, fund_flow_history_table=False)

    results = await asyncio.gather(
        datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-16", requirements=req),
        datasource.fetch_stock_data_with_requirements(
            "SH600519", "2024-01-01", "2026-06-16", requirements=req),
        return_exceptions=True,
    )

    failures = [r for r in results if isinstance(r, RuntimeError)]
    successes = [r for r in results if not isinstance(r, RuntimeError)]
    assert len(failures) == 1  # leader 坏自己那份
    assert len(successes) == 1  # follower 回落后成功
    assert attempts == [1, 1]   # 恰两份：leader 一次 + follower 自己一次


@pytest.mark.asyncio
async def test_the_today_block_tops_up_a_history_that_stops_yesterday(monkeypatch):
    """历史表有行但止于昨天（盘后落地窗口的形态）：今日栏补成"当天那一行"——
    帧对齐数据日期，不用落到付费网关。"""
    datasource = CNStockDataSource()
    calls = _today_block_orchestration_stubs(monkeypatch, datasource)
    page = _today_only_page_stub()
    # 再加 120 行止于 06-15 的历史
    from finmcp.datasource.fund_flow_page import FundFlowRow

    start = datetime.date(2026, 6, 15) - datetime.timedelta(days=119)
    page.history = [
        FundFlowRow(
            date=str(start + datetime.timedelta(days=i)),
            close=10.2, pct_chg=2.0,
            amounts=(1.0, 0.5, 0.5, 0.0, 0.0),
            ratios=(0.5, 0.3, 0.2, 0.0, 0.0),
        )
        for i in range(120)
    ]

    from finmcp.datasource import realtime_ff as realtime_ff_module

    async def fake_page(symbol):
        return page

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", fake_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", fake_page)

    result = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_history_table=False),
    )

    assert calls["gateway"] == 0
    assert len(result.fund_flow_history["DATE"]) == 121  # 120 + 今日栏补的今天
    last = datetime.datetime.fromtimestamp(
        result.fund_flow_history["DATE"][-1] / 1e9).date()
    assert last == datetime.date(2026, 6, 16)
    assert result.fund_main_amount[-1] == pytest.approx(3.062e9)  # 行来自今日栏


def test_settled_trading_day_tracks_what_the_today_block_shows(monkeypatch):
    """今日栏的锚点：开盘后=今天；盘前/周末/节假日=最近一个已结束交易日。"""
    cases = [
        (datetime.datetime(2026, 6, 17, 10, 0), datetime.date(2026, 6, 17)),  # 中午
        (datetime.datetime(2026, 6, 17, 7, 30), datetime.date(2026, 6, 16)),  # 盘前
        (datetime.datetime(2026, 6, 21, 12, 0), datetime.date(2026, 6, 18)),  # 周日→周四(周五休市)
    ]
    for fake_now, expected in cases:
        monkeypatch.setattr(source_module.market_session, "now_shanghai", lambda now=None: fake_now)
        assert source_module._settled_trading_day() == expected, fake_now


def _pre_market_stubs(monkeypatch, datasource, now_dt):
    """同步链全挂、K 线止于 2026-06-16、时间锚到 now_dt（盘前）。"""
    _fund_flow_orchestration_stubs(monkeypatch, datasource)
    monkeypatch.setattr(
        source_module.fund_flow_source, "configured_order",
        lambda: ("eastmoney", "eastmoney_delay", "fund_flow_page", "eastmoney_gateway"),
    )
    monkeypatch.setattr(
        source_module.market_session, "now_shanghai", lambda now=None: now_dt,
    )
    calls = {"gateway": 0}

    def fake_sync(code, symbol, need=None, order=None):
        if order == ("eastmoney_gateway",):
            calls["gateway"] += 1
        return source_module._fetch_failure("fund_flow")

    monkeypatch.setattr(datasource, "_fetch_fund_flow_sync", fake_sync)
    monkeypatch.setattr(source_module, "store_fund_flow", lambda s, v: None)
    source_module._fund_flow_empty_probes.clear()
    return calls


@pytest.mark.asyncio
async def test_today_block_is_adopted_during_pre_market(monkeypatch):
    """盘前（K 线最后一根是昨天、墙钟已是今天）：今日栏显示的就是昨天——
    合成对齐，免费拿到，不买网关。"""
    datasource = CNStockDataSource()
    calls = _pre_market_stubs(
        monkeypatch, datasource, datetime.datetime(2026, 6, 17, 7, 30))

    from finmcp.datasource import realtime_ff as realtime_ff_module

    async def fake_page(symbol):
        return _today_only_page_stub()   # 今日=True 历史=0 的形态（盘前常见）

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", fake_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", fake_page)

    result = await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_history_table=False),
    )

    assert calls["gateway"] == 0
    assert result.fund_main_amount[-1] == pytest.approx(3.062e9)


@pytest.mark.asyncio
async def test_today_block_is_rejected_when_the_kline_is_stale(monkeypatch):
    """K 线滞后于最近交易日（kline_day=周一、今日栏锚点=周二）：对不上号，
    宁走网关也不拿今日栏冒充。"""
    datasource = CNStockDataSource()
    calls = _pre_market_stubs(
        monkeypatch, datasource, datetime.datetime(2026, 6, 17, 7, 30))
    # 把 K 线改成止于 2026-06-15（周一）：今日栏锚点是 06-16，对不上
    frame = _sample_kline_frame().copy()
    frame["日期"] = [datetime.date(2026, 6, 15)]
    monkeypatch.setattr(datasource, "_fetch_kline_sync",
                        lambda *a, **kw: {"adjusted": frame, "unadj": frame, "adjust_type": "qfq"})

    from finmcp.datasource import realtime_ff as realtime_ff_module

    async def fake_page(symbol):
        return _today_only_page_stub()

    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", fake_page)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", fake_page)

    await datasource.fetch_stock_data_with_requirements(
        "SH600519", "2024-01-01", "2026-06-16",
        requirements=FetchRequirements(fund_flow_page=True, fund_flow_history_table=False),
    )

    assert calls["gateway"] == 1   # 没合成，照走网关


@pytest.mark.asyncio
@pytest.mark.parametrize('today_date,need_history,expected', [
    (datetime.date(2026, 6, 16), False, 'today'),
    (datetime.date(2026, 6, 16), True, 'history'),
    (None, False, 'history'),
])
async def test_page_entry_matches_history_need_and_known_date(
    monkeypatch, today_date, need_history, expected
):
    from finmcp.datasource import realtime_ff
    calls = []
    async def today(symbol):
        calls.append('today')
        return _today_only_page_stub()
    async def history(symbol):
        calls.append('history')
        return _today_only_page_stub()
    monkeypatch.setattr(source_module, 'FUND_FLOW_PAGE_ENABLED', True)
    monkeypatch.setattr(realtime_ff, 'fetch_today_page', today)
    monkeypatch.setattr(realtime_ff, 'fetch_history_page', history)
    await CNStockDataSource()._fetch_fund_flow_from_page(
        'SH600519', today_date=today_date, need_history=need_history)
    assert calls == [expected]
