"""
研究分析模块单元测试
"""

import datetime
from io import StringIO

import numpy as np
import pandas as pd
import pathlib
import pytest

from finmcp import research
from finmcp.datasource import fund_flow_source

from finmcp.research import (
    build_basic_data,
    build_financial_data,
    build_trading_data,
    build_historical_fund_flow_data,
    compute_kdj,
    compute_macd,
    est_fin_ratio,
    filter_sector,
    get_realtime_fund_flow_prefix,
    get_realtime_fund_flow_target,
    has_realtime_fund_flow_values,
    has_today_fund_flow_from_api,
    is_stock,
    print_api_fund_flow_if_today,
    yearly_fin_index,
)


@pytest.mark.asyncio
async def test_trading_data_includes_open_price(sample_stock_data_dict):
    """交易数据使用已有 K 线数据展示当日开盘价。"""
    data = dict(sample_stock_data_dict)
    data["IS_HISTORICAL_QUERY"] = True
    fp = StringIO()

    await build_trading_data(fp, "SZ000001", data)

    expected = f"开盘: {data['OPEN'][-1]:.3f}"
    assert expected in fp.getvalue()


@pytest.mark.asyncio
async def test_trading_data_hands_its_symbol_to_the_history_table(sample_stock_data_dict):
    """raw_data 没带 SYMBOL 时，历史资金流向表按 build_trading_data 收到的代码判精度。"""
    data = dict(sample_stock_data_dict)
    data["IS_HISTORICAL_QUERY"] = True
    data["_DS_FUND_FLOW"] = {
        "DATE": data["DATE"][-2:].copy(),
        "CLOSE": np.array([1.051, 1.023], dtype=np.float64),
        "PCT_CHG": np.zeros(2, dtype=np.float64),
    }
    fp = StringIO()

    await build_trading_data(
        fp, "SH512480", data, include_historical_fund_flow=True, historical_fund_flow_limit=2
    )

    assert "| 1.023 |" in fp.getvalue()


class TestIsStock:
    """测试 is_stock 函数"""

    def test_shanghai_main_board(self):
        """上海主板股票"""
        assert is_stock("SH600000") is True
        assert is_stock("SH601398") is True

    def test_shenzhen_main_board(self):
        """深圳主板股票"""
        assert is_stock("SZ000001") is True
        assert is_stock("SZ000858") is True

    def test_shenzhen_gem(self):
        """创业板股票"""
        assert is_stock("SZ300001") is True
        assert is_stock("SZ300750") is True

    def test_index(self):
        """指数代码"""
        assert is_stock("SH000001") is False
        assert is_stock("SZ399001") is False

    def test_etf(self):
        """ETF代码"""
        assert is_stock("SH510050") is False
        assert is_stock("SZ159919") is False


class TestFilterSector:
    """测试 filter_sector 函数"""

    def test_filter_keywords(self):
        """过滤包含关键词的板块"""
        sectors = ["银行", "MSCI中国", "标普500", "金融"]
        result = filter_sector(sectors)
        assert "银行" in result
        assert "金融" in result
        assert "MSCI中国" not in result
        assert "标普500" not in result

    def test_filter_hugangtong(self):
        """过滤沪股通"""
        sectors = ["科技", "沪股通", "创新药"]
        result = filter_sector(sectors)
        assert "沪股通" not in result
        assert "科技" in result
        assert "创新药" in result

    def test_filter_margin_trading(self):
        """过滤融资融券"""
        sectors = ["新能源", "融资融券", "光伏"]
        result = filter_sector(sectors)
        assert "融资融券" not in result
        assert "新能源" in result

    def test_filter_tonghuashun(self):
        """过滤同花顺相关"""
        sectors = ["同花顺概念", "银行"]
        result = filter_sector(sectors)
        assert len(result) == 1
        assert "银行" in result

    def test_empty_list(self):
        """空列表"""
        assert filter_sector([]) == []

    def test_all_filtered(self):
        """全部被过滤"""
        sectors = ["MSCI中国", "融资融券", "同花顺指数"]
        result = filter_sector(sectors)
        assert result == []


class TestEstFinRatio:
    """测试 est_fin_ratio 函数"""

    def test_q4_report(self):
        """第四季度报告（年报）"""
        date = datetime.datetime(2024, 12, 31)
        assert est_fin_ratio(date) == 1

    def test_q3_report(self):
        """第三季度报告"""
        date = datetime.datetime(2024, 9, 30)
        assert est_fin_ratio(date) == 0.75

    def test_q2_report(self):
        """第二季度报告（半年报）"""
        date = datetime.datetime(2024, 6, 30)
        assert est_fin_ratio(date) == 0.5

    def test_q1_report(self):
        """第一季度报告"""
        date = datetime.datetime(2024, 3, 31)
        assert est_fin_ratio(date) == 0.25

    def test_other_month(self):
        """非季末月份"""
        date = datetime.datetime(2024, 5, 15)
        assert est_fin_ratio(date) == 0

    def test_january(self):
        """1月"""
        date = datetime.datetime(2024, 1, 15)
        assert est_fin_ratio(date) == 0


class TestYearlyFinIndex:
    """测试 yearly_fin_index 函数"""

    def _make_dates(self, date_strs):
        """将日期字符串列表转换为纳秒时间戳数组"""
        timestamps = []
        for d in date_strs:
            dt = datetime.datetime.strptime(d, "%Y-%m-%d")
            timestamps.append(int(dt.timestamp() * 1e9))
        return np.array(timestamps, dtype=np.int64)

    def test_find_last_december(self):
        """找到最后一个12月"""
        dates = self._make_dates(
            [
                "2022-12-31",
                "2023-03-31",
                "2023-06-30",
                "2023-09-30",
                "2023-12-31",
                "2024-03-31",
            ]
        )
        assert yearly_fin_index(dates) == 4

    def test_multiple_decembers(self):
        """多个12月，返回最后一个"""
        dates = self._make_dates(
            [
                "2021-12-31",
                "2022-12-31",
                "2023-12-31",
            ]
        )
        assert yearly_fin_index(dates) == 2

    def test_only_december(self):
        """只有一个12月"""
        dates = self._make_dates(["2023-12-31"])
        assert yearly_fin_index(dates) == 0

    def test_no_december(self):
        """没有12月"""
        dates = self._make_dates(["2024-03-31", "2024-06-30", "2024-09-30"])
        assert yearly_fin_index(dates) == -1

    def test_empty_array(self):
        """空数组"""
        dates = np.array([], dtype=np.int64)
        assert yearly_fin_index(dates) == -1


class TestHistoricalFundFlow:
    """测试历史资金流向表格"""

    def _date_ns(self, value: str) -> int:
        dt = datetime.datetime.strptime(value, "%Y-%m-%d")
        return int(dt.timestamp() * 1e9)

    def test_build_historical_fund_flow_table(self):
        data = {
            "_DS_FUND_FLOW": {
                "DATE": np.array(
                    [
                        self._date_ns("2026-06-01"),
                        self._date_ns("2026-06-02"),
                    ],
                    dtype=np.int64,
                ),
                "CLOSE": np.array([15.53, 15.49], dtype=np.float64),
                "PCT_CHG": np.array([-0.0208, -0.0026], dtype=np.float64),
                "A_A": np.array([-52399200.0, -153000000.0], dtype=np.float64),
                "A_R": np.array([-0.0271, -0.1045], dtype=np.float64),
                "XL_A": np.array([-111000000.0, -116000000.0], dtype=np.float64),
                "XL_R": np.array([-0.0572, -0.0795], dtype=np.float64),
                "L_A": np.array([58401900.0, -36656100.0], dtype=np.float64),
                "L_R": np.array([0.0302, -0.0251], dtype=np.float64),
                "M_A": np.array([4474600.0, 22523400.0], dtype=np.float64),
                "M_R": np.array([0.0023, 0.0154], dtype=np.float64),
                "S_A": np.array([47924700.0, 130000000.0], dtype=np.float64),
                "S_R": np.array([0.0247, 0.0891], dtype=np.float64),
            }
        }
        fp = StringIO()

        build_historical_fund_flow_data(fp, data)

        output = fp.getvalue()
        assert "## 历史资金流向" in output
        assert "| 日期 | 收盘价 | 涨跌幅 | 主力净流入 | 主力占比 |" in output
        assert "| 2026-06-02 | 15.49 | -0.26% | -1.53亿 | -10.45% |" in output
        assert "| 2026-06-01 | 15.53 | -2.08% | -5239.92万 | -2.71% |" in output

    def test_build_historical_fund_flow_respects_query_date(self):
        data = {
            "QUERY_DATE": "2026-06-01",
            "_DS_FUND_FLOW": {
                "DATE": np.array(
                    [
                        self._date_ns("2026-06-01"),
                        self._date_ns("2026-06-02"),
                    ],
                    dtype=np.int64,
                ),
                "CLOSE": np.array([15.53, 15.49], dtype=np.float64),
                "PCT_CHG": np.array([-0.0208, -0.0026], dtype=np.float64),
            },
        }
        fp = StringIO()

        build_historical_fund_flow_data(fp, data)

        output = fp.getvalue()
        assert "2026-06-01" in output
        assert "2026-06-02" not in output

    @staticmethod
    def _rows(dates: list) -> dict:
        """只填表格真的会读的列。"""
        n = len(dates)
        return {
            "DATE": np.array([
                int(datetime.datetime.strptime(d, "%Y-%m-%d").timestamp() * 1e9) for d in dates
            ], dtype=np.int64),
            "CLOSE": np.full(n, 10.0, dtype=np.float64),
            "PCT_CHG": np.zeros(n, dtype=np.float64),
        }

    @staticmethod
    def _days(n: int, last: str = "2026-06-02") -> list:
        end = datetime.datetime.strptime(last, "%Y-%m-%d")
        return [(end - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
                for i in range(n - 1, -1, -1)]

    def _kline_dates(self, dates: list) -> np.ndarray:
        return np.array([
            int(datetime.datetime.strptime(d, "%Y-%m-%d").timestamp() * 1e9) for d in dates
        ], dtype=np.int64)

    def _render(self, flow_dates, kline_dates, limit, query_date=None):
        data = {
            "_DS_FUND_FLOW": self._rows(flow_dates),
            "DATE": self._kline_dates(kline_dates),
        }
        if query_date:
            data["QUERY_DATE"] = query_date
        fp = StringIO()
        build_historical_fund_flow_data(fp, data, limit=limit)
        return fp.getvalue()

    def test_unpinned_historical_flow_never_renders_future_dates(self, monkeypatch):
        monkeypatch.setattr(
            "finmcp.market_session.now_shanghai",
            lambda: datetime.datetime(2026, 6, 16, 12, 0, tzinfo=datetime.timezone.utc),
        )
        data = {
            "_DS_FUND_FLOW": self._rows(["2026-06-15", "2026-06-16", "2026-06-17"]),
            "DATE": self._kline_dates(["2026-06-15", "2026-06-16"]),
        }
        data["QUERY_DATE"] = "2026-06-16"
        fp = StringIO()
        build_historical_fund_flow_data(fp, data, limit=3)
        output = fp.getvalue()

        assert "2026-06-17" not in output
        assert "2026-06-16" in output

    def test_future_flow_row_is_not_selected_as_latest_without_query_date(self, monkeypatch):
        monkeypatch.setattr(
            "finmcp.market_session.now_shanghai",
            lambda: datetime.datetime(2026, 6, 16, 12, 0, tzinfo=datetime.timezone.utc),
        )
        data = {
            "_DS_FUND_FLOW": self._rows(["2026-06-15", "2026-06-17"]),
            "DATE": self._kline_dates(["2026-06-15", "2026-06-16"]),
        }
        data["QUERY_DATE"] = None
        fp = StringIO()
        build_historical_fund_flow_data(fp, data, limit=1)

        assert "2026-06-17" not in fp.getvalue()
        assert "| 2026-06-15 |" in fp.getvalue()

    def test_short_supply_says_how_many_rows_are_missing(self):
        """上游只给到 1 行、K 线却有 60 个交易日：报告必须自己讲出来，
        不能让读者以为这一行就是 60 行。"""
        kline = self._days(60)

        output = self._render(kline[-1:], kline, limit=60)

        assert "历史资金流向只取到 1/60 个交易日，其余 59 天上游没有返回" in output

    def test_request_smaller_than_history_is_quiet(self):
        """要 5 行、手上 10 行：给全了，一句都不该说。"""
        dates = self._days(10)

        output = self._render(dates, dates, limit=5)

        assert "只取到" not in output
        assert output.count("| 2026-") == 5

    def test_new_stock_with_less_history_than_requested_is_quiet(self):
        """上市只有 20 个交易日、请求 60 行——差额是正当的，不是缺数据。"""
        dates = self._days(20)

        output = self._render(dates, dates, limit=60)

        assert "只取到" not in output

    def test_missing_kline_dates_disables_the_claim(self):
        """没有 K 线就不知道该有几行，宁可不说不写。"""
        data = {"_DS_FUND_FLOW": self._rows(self._days(2))}
        fp = StringIO()

        build_historical_fund_flow_data(fp, data, limit=60)

        assert "只取到" not in fp.getvalue()

    def test_query_date_cutoff_applies_to_the_baseline_too(self):
        """钉日期时基准也只数那天之前，否则会把之后的交易日算进缺口。"""
        kline = self._days(10)                      # 05-24 … 06-02
        up_to_cutoff = [d for d in kline if d <= "2026-05-31"]   # 8 天

        output = self._render(up_to_cutoff[:2], kline, limit=60, query_date="2026-05-31")

        assert "历史资金流向只取到 2/8 个交易日，其余 6 天上游没有返回" in output

    def _two_closes(self, closes: list) -> dict:
        return {
            "DATE": np.array(
                [self._date_ns("2026-06-01"), self._date_ns("2026-06-02")], dtype=np.int64
            ),
            "CLOSE": np.array(closes, dtype=np.float64),
            "PCT_CHG": np.zeros(2, dtype=np.float64),
        }

    @pytest.mark.parametrize("symbol,closes,cells", [
        # 东财资金流接口对 ETF 给的收盘价就是三位小数
        ("SH512480", [1.051, 1.023], ["| 2026-06-01 | 1.051 |", "| 2026-06-02 | 1.023 |"]),
        ("SH600362", [15.53, 15.49], ["| 2026-06-01 | 15.53 |", "| 2026-06-02 | 15.49 |"]),
        ("SH000001", [3345.12, 3351.9], ["| 2026-06-01 | 3345.12 |", "| 2026-06-02 | 3351.90 |"]),
    ])
    def test_close_follows_instrument_tick(self, symbol, closes, cells):
        """收盘价列和 K 线工具同一个判据：ETF 三位，个股与指数两位。"""
        data = {"SYMBOL": symbol, "_DS_FUND_FLOW": self._two_closes(closes)}
        fp = StringIO()

        build_historical_fund_flow_data(fp, data)

        for cell in cells:
            assert cell in fp.getvalue()

    def test_close_precision_falls_back_to_the_passed_symbol(self):
        """raw_data 里没有纠偏后的 SYMBOL 时，按调用方传进来的代码判。"""
        data = {"_DS_FUND_FLOW": self._two_closes([1.051, 1.023])}
        fp = StringIO()

        build_historical_fund_flow_data(fp, data, symbol="SH512480")

        assert "| 2026-06-01 | 1.051 |" in fp.getvalue()


class TestTechnicalTablePrecision:
    """技术指标表：MACD、布林带跟价格同一个位数，KDJ、RSI 固定两位。"""

    @staticmethod
    def _data(symbol: str, close) -> dict:
        start = datetime.datetime(2026, 6, 1)
        close = np.asarray(close, dtype=np.float64)
        return {
            "SYMBOL": symbol,
            "DATE": np.array(
                [int((start + datetime.timedelta(days=i)).timestamp() * 1e9) for i in range(len(close))],
                dtype=np.int64,
            ),
            "CLOSE": close,
            "HIGH": close * 1.01,
            "LOW": close * 0.99,
        }

    @staticmethod
    def _latest(data: dict) -> tuple:
        """最新一行日期之后的 11 个单元格，以及同一天的指标原值。"""
        fp = StringIO()
        research.build_technical_data(fp, data["SYMBOL"], data)
        row = next(line for line in fp.getvalue().splitlines() if line.startswith("| 2026-"))
        cells = [cell.strip() for cell in row.strip().strip("|").split("|")][1:]
        return cells, research.get_technical_indicators(data, days=30, include_derived=False)[0]

    def test_etf_price_scale_columns_keep_third_decimal(self):
        # 一元上下的 ETF：MACD 在 ±0.05 以内，两位小数下 DIF、DEA 常印成同一个数
        data = self._data("SZ159995", np.round(1.0 + 0.05 * np.sin(np.arange(60) / 5), 3))

        cells, raw = self._latest(data)

        assert cells[3:5] == [f"{raw['macd']['dif']:.3f}", f"{raw['macd']['dea']:.3f}"]
        assert cells[8:11] == [f"{raw['bbands'][k]:.3f}" for k in ("upper", "middle", "lower")]
        assert cells[0] == f"{raw['kdj']['k']:.2f}"
        assert cells[5] == f"{raw['rsi']['rsi6']:.2f}"

    def test_stock_columns_stay_two_decimals(self):
        data = self._data("SH600362", np.round(10 + 0.5 * np.sin(np.arange(60) / 5), 2))

        cells, raw = self._latest(data)

        assert cells[3:5] == [f"{raw['macd']['dif']:.2f}", f"{raw['macd']['dea']:.2f}"]
        assert cells[8:11] == [f"{raw['bbands'][k]:.2f}" for k in ("upper", "middle", "lower")]


class TestRealtimeFundFlowTarget:
    """测试实时资金流向抓取目标"""

    def test_market_indices_use_specific_index_code(self):
        data = {"IS_MARKET": True}

        assert get_realtime_fund_flow_target("SH000001", data) == "000001"
        assert get_realtime_fund_flow_target("SZ399001", data) == "399001"
        assert get_realtime_fund_flow_target("SZ399006", data) == "399006"

    def test_indices_without_realtime_page_return_none(self):
        assert get_realtime_fund_flow_target("SH000688", {"IS_MARKET": False}) is None
        assert get_realtime_fund_flow_target("SH000688", {"IS_MARKET": True}) is None

    def test_stock_uses_plain_code(self):
        assert get_realtime_fund_flow_target("SZ300308", {"IS_MARKET": False}) == "300308"

    def test_a_single_index_says_当日_not_今日(self):
        """「今日」在非交易日是假话，改成「当日」——指的是报告开头那个数据日期。

        只换词不删前缀：删了行的形状就变了（`- 今日X净流入` → `- X净流入`），
        下游按标签正则取数的得改结构；换词的话一次替换就全覆盖。
        """
        for code in ("000001", "399001", "399006"):
            assert get_realtime_fund_flow_prefix(code, {"IS_MARKET": True}) == "当日"

    def test_market_page_prefix_keeps_market_label(self):
        assert get_realtime_fund_flow_prefix("dpzjlx", {"IS_MARKET": True}) == "沪深两市"


class TestRealtimeFundFlowFallback:
    """测试实时资金流向 API fallback"""

    @staticmethod
    def _date_ns(date_str: str) -> int:
        dt = datetime.datetime.strptime(date_str, "%Y-%m-%d")
        return int(dt.timestamp() * 1e9)

    def test_api_fallback_requires_latest_row_to_be_today(self):
        data = {
            "_DS_FUND_FLOW": {
                "DATE": np.array([self._date_ns("2026-07-05")], dtype=np.int64),
            }
        }

        assert has_today_fund_flow_from_api(data, datetime.date(2026, 7, 6)) is False

        data["_DS_FUND_FLOW"]["DATE"] = np.array(
            [self._date_ns("2026-07-06")], dtype=np.int64
        )
        assert has_today_fund_flow_from_api(data, datetime.date(2026, 7, 6)) is True

    def test_api_fallback_prints_existing_fund_flow_fields(self):
        data = {
            "_DS_FUND_FLOW": {
                "DATE": np.array([self._date_ns("2026-07-06")], dtype=np.int64),
            },
            "A_A": np.array([123456789.0], dtype=np.float64),
            "A_R": np.array([0.1234], dtype=np.float64),
        }
        fp = StringIO()

        printed = print_api_fund_flow_if_today(fp, data, datetime.date(2026, 7, 6))

        assert printed is True
        assert "当日主力净流入: 1.23亿" in fp.getvalue()
        assert "今日" not in fp.getvalue()
        assert "主力净占比: 12.34%" in fp.getvalue()

    def test_realtime_zero_values_are_treated_as_empty(self):
        assert has_realtime_fund_flow_values({"主力净流入": "0.00万"}) is False
        assert has_realtime_fund_flow_values({"主力净流入": "1.23亿"}) is True


class TestComputeKDJ:
    """测试 compute_kdj 函数"""

    def test_basic_calculation(self):
        """基本计算测试"""
        # 创建简单的价格数据
        close = np.array(
            [10, 11, 12, 11, 13, 14, 13, 15, 16, 15], dtype=np.float64
        )
        high = np.array(
            [10.5, 11.5, 12.5, 11.5, 13.5, 14.5, 13.5, 15.5, 16.5, 15.5],
            dtype=np.float64,
        )
        low = np.array(
            [9.5, 10.5, 11.5, 10.5, 12.5, 13.5, 12.5, 14.5, 15.5, 14.5],
            dtype=np.float64,
        )

        k, d, j = compute_kdj(close, high, low)

        # 验证返回值形状
        assert len(k) == len(close)
        assert len(d) == len(close)
        assert len(j) == len(close)

        # 验证 J = 3*K - 2*D
        np.testing.assert_array_almost_equal(j, 3 * k - 2 * d)

    def test_kdj_range(self):
        """KD 值应该在 0-100 范围内（大部分情况）"""
        np.random.seed(42)
        close = np.cumsum(np.random.randn(100)) + 100
        close = close.astype(np.float64)
        high = (close + np.abs(np.random.randn(100))).astype(np.float64)
        low = (close - np.abs(np.random.randn(100))).astype(np.float64)

        k, d, j = compute_kdj(close, high, low)

        # 跳过 NaN 值
        valid_k = k[~np.isnan(k)]
        valid_d = d[~np.isnan(d)]

        assert valid_k.min() >= 0
        assert valid_k.max() <= 100
        assert valid_d.min() >= 0
        assert valid_d.max() <= 100

    def test_custom_parameters(self):
        """自定义参数"""
        close = np.arange(20, dtype=np.float64) + 100
        high = close + 1
        low = close - 1

        k, d, j = compute_kdj(close, high, low, n=5, m1=2, m2=2)

        assert len(k) == 20
        assert len(d) == 20
        assert len(j) == 20


class TestComputeMACD:
    """测试 compute_macd 函数"""

    def test_basic_calculation(self):
        """基本计算测试"""
        close = np.array(
            [10, 11, 12, 11, 13, 14, 13, 15, 16, 15] * 5, dtype=np.float64
        )

        dif, dea = compute_macd(close)

        # 验证返回值形状
        assert len(dif) == len(close)
        assert len(dea) == len(close)

    def test_custom_periods(self):
        """自定义周期参数"""
        close = np.arange(100, dtype=np.float64) + 100

        dif, dea = compute_macd(close, fast=5, slow=10, signal=3)

        assert len(dif) == len(close)
        assert len(dea) == len(close)

    def test_uptrend(self):
        """上升趋势中 DIF 应该为正"""
        close = np.arange(100, dtype=np.float64) + 10

        dif, dea = compute_macd(close)

        # 在上升趋势的后半段，DIF 应该为正
        valid_dif = dif[~np.isnan(dif)]
        assert valid_dif[-1] > 0

    def test_downtrend(self):
        """下降趋势中 DIF 应该为负"""
        close = (100 - np.arange(100)).astype(np.float64)

        dif, dea = compute_macd(close)

        # 在下降趋势的后半段，DIF 应该为负
        valid_dif = dif[~np.isnan(dif)]
        assert valid_dif[-1] < 0


def _ns(year: int, month: int, day: int) -> int:
    return int(datetime.datetime(year, month, day).timestamp() * 1e9)


def _finance_dataset() -> tuple:
    """两个年度报告期，够 build_financial_data 输出一行。"""
    return (
        {
            "DATE": np.array([_ns(2024, 12, 31), _ns(2025, 12, 31)]),
            "MR": np.array([73.75e8, 90.07e8]),
            "NP": np.array([21.90e8, 26.18e8]),
            "EPS": np.array([1.14, 1.37]),
            "NAVPS": np.array([10.37, 11.30]),
            "ROE": np.array([0.1150, 0.1262]),
        },
        "1q",
    )


class TestPriceToBook:
    """市净率取值优先级。

    数值取自 2026-09-03 的 SZ300408：数据源口径 9.78 = 总市值 2214.56 亿 /
    归母净资产 226.44 亿；回退口径 9.38 = 110.910 / 每股净资产 11.82。两者相差
    的正好是最新总股本 19.97 亿股与报告期末股本 19.16 亿股之比。
    """

    def _data(self, **overrides) -> dict:
        data = {
            "SYMBOL": "SZ300408",
            "NAME": "三环集团",
            "DATE": np.array([_ns(2026, 9, 3)]),
            "CLOSE2": np.array([110.910]),
            "TCAP": np.array([19.9672e8]),
            "NAVPS": np.array([11.82]),
            "_DS_FINANCE": _finance_dataset(),
        }
        data.update(overrides)
        return data

    def _pb_line(self, data: dict) -> str:
        fp = StringIO()
        build_basic_data(fp, "SZ300408", data)
        lines = [line for line in fp.getvalue().splitlines() if "市净率" in line]
        return lines[0] if lines else ""

    def test_source_value_wins(self):
        assert self._pb_line(self._data(PB=np.array([9.78]))) == "- 市净率: 9.78"

    def test_falls_back_when_the_realtime_source_failed(self):
        """实时行情失败时 PB 为 0，仍要出数而不是丢字段。"""
        assert self._pb_line(self._data(PB=np.array([0.0]))) == "- 市净率: 9.38"

    def test_falls_back_when_the_source_omits_the_field(self):
        assert self._pb_line(self._data()) == "- 市净率: 9.38"

    def test_omitted_when_neither_is_available(self):
        data = self._data(PB=np.array([0.0]), NAVPS=np.array([0.0]))
        assert self._pb_line(data) == ""


class TestStaticPriceEarnings:
    """静态市盈率只在**真的拿到年度净利润**时才打印。

    分母来自财务数据（`_DS_FINANCE` 的 NP + 最新年度期），分子来自实时行情，所以
    财务源挂掉时这一维是"没有分母"，不是"分母为 0"。退化成分母 0 会算出 ``inf``
    并照样打印，而契约按"标记在=拿到了"记分——一个假数字把整条财务链的故障藏住了
    （2026-09-20 注入同花顺失败实测到）。
    """

    def _data(self, **overrides) -> dict:
        data = {
            "SYMBOL": "SZ300408",
            "NAME": "三环集团",
            "DATE": np.array([_ns(2026, 9, 3)]),
            "CLOSE2": np.array([110.910]),
            "TCAP": np.array([19.9672e8]),
            # to_dict 把财务数组同时摊在顶层和 _DS_FINANCE 里，顶层那份是这一维的取值，
            # _DS_FINANCE 只提供"最新年度期"的索引（见 base.py:151-152 与 :181-182）。
            "NP": np.array([21.90e8, 26.18e8]),
            "_DS_FINANCE": _finance_dataset(),
        }
        data.update(overrides)
        return data

    def _pe_line(self, data: dict) -> str:
        fp = StringIO()
        build_basic_data(fp, "SZ300408", data)
        lines = [line for line in fp.getvalue().splitlines() if "市盈率(静)" in line]
        return lines[0] if lines else ""

    def test_source_value_wins(self):
        assert self._pe_line(self._data()) == "- 市盈率(静): 84.59"

    def test_no_annual_period_leaves_the_dimension_out_instead_of_inf(self):
        """财务源没给数据：这一维缺席，不是一行 inf。"""
        without_dataset = {k: v for k, v in self._data().items() if k != "_DS_FINANCE"}
        for data in (
            without_dataset,
            self._data(NP=np.array([])),
            self._data(NP=np.array([21.90e8])),          # 只有报告期，没有年度期
        ):
            assert self._pe_line(data) == ""

    def test_zero_profit_is_not_printable_either(self):
        assert self._pe_line(self._data(NP=np.array([21.90e8, 0.0]))) == ""

    def test_a_loss_still_prints_its_negative_multiple(self):
        """亏损公司有真实的静态市盈率口径，不能连带屏蔽掉。"""
        assert self._pe_line(self._data(NP=np.array([21.90e8, -26.18e8]))) == \
            "- 市盈率(静): -84.59"


@pytest.mark.parametrize(('value', 'expected'), [(-22.51, '-22.51'), (15.36, '15.36'),
                                                (0, None), (np.nan, None), (np.inf, None),
                                                (-np.inf, None)])
def test_dynamic_pe_preserves_finite_values_without_static_pe_inputs(value, expected):
    fp = StringIO()
    build_basic_data(fp, 'SZ002068', {
        'NAME': '黑猫股份', 'DATE': np.array([_ns(2026, 12, 15)]),
        'PE_TTM': np.array([value]),
    })
    lines = [line for line in fp.getvalue().splitlines() if line.startswith('- 市盈率(动):')]
    assert lines == ([] if expected is None else [f'- 市盈率(动): {expected}'])


@pytest.mark.parametrize(('day', 'sectors', 'expected'), [
    (26, [], None),
    (27, [], '行业（GB/T 4754-2017 C39）：计算机、通信和其他电子设备制造业'),
    (27, ['已有标签'], '已有标签'),
])
def test_disclosed_industry_fills_only_a_dated_sector_gap(day, sectors, expected):
    fp = StringIO()
    build_basic_data(fp, 'SH688825', {
        'NAME': '长鑫科技', 'DATE': np.array([_ns(2026, 7, day)]), 'SECTOR': sectors,
    })
    lines = [line for line in fp.getvalue().splitlines() if line.startswith('- 行业概念:')]
    assert lines == ([] if expected is None else [f'- 行业概念: {expected}'])


class TestFinancialSectionSymbolCorrection:
    """交易所前缀写错时不能静默丢掉财务数据段。

    2026-09-03 查 SH300408（三环集团实为深市）时，数据源把代码纠正成 SZ300408，
    基本数据段用的是纠正后的值，但 build_financial_data 用的还是入参，
    is_stock("SH300408") 为假，整段财务数据无声消失。
    """

    def _has_section(self, passed_symbol: str, resolved_symbol: str) -> bool:
        fp = StringIO()
        build_financial_data(
            fp,
            passed_symbol,
            {"SYMBOL": resolved_symbol, "_DS_FINANCE": _finance_dataset()},
        )
        return "# 财务数据" in fp.getvalue()

    def test_wrong_prefix_still_renders(self):
        assert self._has_section("SH300408", "SZ300408") is True

    def test_correct_prefix_unchanged(self):
        assert self._has_section("SZ300408", "SZ300408") is True

    def test_index_still_has_no_financial_section(self):
        assert self._has_section("SH000001", "SH000001") is False


class TestEmptyRealtimeFundFlowIsNotZero:
    """浏览器抓到页面但十档全是占位符时，不能渲染成一栏 0。

    2026-09-04 10:19 的实测：历史表 120 行、今日一栏全 0。原来的分支在
    "浏览器没值 且 接口也没有今日数据" 时会落回去打印占位符，等于声称今日
    主力净流入为零，而实际是没拿到。
    """

    def _data(self):
        return {
            "SYMBOL": "SZ300408",
            "DATE": np.array([_ns(2026, 9, 4)]),
            "CLOSE": np.array([111.08]),
            "CLOSE2": np.array([111.08]),
            "OPEN": np.array([113.51]),
            "HIGH": np.array([115.32]),
            "LOW": np.array([110.80]),
            "VOLUME": np.array([119881.0]),
            "AMOUNT": np.array([1.355e9]),
        }

    async def _render(self, monkeypatch, browser_result):
        import json as json_module

        import finmcp.research as research

        async def fake_get_fund_flow(codes, **kwargs):
            return json_module.dumps({codes[0]: browser_result}, ensure_ascii=False)

        monkeypatch.setattr(research, "get_fund_flow", fake_get_fund_flow)
        monkeypatch.setattr(
            research, "is_realtime_fund_flow_window", lambda now=None: True
        )
        fp = StringIO()
        await research.build_trading_data(fp, "SZ300408", self._data())
        return fp.getvalue()

    @pytest.mark.asyncio
    async def test_placeholder_amounts_report_unavailable(self, monkeypatch):
        empty = {
            "标的名称": "三环集团(300408)",
            "主力净流入": "0", "主力净比(%)": 0.0,
            "超大单净流入": "0", "超大单净比(%)": 0.0,
            "大单净流入": "0", "大单净比(%)": 0.0,
            "中单净流入": "0", "中单净比(%)": 0.0,
            "小单净流入": "0", "小单净比(%)": 0.0,
        }

        output = await self._render(monkeypatch, empty)

        assert "盘中实时数据暂时不可用" in output
        assert "今日主力净流入: 0" not in output

    @pytest.mark.asyncio
    async def test_real_values_are_still_rendered(self, monkeypatch):
        """有值时行为不变。"""
        live = {
            "标的名称": "三环集团(300408)",
            "主力净流入": "1.0477亿", "主力净比(%)": 3.37,
            "超大单净流入": "-4725.87万", "超大单净比(%)": -1.0,
            "大单净流入": "2.06亿", "大单净比(%)": 4.37,
            "中单净流入": "-8426.28万", "中单净比(%)": -1.79,
            "小单净流入": "-7447.11万", "小单净比(%)": -1.58,
        }

        output = await self._render(monkeypatch, live)

        assert "标的名称: 三环集团(300408)" in output
        assert "1.0477亿" in output
        assert "3.37%" in output


# --- 资金流日期和数据日期不一致时要说出来 --------------------------------------
#
# 报告只写一个「数据日期」，资金流那段没有自己的日期。东财的资金流历史偶尔比 K 线
# 晚一个交易日，不说出来读者无从察觉——所以走 warnings。


def _data(kline_day: str, flow_day: str | None):
    def ns(day):
        return int(datetime.datetime.strptime(day, "%Y-%m-%d").timestamp() * 1e9)

    out = {"DATE": np.array([ns(kline_day)], dtype=np.int64)}
    if flow_day:
        out["_DS_FUND_FLOW"] = {"DATE": np.array([ns(flow_day)], dtype=np.int64)}
    return out


def test_no_lag_when_the_two_dates_agree():
    assert research.fund_flow_lag(_data("2026-09-04", "2026-09-04")) is None


def test_a_lag_is_reported_with_both_dates():
    lag = research.fund_flow_lag(_data("2026-09-04", "2026-09-03"))
    assert lag == (datetime.date(2026, 9, 3), datetime.date(2026, 9, 4))


def test_a_lead_is_also_reported(monkeypatch):
    """资金流比 K 线新也是不一致——那是 K 线那一路旧了（兜底源滞后）。"""
    monkeypatch.setattr(research, "is_realtime_fund_flow_window", lambda now=None: False)
    lag = research.fund_flow_lag(_data("2026-09-03", "2026-09-04"))
    assert lag == (datetime.date(2026, 9, 4), datetime.date(2026, 9, 3))


@pytest.mark.parametrize("flow_day,kline_day", [
    ("2026-09-21", "2026-08-28"),   # 帧止于今天、钉 08-28：898c17b 误报的形态
    ("2026-08-27", "2026-08-28"),   # 帧比钉的那天还旧：同样归精确命中管
])
def test_pinned_queries_never_report_a_lag(flow_day, kline_day):
    """钉日期查询不算滞后：数据日期就是钉的那一天（K 线按它裁剪），资金流帧
    延伸到今天是常态；钉住那天的数据一致性由精确命中判据管，不叠第二道。"""
    data = _data(kline_day, flow_day)
    data["IS_HISTORICAL_QUERY"] = True
    assert research.fund_flow_lag(data) is None


def _flow_data(kline_day: str, flow_day: str):
    """kline 日期 + 资金流日期 + 五档字段都齐的渲染输入。"""
    out = _data(kline_day, flow_day)
    for field in ("A", "XL", "L", "M", "S"):
        out[f"{field}_A"] = np.array([100.0])
        out[f"{field}_R"] = np.array([0.01])
    return out


def test_fund_flow_lines_dropped_when_the_flow_lags_the_data_date():
    """资金流最后一行和数据日期不是同一天：一行都不印，走降级文案。

    印出来就是滞后数据配新日期——读者只看得到开头那一个日期，无从察觉。
    """
    buf = StringIO()
    ok = research._print_fund_flow_lines(buf, _flow_data("2026-09-04", "2026-09-03"))
    assert ok is False
    assert buf.getvalue() == ""


def test_fund_flow_lines_print_when_the_dates_agree():
    buf = StringIO()
    ok = research._print_fund_flow_lines(buf, _flow_data("2026-09-04", "2026-09-04"))
    assert ok is True
    assert "当日主力净流入" in buf.getvalue()


def test_fund_flow_lines_skip_the_date_check_for_pinned_queries():
    """钉日期查询的字段已被换成钉住那一行的值，帧最后一行不是它的判定基准。"""
    data = _flow_data("2026-09-04", "2026-09-03")
    data["IS_HISTORICAL_QUERY"] = True
    buf = StringIO()
    ok = research._print_fund_flow_lines(buf, data)
    assert ok is True


def test_no_lag_without_fund_flow_history():
    """科创50 这类标的本来就没有资金流，别报成滞后。"""
    assert research.fund_flow_lag(_data("2026-09-04", None)) is None


def test_no_lag_intraday(monkeypatch):
    """盘中资金流走实时抓取，本来就是当天的，不该判成滞后。"""
    monkeypatch.setattr(research, "is_realtime_fund_flow_window", lambda now=None: True)
    assert research.fund_flow_lag(_data("2026-09-04", "2026-09-03")) is None


def test_the_heading_carries_no_date():
    """日期只在报告开头写一次。两处写同一个日期是冗余，不一致时靠 warning 提示。"""
    src = (pathlib.Path(research.__file__)).read_text(encoding="utf-8")
    assert 'print("## 资金流向", file=fp)' in src
    assert "## 资金流向（" not in src


class TestSelectFundFlowRowForQueryDate:
    """钉日期查询的"当日"资金流选行。

    起因：字段在取数层一律取帧最后一行（今天），钉日期查询展示它会张冠李戴，
    于是渲染层曾经整段不给。选行之后，钉住日期那一行本来就在历史帧里，直接
    展示真数据；帧里没有那一天（非交易日等）才退回降级文案。
    """

    def _date_ns(self, value: str) -> int:
        dt = datetime.datetime.strptime(value, "%Y-%m-%d")
        return int(dt.timestamp() * 1e9)

    def _history(self) -> dict:
        return {
            "DATE": np.array(
                [self._date_ns("2026-08-26"), self._date_ns("2026-08-27")],
                dtype=np.int64,
            ),
            "A_A": np.array([-93699300.0, 54376549.0], dtype=np.float64),
            "A_R": np.array([-0.0596, 0.0364], dtype=np.float64),
            "S_A": np.array([29752400.0, -59968832.0], dtype=np.float64),
            "S_R": np.array([0.0199, -0.0401], dtype=np.float64),
        }

    def test_the_query_dates_row_is_selected(self):
        data = {"QUERY_DATE": "2026-08-27", "_DS_FUND_FLOW": self._history()}
        research._select_fund_flow_row_for_query_date(data, data["QUERY_DATE"])
        assert data["A_A"] == np.array([54376549.0])
        assert data["A_R"] == np.array([0.0364])
        assert data["S_A"] == np.array([-59968832.0])

    def test_fields_not_in_the_frame_are_left_absent(self):
        data = {"QUERY_DATE": "2026-08-27", "_DS_FUND_FLOW": self._history()}
        research._select_fund_flow_row_for_query_date(data, data["QUERY_DATE"])
        # 历史帧里没有的键不该被造出来
        assert "XL_A" not in data and "L_R" not in data

    def test_a_date_outside_the_frame_clears_latest_values(self):
        """精确匹配不到时不能留下最新资金流冒充历史数据。"""
        data = {"QUERY_DATE": "2026-08-30", "_DS_FUND_FLOW": self._history(),
                "A_A": np.array([12345.0])}
        research._select_fund_flow_row_for_query_date(data, data["QUERY_DATE"])
        assert "A_A" not in data

    def test_a_complete_frame_missing_the_day_stops_the_chain_without_lying(self):
        """源自称全份 → 取数链就此停止（不再为谁都给不出的那天付网关）；但停止不能变成假数。

        这是一个跨层契约，两半各在一层：``satisfies()`` 对 complete 帧短路省积分，
        当日那五行靠"先清除、再精确选行"兜住"没有这天就没有数"。任何一半被单独
        "优化"掉，表现都是一份开头写着 08-30、资金流却是 08-27 的报告。
        """
        # 完整历史可以停链；只有日期而缺资金流字段的表仍应继续补齐。
        dates = ["2026-08-26", "2026-08-27"]
        frame = pd.DataFrame({"日期": dates})
        history = fund_flow_source.FundFlowHistory(frame=frame, complete=True)
        need = fund_flow_source.FundFlowNeed(history_rows=60, pinned_date="2026-08-30")
        assert not fund_flow_source.satisfies(history, need)
        for column in fund_flow_source.FUND_FLOW_COLUMNS[1:]:
            frame[column] = 0.0
        assert fund_flow_source.satisfies(history, need) is True     # 停链，省一次网关
        data = {"QUERY_DATE": "2026-08-30", "IS_HISTORICAL_QUERY": True,
                "_DS_FUND_FLOW": self._history(),
                "A_A": np.array([12345.0]), "A_R": np.array([0.1234])}
        research._select_fund_flow_row_for_query_date(data, data["QUERY_DATE"])
        buf = StringIO()
        assert research._print_fund_flow_lines(buf, data) is False
        assert buf.getvalue() == ""

    def test_without_fund_flow_history_clears_latest_values(self):
        data = {"QUERY_DATE": "2026-08-27", "A_A": np.array([12345.0])}
        research._select_fund_flow_row_for_query_date(data, data["QUERY_DATE"])
        assert "A_A" not in data

    @pytest.mark.parametrize("query_date", ["", None, "不是日期", "2026-13-45"])
    def test_no_path_returns_before_clearing(self, query_date):
        """清除必须发生在**任何**提前返回之前。

        这一条守的是这个函数的形状而不是某个场景：原来的 bug 就是"掏不到日期就
        原样返回"，把取数层写入的最新资金流留在了钉日期的报告里。只要还有一条
        路径能在清除之前返回，那个 bug 就能从别的入口复活。
        """
        data = {"A_A": np.array([12345.0]), "A_R": np.array([9.9]),
                "S_A": np.array([1.0]), "S_R": np.array([1.0]),
                "_DS_FUND_FLOW": self._history()}
        research._select_fund_flow_row_for_query_date(data, query_date)
        assert not any(field in data for field in ("A_A", "A_R", "S_A", "S_R"))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("case", ["outside", "missing", "empty", "partial", "matched", "realtime"])
    async def test_load_and_render_do_not_mix_fund_flow_dates(self, monkeypatch, case):
        history = self._history()
        data = {
            "DATE": np.array([self._date_ns("2026-08-27")]),
            "CLOSE": np.array([10.0]),
            "_DS_FUND_FLOW": history,
        }
        # 模拟取数层已经写入五档最新资金流，检验整个加载到渲染路径。
        for prefix in ("A", "XL", "L", "M", "S"):
            data[prefix + "_A"] = np.array([123450000.0])
            data[prefix + "_R"] = np.array([0.12])
        if case == "missing":
            data.pop("_DS_FUND_FLOW")
        elif case == "empty":
            history["DATE"] = np.array([], dtype=np.int64)
        elif case == "partial":
            # 金额有历史行，但占比只有前一行，不能混用最新占比。
            history["A_R"] = history["A_R"][:1]

        async def fake_load(*args, **kwargs):
            return data

        monkeypatch.setattr(research, "load_data_msd", fake_load)
        query = None if case == "realtime" else "2026-08-30" if case == "outside" else "2026-08-27"
        loaded = await research.load_raw_data("SH600000", query)
        fp = StringIO()
        await build_trading_data(fp, "SH600000", loaded)
        text = fp.getvalue()
        if case == "realtime":
            assert "当日主力净流入: 1.23亿  主力净占比: 12.00%" in text
        else:
            assert "1.23亿" not in text
            assert "12.00%" not in text
            if case in {"outside", "missing", "empty"}:
                assert "指定日期查询暂不展示实时资金流向" in text
                assert "当日主力净流入" not in text
            else:
                assert "当日小单净流入: -5996.88万  小单净占比: -4.01%" in text
                if case == "partial":
                    assert "当日主力净流入" not in text
                else:
                    assert "当日主力净流入: 5437.65万  主力净占比: 3.64%" in text

    def test_rendered_day_line_matches_the_history_table_row(self):
        """一致性验证：选行渲染出的"当日"行必须和同报告的历史表格该行逐字同值。

        值取 SH600489 2026-08-27 前后的真实量级；渲染入口和
        ``build_historical_fund_flow_data`` 是同一个上游帧。
        """
        data = {
            "QUERY_DATE": "2026-08-27",
            "_DS_FUND_FLOW": self._history(),
        }
        research._select_fund_flow_row_for_query_date(data, data["QUERY_DATE"])
        day_fp = StringIO()
        assert research._print_fund_flow_lines(day_fp, data) is True
        day_text = day_fp.getvalue()
        assert "- 当日主力净流入: 5437.65万  主力净占比: 3.64%" in day_text
        assert "- 当日小单净流入: -5996.88万  小单净占比: -4.01%" in day_text

        table_fp = StringIO()
        build_historical_fund_flow_data(table_fp, data)
        table_text = table_fp.getvalue()
        assert "| 2026-08-27 |" in table_text and "5437.65万" in table_text
        assert "-4.01%" in table_text  # 小单占比：当日行与表格行同源同值


def test_nan_tiers_are_dropped_not_printed():
    """部分帧（停牌/占位/今日栏部分有值）的缺档是 NaN：跳过，不印 nan万/nan%。

    NaN 印出来是假数字，report_contract 还按"标记在"记成拿到了——缺口被盖住。
    """
    data = _flow_data("2026-09-04", "2026-09-04")
    data["M_A"] = np.array([np.nan])
    data["M_R"] = np.array([np.nan])
    buf = StringIO()
    ok = research._print_fund_flow_lines(buf, data)
    assert ok is True                       # 真拿到的三档照印
    assert "当日中单净流入" not in buf.getvalue()   # 缺档不印
    assert "nan" not in buf.getvalue()


def test_all_nan_tiers_look_like_missing_not_zero():
    """五档全 NaN（纯占位）：整个段落如实说没有，不是"今日为零"。"""
    data = _flow_data("2026-09-04", "2026-09-04")
    for field in ("A", "XL", "L", "M", "S"):
        data[f"{field}_A"] = np.array([np.nan])
        data[f"{field}_R"] = np.array([np.nan])
    buf = StringIO()
    assert research._print_fund_flow_lines(buf, data) is False
    assert buf.getvalue() == ""


def test_missing_tiers_names_only_the_nan_ones():
    """部分缺：报出缺的那几档；完好/全缺/字段不存在都不报。"""
    data = _flow_data("2026-09-04", "2026-09-04")
    data["M_A"] = np.array([np.nan])
    data["S_A"] = np.array([np.nan])
    data["S_R"] = np.array([np.nan])
    assert research.fund_flow_missing_tiers(data) == ["中单", "小单"]

    assert research.fund_flow_missing_tiers(_flow_data("2026-09-04", "2026-09-04")) == []

    all_nan = _flow_data("2026-09-04", "2026-09-04")
    for field in ("A", "XL", "L", "M", "S"):
        all_nan[f"{field}_A"] = np.array([np.nan])
    assert research.fund_flow_missing_tiers(all_nan) == []  # 全缺由"暂无"表达

    assert research.fund_flow_missing_tiers({}) == []       # 这一维本来就没有



def test_missing_tiers_reuses_the_render_judgment():
    """空数组/`build_fund_flow` 判不出来的才算缺——不再另数一套 NaN。

    旧判据把"空数组"当存在：正文一行没印（返回"暂无"），warnings 却声称
    "已给出 4 档"。现在缺档 = 渲染判定印不出来的那些。
    """
    data = _flow_data("2026-09-04", "2026-09-04")
    # 四档字段是空数组 + 中单 NaN：正文印 0 行
    for fid in ("A", "XL", "L", "S"):
        data[f"{fid}_A"] = np.array([])
        data[f"{fid}_R"] = np.array([])
    data["M_A"] = np.array([np.nan])
    data["M_R"] = np.array([np.nan])
    assert research._print_fund_flow_lines(StringIO(), data) is False
    assert research.fund_flow_missing_tiers(data) == []  # 不再误报"已给出 4 档"

    # 正常部分缺：3 真 2 NaN → 缺 [中单, 小单]
    data2 = _flow_data("2026-09-04", "2026-09-04")
    data2["M_A"] = np.array([np.nan])
    data2["S_A"] = np.array([np.nan])
    data2["S_R"] = np.array([np.nan])
    assert research.fund_flow_missing_tiers(data2) == ["中单", "小单"]


def test_partial_tiers_leave_a_degraded_note_in_the_body():
    """部分缺档要在正文留降级注记：不然发布闸门的可用率矩阵照样给满分。"""
    data = _flow_data("2026-09-04", "2026-09-04")
    data["M_A"] = np.array([np.nan])
    data["S_R"] = np.array([np.nan])
    buf = StringIO()
    research._print_fund_flow_lines(buf, data)
    body = buf.getvalue()
    assert "当日资金流只取到部分档：缺 中单、小单" in body
    from finmcp.report_contract import degraded_in
    assert "当日资金流只取到部分档" in degraded_in(body)
