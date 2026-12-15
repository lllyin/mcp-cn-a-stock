"""scripts/verify_release.py 自己的逻辑。

这层是给别的改动兜底的，它自己判错了比没有更糟——会给出"一致"的假保证。所以
解析、钉日期、归并、降级这几处都要有测试。
"""

import importlib.util
import os
import re
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "verify_release", Path(__file__).resolve().parents[1] / "scripts" / "verify_release.py"
)
verify = importlib.util.module_from_spec(_SPEC)
sys.modules["verify_release"] = verify
_SPEC.loader.exec_module(verify)


def _archive(command: str, body: str, captured: str = "2026-08-21 20:02:48") -> str:
    return "\n".join(
        [
            "# mcporter call cn-stock brief",
            "",
            f"- 查询时间：{captured}",
            "- 状态：SUCCESS",
            f"- 命令：export MCPORTER_CONFIG=/root/x.json && mcporter call cn-stock {command}",
            "- 退出码：0",
            "",
            "## 原始返回",
            "",
            body,
            "",
        ]
    )


def _index_report(fund_flow: str = "- 沪深两市主力净流入: 106.6445亿  主力净占比: 0.33%") -> str:
    """一份形状完整的指数 brief。指数没有市值、市盈率和换手率，本来就该缺。"""
    return "\n".join(
        [
            "# 基本数据",
            "",
            "- 股票代码: SH000001",
            "- 股票名称: 上证指数",
            "- 数据日期: 2026-06-12",
            "",
            "# 交易数据",
            "",
            "## 价格",
            "- 当日: 4031.510 开盘: 4017.860 最高: 4060.270 最低: 4008.180",
            "",
            "## 涨跌幅",
            "- 当日: 0.35%",
            "",
            "## 振幅",
            "- 当日: 1.29%",
            "",
            "## 成交量(万手)",
            "- 当日: 51677.75",
            "",
            "## 成交额(亿)",
            "- 当日: 7284.06",
            "",
            "## 资金流向",
            fund_flow,
            "",
        ]
    )


class TestArchiveParsing:
    def test_the_command_line_wins_over_the_title(self, tmp_path):
        """标题也长得像调用，但它不带参数——匹配上去会得到一个没有 symbol 的空调用。"""
        path = tmp_path / "a.md"
        path.write_text(
            _archive("brief symbol=SH600519 date=2026-08-20", "{}"), encoding="utf-8"
        )
        baseline = verify.load_baseline(path)
        assert baseline.spec.tool == "brief"
        assert baseline.spec.args == {"symbol": "SH600519", "date": "2026-08-20"}

    def test_a_file_without_a_command_is_not_a_baseline(self, tmp_path):
        path = tmp_path / "a.md"
        path.write_text("# 随便什么\n\n## 原始返回\n\n{}\n", encoding="utf-8")
        assert verify.load_baseline(path) is None

    def test_truncated_json_is_skipped_rather_than_compared(self, tmp_path):
        """归档按大小截断过。当文本比对只会得到满屏噪音。"""
        path = tmp_path / "a.md"
        path.write_text(
            _archive("tech symbol=SH600519 days=30", '{"reports": {"SH600519": {"a": 1'),
            encoding="utf-8",
        )
        baseline = verify.load_baseline(path)
        assert baseline.replay_spec is None
        assert "截断" in baseline.skip_reason


class TestDatePinning:
    def test_a_command_without_a_date_is_pinned_from_the_report(self, tmp_path):
        path = tmp_path / "a.md"
        path.write_text(
            _archive(
                "brief symbol=SH600519",
                '{"reports": {"SH600519": "# 基本数据\\n- 数据日期: 2026-08-20\\n"}}',
            ),
            encoding="utf-8",
        )
        baseline = verify.load_baseline(path)
        assert baseline.replay_spec.args["date"] == "2026-08-20"
        assert baseline.date_added

    def test_conflicting_report_dates_cannot_be_pinned(self, tmp_path):
        path = tmp_path / "a.md"
        path.write_text(
            _archive(
                "brief symbol=SH600519,SZ000333",
                '{"reports": {"SH600519": "- 数据日期: 2026-08-20\\n",'
                ' "SZ000333": "- 数据日期: 2026-08-19\\n"}}',
            ),
            encoding="utf-8",
        )
        baseline = verify.load_baseline(path)
        assert baseline.replay_spec is None
        assert "不唯一" in baseline.skip_reason

    def test_market_breadth_is_never_replayable(self, tmp_path):
        path = tmp_path / "a.md"
        path.write_text(_archive("market_breadth ", '{"up_count": 1}'), encoding="utf-8")
        baseline = verify.load_baseline(path)
        assert baseline.replay_spec is None

    def test_market_events_is_checked_live_instead_of_replayed(self, tmp_path):
        path = tmp_path / "events.md"
        path.write_text(
            _archive(
                "market_events date=2026-08-24 sources=limit_up",
                '{"events": [{"symbol": "SH600001"}]}',
            ),
            encoding="utf-8",
        )
        baseline = verify.load_baseline(path)
        assert baseline.replay_spec is None
        assert "实时非空搜索" in baseline.skip_reason

    def test_an_intraday_capture_is_flagged(self, tmp_path):
        """盘中抓的归档，当日 bar 还没定盘，数值差异说明不了任何事。"""
        path = tmp_path / "a.md"
        path.write_text(
            _archive(
                "brief symbol=SH600519",
                '{"reports": {"SH600519": "- 数据日期: 2026-06-15\\n"}}',
                captured="2026-06-15 10:35:35",
            ),
            encoding="utf-8",
        )
        assert verify.load_baseline(path).intraday_capture

    def test_a_capture_after_the_close_is_not_flagged(self, tmp_path):
        path = tmp_path / "a.md"
        path.write_text(
            _archive(
                "brief symbol=SH600519",
                '{"reports": {"SH600519": "- 数据日期: 2026-06-15\\n"}}',
                captured="2026-06-15 15:33:15",
            ),
            encoding="utf-8",
        )
        assert not verify.load_baseline(path).intraday_capture


class TestDocumentDiff:
    def test_identical_documents_are_clean(self):
        text = "# 基本数据\n- 总市值: 1亿\n"
        assert verify.compare_documents(text, text, "x").clean

    def test_same_named_lines_in_different_sections_stay_apart(self):
        """`- 当日` 在 brief 里出现六次，不带段落名会被并成一条，旧新都取第一个。"""
        old = "## 价格\n- 当日: 10.0\n## 振幅\n- 当日: 1.0%\n"
        new = "## 价格\n- 当日: 10.0\n## 振幅\n- 当日: 2.0%\n"
        diff = verify.compare_documents(old, new, "x")
        assert [(d.kind, d.key, d.old, d.new) for d in diff.diffs] == [
            ("值变化", "振幅 › - 当日", "1.0%", "2.0%")
        ]

    def test_a_dropped_line_is_a_miss_not_a_change(self):
        diff = verify.compare_documents("- 总市值: 1亿\n- 市净率: 2\n", "- 市净率: 2\n", "x")
        assert [(d.kind, d.key) for d in diff.diffs] == [("缺失", "- 总市值")]

    def test_the_live_fund_flow_block_is_dropped_when_we_pinned_the_date(self):
        """归档是实时查的，重放是钉日期的，这一段必然对不上——是脚本自己造成的。"""
        old = "## 资金流向\n- 今日主力净流入: 1.85亿  主力净占比: 2.99%\n"
        new = "## 资金流向\n- 指定日期查询暂不展示实时资金流向\n"
        assert verify.compare_documents(old, new, "x", drop_live_only=True).clean
        assert not verify.compare_documents(old, new, "x").clean

    def test_market_cap_value_changes_are_demoted_not_hidden(self):
        """市值口径是"此刻"，钉哪一天都跟着今天走；但整段消失仍然是问题。

        判据是"归档不是今天抓的"（``demote_live_values``），不是"脚本补了日期"。
        第一版按后者判，于是归档命令自带 date= 的那几份不触发降级，08-21 抓的市值
        拿去和今天的比，刷出十几行假差异。
        """
        old = "# 基本数据\n- 总市值: 2831.54亿\n"
        new = "# 基本数据\n- 总市值: 2617.93亿\n"
        diff = verify.compare_documents(old, new, "x", demote_live_values=True)
        assert [d.kind for d in diff.diffs] == ["实时口径"]
        assert diff.hard == []

        # 归档就是今天抓的话，市值本该一致，变了就是真差异
        same_day = verify.compare_documents(old, new, "x", demote_live_values=False)
        assert [d.kind for d in same_day.hard] == ["值变化"]

        gone = verify.compare_documents(old, "# 基本数据\n", "x", demote_live_values=True)
        assert [d.kind for d in gone.hard] == ["缺失"]

    def test_live_staleness_is_decided_by_the_capture_day(self, tmp_path):
        import datetime as dt

        today = dt.date.today().isoformat()
        path = tmp_path / "a.md"
        path.write_text(
            _archive("brief symbol=SH600519 date=2026-08-20", "{}",
                     captured=f"{today} 20:02:48"),
            encoding="utf-8",
        )
        assert not verify.load_baseline(path).live_stale

        path.write_text(
            _archive("brief symbol=SH600519 date=2026-08-20", "{}",
                     captured="2026-08-21 20:02:48"),
            encoding="utf-8",
        )
        assert verify.load_baseline(path).live_stale


def _price_report(scale: float = 1.0, pct: str = "8.59%") -> str:
    """一份只含价格与比值的报告。scale 模拟前复权基准变化。"""
    rows = [(35.400, 34.230, 35.860), (31.610, 0, 35.860), (29.322, 0, 35.860),
            (27.128, 0, 35.860), (32.962, 0, 53.320), (36.361, 0, 65.370)]
    lines = ["## 价格"]
    for index, (close, _open, high) in enumerate(rows):
        label = "- 当日" if index == 0 else f"- {[5, 20, 60, 120, 240][index - 1]}日均价"
        lines.append(f"{label}: {close * scale:.3f} 最高: {high * scale:.3f}")
    lines += ["## 涨跌幅", f"- 当日: {pct}"]
    return "\n".join(lines) + "\n"


class TestAdjustmentDrift:
    def test_a_split_is_named_with_its_ratio(self):
        """1:2 拆分会让价格整段减半，一份 brief 能刷出三十行"不一致"。"""
        diff = verify.compare_documents(_price_report(), _price_report(0.5), "x")
        assert "复权基准变化" in diff.drift_note
        assert "1:2 拆分" in diff.drift_note
        assert [d.kind for d in diff.diffs] == ["复权漂移"] * 6
        assert diff.hard == []

    def test_a_one_to_three_split_is_recognised_too(self):
        diff = verify.compare_documents(_price_report(), _price_report(1 / 3), "x")
        assert "1:3 拆分" in diff.drift_note

    def test_rounding_noise_in_derived_ratios_rides_along(self):
        """价格缩小之后小数位不够了，算出来的百分比会在末位抖一下。"""
        diff = verify.compare_documents(
            _price_report(pct="8.59%"), _price_report(0.5, pct="8.62%"), "x"
        )
        assert diff.hard == []
        assert "精度损失" in diff.drift_note

    def test_a_real_change_in_a_ratio_still_surfaces(self):
        """折叠只到末位为止：涨跌幅真的变了 3 个点，还得报出来。"""
        diff = verify.compare_documents(
            _price_report(pct="8.59%"), _price_report(0.5, pct="11.59%"), "x"
        )
        assert [(d.kind, d.key) for d in diff.hard] == [("值变化", "涨跌幅 › - 当日")]

    def test_prices_that_did_not_scale_are_not_excused(self):
        """只有一行价格变了，不成比例，不能算复权。"""
        old = "## 价格\n- 当日: 10.000 最高: 11.000\n- 5日均价: 9.000 最高: 11.000\n"
        new = "## 价格\n- 当日: 99.000 最高: 11.000\n- 5日均价: 9.000 最高: 11.000\n"
        diff = verify.compare_documents(old, new, "x")
        assert [d.kind for d in diff.hard] == ["值变化"]

    @pytest.mark.parametrize("shift", [2.0, -2.0, -0.1, 20.0, 50.0, 0.003])
    def test_unverified_price_offset_is_not_a_split_or_dividend(self, shift):
        # 价格接近时，相同的绝对偏移也能落入等比判据的容差内。
        prices = [10, 20, 30, 40, 50, 60]
        if shift >= 20:
            prices = [100, 101, 102, 103, 104, 105]
        elif shift == 0.003:
            prices = [1, 1.1, 1.2, 1.3, 1.4, 1.5]

        def report(offset):
            return "## 价格\n" + "\n".join(
                f"- {n}日均价: {price + offset:.3f}" for n, price in enumerate(prices, 1)
            )

        diff = verify.compare_documents(report(0), report(shift), "x")
        assert len(diff.hard) == len(prices)
        assert "平移" in diff.drift_note

    def test_dividend_like_prices_and_ratios_still_need_independent_evidence(self):
        """同一组价格算出的涨跌幅不是独立的公司行为证据。"""
        rows = [132.960, 121.420, 107.807, 87.886, 81.867, 72.109]
        old = "\n".join(["## 价格"] + [
            f"- {label}: {value:.3f}" for label, value in
            zip(["- 当日", "- 5日均价", "- 20日均价", "- 60日均价", "- 120日均价", "- 240日均价"], rows)
        ]) + "\n## 涨跌幅\n- 20日累计: 35.81%\n"
        shifted = "\n".join(["## 价格"] + [
            f"- {label}: {value - 0.5:.3f}" for label, value in
            zip(["- 当日", "- 5日均价", "- 20日均价", "- 60日均价", "- 120日均价", "- 240日均价"], rows)
        ]) + "\n## 涨跌幅\n- 20日累计: 36.00%\n"

        diff = verify.compare_documents(old, shifted, "SZ300373")

        assert len(diff.hard) == 7
        assert "除息" in diff.drift_note and "待核实" in diff.drift_note

    def test_a_uniform_shift_that_is_not_a_round_dividend_still_surfaces(self):
        """位移量逐行不一致的，不能当除息放过去——那也可能是一次真错误。"""
        labels = ["- 当日", "- 5日均价", "- 20日均价", "- 60日均价", "- 120日均价", "- 240日均价"]
        rows = [132.960, 121.420, 107.807, 87.886, 81.867, 72.109]
        old = "\n".join(["## 价格"] + [
            f"- {label}: {value:.3f}" for label, value in zip(labels, rows)
        ]) + "\n"
        # 位移量相差上百倍：既不成比例，也不是一次除息能造成的形状。
        new = "\n".join(["## 价格"] + [
            f"- {label}: {value - shift:.3f}" for label, value, shift in
            zip(labels, rows, [0.0, 20.0, 40.0, 60.0, 80.0, 100.0])
        ]) + "\n"

        diff = verify.compare_documents(old, new, "x")
        assert diff.drift_note == ""
        assert len(diff.hard) == 5


class TestVerifiedDividend:
    @pytest.fixture
    def replay(self):
        path = verify.DEFAULT_BASELINE_DIR / "20260831082723_brief_SH603986_SZ300475_SZ300857_SZ300373.md"
        base = verify.load_baseline(path)
        old = base.payload.documents["SZ300373"]
        # 除息后两版各两次回放一致的三段正文，不从验证器生成期望值。
        adjusted = """## 价格
- 当日: 132.460 开盘: 127.500 最高: 136.000 最低: 126.500
- 5日均价: 120.920 最高: 136.000 最低: 104.850
- 20日均价: 107.307 最高: 136.000 最低: 90.110
- 60日均价: 87.386 最高: 136.000 最低: 65.200
- 120日均价: 81.367 最高: 136.000 最低: 63.140
- 240日均价: 71.609 最高: 136.000 最低: 47.780

## 涨跌幅
- 当日: 3.80%
- 5日累计: 22.31%
- 20日累计: 36.00%
- 60日累计: 86.25%
- 120日累计: 108.96%
- 240日累计: 167.38%

## 振幅
- 当日: 7.44%
- 5日振幅: 25.76%
- 20日振幅: 42.77%
- 60日振幅: 81.02%
- 120日振幅: 89.55%
- 240日振幅: 123.20%

"""
        return base, old, old[:old.index("## 价格")] + adjusted + old[old.index("## 成交量"):]

    def test_exact_replay_is_audited_even_without_hard_differences(self, replay):
        base, old, new = replay
        day = verify.dt.date(2026, 11, 24)
        diff = verify.compare_documents(old, new, "SZ300373", baseline=base, replay_day=day)
        assert not diff.hard and len(diff.known) == 18
        result = verify.CallResult(base.replay_spec, 0, new, "", 1.0)
        text, failed, _ = verify.render_report(
            verify.dt.datetime(2026, 11, 24), Path("config.json"), [], [(base, result, [diff])],
            verify.LogScan(available=False, note="无日志"))
        assert not failed
        assert all(token in text for token in ("SZ300373", "2026-11-24", "0.50 元", "4650402.html"))

    @pytest.mark.parametrize("wrong", ["symbol", "archive", "capture", "date", "before", "old"])
    def test_event_cannot_be_reused_outside_the_verified_scope(self, replay, wrong):
        base, old, new = replay
        day = verify.dt.date(2026, 11, 23 if wrong == "before" else 24)
        if wrong == "archive":
            base.path = Path("another.md")
        if wrong == "capture":
            base.captured_on = "2026-11-24"
        if wrong == "date":
            base.replay_spec.args["date"] = "2026-06-24"
        if wrong == "old":
            old = old.replace("132.960", "132.961")
        name = "SZ300374" if wrong == "symbol" else "SZ300373"
        diff = verify.compare_documents(old, new, name, baseline=base, replay_day=day)
        assert diff.hard and not diff.known

    @pytest.mark.parametrize("value,error", [("132.460", "132.461"), ("136.000", "135.990"),
                                              ("132.460", "132.490"),
                                              ("36.00%", "36.01%"), ("123.20%", "123.21%"),
                                              ("39.99", "999.99")])
    def test_event_never_hides_an_unverified_value(self, replay, value, error):
        base, old, new = replay
        assert value in new
        diff = verify.compare_documents(old, new.replace(value, error, 1), "SZ300373",
                                        baseline=base, replay_day=verify.dt.date(2026, 12, 1))
        assert any(error in d.new for d in diff.hard)


class TestScore:
    def test_the_overall_score_is_the_weakest_link(self):
        """平均会把"一个源整层挂了"稀释成看着还行的分数。"""
        score = verify.Score(
            tools_ok=9, tools_total=9, dims_ok=77, dims_total=100,
            docs_ok=1, docs_total=7,
        )
        assert score.tool_rate == 100.0
        assert round(score.overall) == 14
        assert score.verdict.startswith("❌")

    def test_a_clean_run_is_publishable(self):
        score = verify.Score(9, 9, 100, 100, docs_ok=7, docs_total=7)
        assert score.overall == 100.0
        assert score.verdict.startswith("✅")

    def test_a_data_gap_downgrades_a_full_score(self):
        """三个分数都满但有文档整段没取到数据，不能给干净的通过。

        缺数据不算漂移（那是可用性），但也不该被一个 100% 盖过去——先判断是偶发
        还是系统性。
        """
        score = verify.Score(9, 9, 100, 100, docs_ok=7, docs_total=7, gaps=4)
        assert score.overall == 100.0
        assert score.verdict.startswith("⚠️") and "数据缺口" in score.verdict

    def test_a_small_degradation_asks_for_confirmation(self):
        score = verify.Score(9, 9, 95, 100, docs_ok=7, docs_total=7)
        assert score.verdict.startswith("⚠️")

    def test_nothing_measured_does_not_divide_by_zero(self):
        assert verify.Score().overall == 100.0

    def test_a_regression_pass_that_did_not_run_does_not_count_as_passing(self):
        """0/0 算成 100% 再拿去取 min，等于让"没测"冒充"测过且通过"。

        --live 就是这个情形：实时输出没有可比的旧数据，那一项根本没跑。
        """
        ran = verify.Score(9, 9, 90, 100, docs_ok=1, docs_total=10)
        assert round(ran.overall) == 10        # 跑了，10% 拉低总分
        not_ran = verify.Score(9, 9, 90, 100, docs_ok=0, docs_total=0)
        assert round(not_ran.overall) == 90    # 没跑，不参与


class TestPayloadShapes:
    def test_a_result_wrapper_is_unwrapped(self):
        """归档里 kline 的载荷是 {"result": "..."}（mcporter 的 json 输出模式），
        而重放用 text 模式拿到裸正文。不脱壳就会报成"整份缺失"。
        """
        wrapped = verify.parse_payload('{"result": "# SH600362 K线数据\\n\\n共 3 个交易日"}')
        bare = verify.parse_payload("# SH600362 K线数据\n\n共 3 个交易日")
        assert wrapped.documents == bare.documents
        assert verify.compare_documents(
            wrapped.documents["（正文）"], bare.documents["（正文）"], "x"
        ).clean

    def test_a_reports_envelope_is_not_mistaken_for_a_wrapper(self):
        payload = verify.parse_payload('{"reports": {"SH600519": "x"}, "errors": {}}')
        assert list(payload.documents) == ["SH600519"]


class TestNumericCanonicalisation:
    def test_int_and_float_spellings_of_the_same_number_agree(self):
        """上游把 10 写成 10.0 不是数据变化。逐字比会把它报成几十处"值变化"。"""
        old = {"events": [{"seal_amount": 17932200, "pct": 10}]}
        new = {"events": [{"seal_amount": 17932200.0, "pct": 10.0}]}
        assert verify.compare_structures(old, new, "x").clean

    def test_a_real_numeric_change_still_shows(self):
        diff = verify.compare_structures({"a": 10}, {"a": 10.5}, "x")
        assert [(d.kind, d.key, d.old, d.new) for d in diff.diffs] == [
            ("值变化", "a", "10", "10.5")
        ]

    def test_booleans_and_nulls_are_not_numbers(self):
        assert verify.compare_structures({"a": True}, {"a": 1}, "x").diffs
        assert verify.compare_structures({"a": None}, {"a": 0}, "x").diffs


class TestKnownDifferences:
    """已核实的上游差异降级不计分，但每条都有偏差上界，超出就重新算成真差异。"""

    def test_the_tencent_amount_rounding_is_known(self):
        old = "# SH600362 2026-08-28 日K线数据 (前复权)\n- 成交额: 3452443817.00\n"
        new = "# SH600362 2026-08-28 日K线数据 (前复权)\n- 成交额: 3452443800.00\n"
        diff = verify.compare_documents(old, new, "（正文）")
        assert diff.hard == []
        assert [d.kind for d in diff.known] == ["已知差异"]
        assert "100 元" in diff.known[0].note

    def test_a_deviation_past_the_recorded_bound_is_a_real_difference(self):
        """成交额差 1% 就不是"精度到 100 元"那件事了，不能继续放行。"""
        old = "# SH600362 2026-08-28 日K线数据 (前复权)\n- 成交额: 3452443817.00\n"
        new = "# SH600362 2026-08-28 日K线数据 (前复权)\n- 成交额: 3400000000.00\n"
        assert [d.kind for d in verify.compare_documents(old, new, "（正文）").hard] == [
            "值变化"
        ]

    def test_the_chinext_volume_gap_is_known_only_for_that_index(self):
        old = "## 成交量(万手)\n- 当日: 19364.88\n"
        new = "## 成交量(万手)\n- 当日: 18615.42\n"          # 低 3.9%
        assert verify.compare_documents(old, new, "SZ399006").hard == []
        # 同样的偏差出现在深证成指上就不放行——核实过的只有创业板指一个标的
        assert [d.kind for d in verify.compare_documents(old, new, "SZ399001").hard] == [
            "值变化"
        ]

    def test_every_entry_carries_a_reason_and_a_bound(self):
        """条目是拿来记已核实结论的，不是拿来消红字的开关。"""
        assert verify.KNOWN_DIFFERENCES
        for entry in verify.KNOWN_DIFFERENCES:
            assert len(entry.reason) > 20, entry.key
            assert 0 <= entry.bound < 0.1, entry.key


class TestLostSectionCollapse:
    def test_a_whole_section_vanishing_is_one_row(self):
        """full 的历史资金流向是 60 行的表，拿不到时逐行列出会把别的差异挤没。"""
        old = "## 历史资金流向\n" + "\n".join(f"| 2026-08-{d:02d} | x |" for d in range(1, 21))
        diff = verify.compare_documents(old, "# 别的\n- a: 1\n", "x")
        # 整段消失算"缺数据"——可用性问题，不进回归漂移
        assert len(diff.gaps) == 1 and "21 行" in diff.gaps[0].key
        assert not [d for d in diff.hard if "整段不见了" in d.key]

    def test_a_section_that_only_changed_is_not_collapsed(self):
        """段落还在、只是内容变了，就得逐行报——那才是要查的。"""
        old = "## 价格\n" + "\n".join(f"- d{i}: {i}.0" for i in range(8))
        new = "## 价格\n" + "\n".join(f"- d{i}: {i}.5" for i in range(8))
        diff = verify.compare_documents(old, new, "x")
        assert all("整段不见了" not in d.key for d in diff.diffs)
        assert len(diff.diffs) == 8

    def test_a_few_missing_lines_are_still_listed_individually(self):
        old = "## 价格\n- a: 1\n- b: 2\n- c: 3\n"
        diff = verify.compare_documents(old, "## 价格\n- a: 1\n", "x")
        assert sorted(d.key for d in diff.hard) == ["价格 › - b", "价格 › - c"]

    def test_a_section_replaced_by_a_degradation_notice_is_a_gap(self):
        """钉日期重放取不到资金流历史时整段退回降级提示：缺失多行 + 新增一行
        已知提示。这是重放环境没取到数据，不是数字漂了——归"缺数据"，不计回归分。
        （旧实现的折叠条件要求全缺失，被那一行提示挡在门外，整段误判成漂移。）"""
        old = "## 资金流向\n" + "\n".join(
            f"- {field}: 1.0" for field in
            ["当日主力净流入", "主力净占比", "超大单净流入", "大单净流入", "中单净流入", "小单净流入"]
        )
        new = "## 资金流向\n- 指定日期查询暂不展示实时资金流向\n"
        diff = verify.compare_documents(old, new, "brief")
        assert len(diff.gaps) == 1 and "整段没取到" in diff.gaps[0].key
        assert not diff.hard

    def test_a_section_gaining_real_content_is_not_collapsed(self):
        """新增的不只是降级提示，说明段落的产出形态变了——逐行报，不许折叠。"""
        old = "## 资金流向\n" + "\n".join(
            f"- {field}: 1.0" for field in
            ["当日主力净流入", "主力净占比", "超大单净流入", "大单净流入", "中单净流入", "小单净流入"]
        )
        new = ("## 资金流向\n- 指定日期查询暂不展示实时资金流向\n"
               "- 当日主力净流入: 9.9\n")
        diff = verify.compare_documents(old, new, "brief")
        assert not [d for d in diff.gaps if "整段没取到" in d.key]


class TestStructureDiff:
    def test_a_new_field_across_an_array_collapses_to_one_row(self):
        old = {"events": [{"code": "A"}, {"code": "B"}, {"code": "C"}]}
        new = {"events": [{"code": c, "forecast_type": None} for c in "ABC"]}
        diff = verify.compare_structures(old, new, "x")
        assert [(d.kind, d.key) for d in diff.diffs] == [
            ("新增", "events[].forecast_type ×3")
        ]

    def test_a_single_field_keeps_its_exact_path(self):
        diff = verify.compare_structures({"a": 1}, {"a": 1, "revision_safe": True}, "x")
        assert [(d.kind, d.key) for d in diff.diffs] == [("新增", "revision_safe")]

    def test_the_call_timestamp_is_not_a_difference(self):
        old = {"timestamp": "2026-08-21 02:14:40", "up_count": 1}
        new = {"timestamp": "2026-09-04 17:52:30", "up_count": 1}
        assert verify.compare_structures(old, new, "x").clean


class TestDriftNote:
    def test_a_consistent_ratio_across_many_lines_is_called_out(self):
        """分红除权改了前复权基准，历史每一行都动，但那不是取数错了。"""
        old = "\n".join(f"- d{i}: {100 + i}.00" for i in range(10))
        new = "\n".join(f"- d{i}: {(100 + i) * 0.9:.2f}" for i in range(10))
        diff = verify.compare_documents(old, new, "x")
        assert "等比漂移" in diff.drift_note

    def test_unrelated_changes_get_no_drift_note(self):
        old = "\n".join(f"- d{i}: {100 + i}.00" for i in range(10))
        new = "\n".join(f"- d{i}: {100 + i * 7}.00" for i in range(10))
        assert verify.compare_documents(old, new, "x").drift_note == ""


class TestCompleteness:
    def test_market_events_live_search_must_return_at_least_one_event(self):
        payload = verify.parse_payload(
            '{"source_statuses": [{"source": "limit_up", "status": "SUCCESS"}],'
            ' "events": []}'
        )
        result = verify.check_completeness("market_events", payload)
        assert result.available == 0
        assert result.graded == 1
        assert result.findings[0].dimension.name == "事件搜索结果"

    def test_market_events_live_search_accepts_a_non_empty_result(self):
        payload = verify.parse_payload(
            '{"source_statuses": [{"source": "limit_up", "status": "SUCCESS"}],'
            ' "events": [{"symbol": "SH600001"}]}'
        )
        result = verify.check_completeness("market_events", payload)
        assert result.findings == []
        assert result.available == result.graded == 1

    def test_a_missing_dimension_names_its_upstream_source(self):
        payload = verify.Payload(documents={"SH600519": "# 基本数据\n- 股票代码: SH600519\n"})
        result = verify.check_completeness("brief", payload)
        sources = {item.dimension.name: item.dimension.source for item in result.findings}
        assert sources["总市值"] == "realtime"
        assert sources["换手率"] == "realtime(流通市值)"
        # 财务供的维度不能记到 realtime 头上：同花顺挂掉时报告曾写成
        # "`realtime` 源没取到 净资产收益率"，把排查指向一条好着的链路。
        assert sources["净资产收益率"] == "finance"
        assert sources["市盈率(静)"] == "realtime(财务净利润)"
        assert result.available < result.graded

    def test_indices_are_not_faulted_for_dimensions_they_never_have(self):
        result = verify.check_completeness("brief", verify.Payload({"SH000001": _index_report()}))
        assert result.findings == []
        assert result.available == result.graded == result.expected

    def test_a_section_that_only_says_it_has_no_data_counts_as_degraded(self):
        """段落标题在、内容是一句"没有"——只查标题会把降级当成正常。"""
        document = _index_report(fund_flow="- 盘中实时数据暂时不可用")
        result = verify.check_completeness("brief", verify.Payload({"SH000001": document}))
        assert [(m.dimension.name, m.degraded_note) for m in result.findings] == [
            ("资金流向", "盘中回退整层被跳过或熔断")
        ]
        assert result.bad and result.findings[0].verdict.startswith("⚠️")

    def test_every_no_data_phrase_in_the_renderer_is_covered(self):
        """这张表漏一句，那一维就会被标成"有数据"——假保证比没有更糟。

        2026-09-04 就漏过 ``暂无资金流向数据``：四个标的的资金流实际是空的，
        而维度矩阵把它们全标成了 ✅。所以这里直接去 research.py 里数一遍。

        **f-string 也要扫。** 2026-09-20 加了 ``历史资金流向只取到 {}/{} 个交易日``
        那句，它既不是常量字符串、措辞里也没有"暂无"那几个字，两重都躲过了这题——
        而它恰恰是"段落在、值不全"那一类。所以：常量之外再看 JoinedStr，把占位符
        压成骨架；匹配也从"整行等于"放宽成"某个标记是这行的子串"。

        仍然靠词表认"这是一句降级提示"，所以一个措辞完全不含这些词的新句式还是会
        漏——那要靠 review 补词表，别指望这题自己想到。
        """
        import ast
        import re as _re

        source = (Path(__file__).resolve().parents[1] / "finmcp" / "research.py").read_text(
            encoding="utf-8"
        )

        def skeleton(first) -> str:
            """print 第一个实参的字面骨架：f-string 的 ``{expr}`` 段压成空格。"""
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                return first.value
            if isinstance(first, ast.JoinedStr):
                return "".join(
                    v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else " "
                    for v in first.values
                )
            return ""

        phrases = set()
        for node in ast.walk(ast.parse(source)):
            if (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "print"
                    and node.args):
                text = skeleton(node.args[0])
                if _re.search(r"暂无|不可用|获取失败|暂不|只取到", text):
                    phrases.add(text.strip().lstrip("- "))
        uncovered = sorted(
            p for p in phrases
            if not any(marker in p for marker in verify.DEGRADED_MARKERS)
        )
        assert not uncovered, f"research.py 里这些提示语没进 DEGRADED_MARKERS: {uncovered}"

    def test_an_empty_section_is_also_degraded(self):
        document = _index_report(fund_flow="")
        result = verify.check_completeness("brief", verify.Payload({"SH000001": document}))
        assert [(m.dimension.name, m.degraded_note) for m in result.findings] == [
            ("资金流向", "段落为空")
        ]

    def test_a_pinned_date_in_a_probe_is_a_bug_not_an_excuse(self):
        """探活一律不钉日期，所以这句话出现就说明调用参数错了。

        它曾经被当成"正当缺席"放行——那是钉日期探活时代的逻辑。实时探活下放行
        它，等于让"实时资金流取不取得到"这件事永远查不出来。
        """
        document = _index_report(fund_flow="- 指定日期查询暂不展示实时资金流向")
        result = verify.check_completeness("brief", verify.Payload({"SH000001": document}))
        assert len(result.bad) == 1
        assert result.available == result.graded - 1
        assert result.findings[0].verdict.startswith("⚠️")
        assert "钉了日期" in result.findings[0].degraded_note


class TestFocus:
    def test_truncation_starts_near_the_first_difference(self):
        """前 44 个字符相同的两个值，从头截会截出两个一模一样的片段。"""
        old = "x" * 60 + "AAA"
        new = "x" * 60 + "BBB"
        left, right = verify._focus(old, new, width=20)
        assert left != right


class TestProbeSuite:
    def test_every_tool_is_probed(self):
        specs = verify.probe_suite(set(verify.ALL_TOOLS))
        assert {spec.tool for spec in specs} == set(verify.ALL_TOOLS)

    def test_the_probe_never_pins_a_date_on_the_report_tools(self):
        """brief/medium/full/tech 钉了日期就查不出实时资金流取不取得到。

        kline_daily 是例外——它的 date 是必填的，那个工具本身就是按日寻址的。
        """
        for spec in verify.probe_suite({"brief", "medium", "full", "tech"}):
            assert "date" not in spec.args, spec.describe()

    def test_the_symbols_are_pinned_to_the_three_captured_sets(self):
        """标的要和服务器采过的那三份对齐，否则实时输出没有参照可比。"""
        assert len(verify.LIVE_BATCHES) == 3
        symbols = {s for _, group in verify.LIVE_BATCHES for s in group.split(",")}
        assert symbols >= {"SH000001", "SZ399001", "SZ399006", "SH000688"}   # 四大指数
        assert "SH512480" in symbols                                        # ETF
        assert len(symbols) == 12

    def test_the_range_probe_asks_for_a_past_window(self):
        spec = next(s for s in verify.probe_suite({"kline_range"}))
        assert spec.args["start_date"] < spec.args["end_date"]

    def test_new_service_tools_are_part_of_the_release_gate(self):
        specs = {s.tool: s for s in verify.probe_suite(
            {"health", "sector_fund_flow", "market_map"}
        )}
        assert set(specs) == {"health", "sector_fund_flow", "market_map"}
        assert specs["health"].args["include_archived"] == "false"
        assert specs["market_map"].args == {
            "board": "star", "fmt": "json", "sectors": "3", "stocks_per_sector": "20",
        }

    def test_the_events_probe_asks_a_settled_trading_day(self):
        """问"今天"的龙虎榜在周末、节假日和盘前必然是空的——那是正当缺席，不是源坏。

        2026-09-20 那次 99.6% 里的一个"缺失"就是这么来的：跑在周日，池子当然空，
        而什么都没坏。
        """
        spec = next(s for s in verify.probe_suite({"market_events"}, events_date="2026-09-18"))
        assert spec.args["date"] == "2026-09-18"
        assert spec.label == "market_events"

    def test_an_unanswered_calendar_falls_back_to_today_and_says_so(self):
        """日历答不出来时照今天问，但把原因写在标签上，别让它看起来像一次干净的实测。"""
        import datetime

        spec = next(s for s in verify.probe_suite({"market_events"}))
        assert spec.args["date"] == datetime.date.today().isoformat()
        assert "按今天问" in spec.label


class TestSettledTradingDay:
    """那一天由**服务的日历**答，不在这台机器上猜。"""

    def _result(self, payload, code=0, err=""):
        spec = verify.CallSpec("trading_calendar", {})
        return verify.CallResult(spec, code, payload, err, 0.1)

    def test_it_asks_the_calendar_tool_for_the_previous_day(self, monkeypatch):
        import json

        seen = []

        def fake(spec, config, timeout_ms):
            seen.append(spec)
            return self._result(json.dumps({"previous_trading_day": "2026-09-18"}))

        monkeypatch.setattr(verify, "run_call", fake)
        assert verify._settled_trading_day(Path("mcporter.json"), 1000) == "2026-09-18"
        assert seen[0].tool == "trading_calendar"
        assert seen[0].args["back"] == "1"

    @pytest.mark.parametrize("payload, code", [
        ( '{"previous_trading_day": null}', 0),   # 日历没覆盖到，是"不知道"不是"没有"
        ('{"previous_trading_day": ""}', 0),
        ("", 1),                                   # 调用本身失败
        ("Error executing tool trading_calendar", 0),
    ])
    def test_no_answer_from_the_calendar_is_no_date(self, monkeypatch, payload, code):
        monkeypatch.setattr(verify, "run_call",
                            lambda spec, config, timeout_ms: self._result(payload, code))
        assert verify._settled_trading_day(Path("mcporter.json"), 1000) == ""


def test_tool_error_text_is_a_failed_call_even_when_mcporter_exits_zero():
    result = verify.CallResult(
        verify.CallSpec("market_map", {}), 0,
        "Error executing tool market_map: 全部源都没给出结果", "", 1.0,
    )
    assert result.ok is False


def test_plain_payload_with_the_word_error_is_not_misclassified():
    result = verify.CallResult(
        verify.CallSpec("health", {}), 0,
        "# 服务健康\n\n错误率 0%\n", "", 1.0,
    )
    assert result.ok is True


def test_index_detection_matches_the_service():
    assert verify.is_index("SH000001") and verify.is_index("SZ399006")
    assert not verify.is_index("SH600519") and not verify.is_index("SZ300750")
    assert not verify.is_index("SH512480")


def test_symbol_classes():
    assert verify.classify("SH600519") == verify.STOCK
    assert verify.classify("SZ300750") == verify.STOCK
    assert verify.classify("SH512480") == verify.ETF
    assert verify.classify("SZ159995") == verify.ETF
    assert verify.classify("SH000001") == verify.INDEX
    assert verify.classify("SZ399006") == verify.INDEX


def test_an_etf_is_not_faulted_for_having_no_financials():
    """ETF 没有财务报表、市盈率、行业概念——服务端对 1xxxxx/5xxxxx 直接不取。

    不按标的类别放行的话，一次 full + ETF 的探活会凭空报出十项"缺失"。
    """
    document = (
        "# 基本数据\n- 股票代码: SH512480\n- 股票名称: 半导体ETF\n- 数据日期: 2026-09-03\n"
        "# 交易数据\n## 价格\n- 当日: 0.976\n## 涨跌幅\n- 当日: -2.79%\n"
        "## 振幅\n- 当日: 5.38%\n## 成交量(万手)\n- 当日: 1697.28\n"
        "## 成交额(亿)\n- 当日: 16.83\n## 资金流向\n- 今日主力净流入: -4.92亿\n"
    )
    result = verify.check_completeness("medium", verify.Payload({"SH512480": document}))
    assert [m.dimension.name for m in result.bad] == []


# --- 负零不是漂移 -----------------------------------------------------------
# 两个资金流来源在"四舍五入后是零"的值上符号不一致：主源是浮点数，-0.000038
# 格式化成两位小数是 -0.00%；页面兜底取页面已渲染好的文本，同一个值是 0.00%。


class TestNegativeZero:
    def test_negative_zero_is_the_same_number(self):
        assert verify._canonical_text("| -1.10万 | -0.00% |") == "| -1.10万 | 0.00% |"
        assert verify._canonical_text("-0.000") == "0.000"
        assert verify._canonical_text("-0") == "0"

    def test_a_real_negative_is_untouched(self):
        """只等同数值相同的写法，不能把真的负数抹成正数。"""
        for text in ("-0.01", "-0.10%", "-1.10万", "-10.0", "-0.001"):
            assert verify._canonical_text(text) == text

    def test_a_document_differing_only_in_zero_sign_is_clean(self):
        old = "# 历史资金流向\n| 2026-06-30 | -1.10万 | -0.00% | 2.08亿 |"
        new = "# 历史资金流向\n| 2026-06-30 | -1.10万 | 0.00% | 2.08亿 |"
        assert verify.compare_documents(old, new, "t").clean

    def test_a_real_change_still_reports(self):
        old = "# 历史资金流向\n| 2026-06-30 | -1.10万 | -0.01% | 2.08亿 |"
        new = "# 历史资金流向\n| 2026-06-30 | -1.10万 | 0.01% | 2.08亿 |"
        assert not verify.compare_documents(old, new, "t").clean


# --- 资金流向按类别判，不按具体标的判 ---------------------------------------


class TestFundFlowApplicability:
    """这里曾经有一份"有资金流页面的指数"名单，把 SH000688 判成"本来就没有"。

    2026-09-04 服务器开着网关采的 logs/s1_index.json 推翻了它：同一个 SH000688，
    今日主力净流入 -42.67亿。那份名单记的是**某一条源**的覆盖范围，不是标的的
    属性，于是那台机器上一处真实的缺失被记成了满分。判据回到只按类别。
    """

    def test_every_class_is_expected_to_have_it(self):
        flow = [d for d in verify.CONTRACT["brief"] if d.name == "资金流向"]
        assert flow
        for symbol in ("SH600519", "SH512480", "SH000001", "SH000688", "BJ920021"):
            assert flow[0].applies(symbol), symbol

    def test_a_missing_section_is_counted_for_every_symbol(self):
        for symbol in ("SH000688", "SH000001", "SH600519"):
            payload = verify.Payload(
                documents={symbol: f"# 基本数据\n- 股票代码: {symbol}\n"}
            )
            result = verify.check_completeness("brief", payload)
            assert any(
                f.dimension.name == "资金流向" for f in result.findings
            ), symbol

    def test_history_flow_is_expected_for_indices_too(self):
        """实测 full 对 SH000001 和 SZ399006 都渲染了完整历史表，排除等于不计分。"""
        flow = [d for d in verify.CONTRACT["full"] if d.name == "历史资金流向"]
        assert flow and flow[0].applies("SH000001")


# --- 性能一节 --------------------------------------------------------------


class TestPerformanceSection:
    def test_percentile_uses_nearest_rank(self):
        values = [1.0, 2.0, 3.0, 4.0, 5.0]
        assert verify._percentile(values, 0.5) == 3.0
        assert verify._percentile(values, 0.9) == 5.0
        assert verify._percentile([], 0.5) == 0.0
        assert verify._percentile([7.0], 0.9) == 7.0

    def _call(self, tool, elapsed, ok=True):
        spec = verify.CallSpec(tool=tool, args={})
        return verify.CallResult(
            spec=spec, exit_code=0 if ok else 1,
            payload="x" if ok else "", stderr="", elapsed=elapsed,
        )

    def test_timings_are_grouped_per_tool_and_overall(self):
        calls = [self._call("brief", 1.0), self._call("brief", 3.0),
                 self._call("full", 10.0)]
        text = "\n".join(verify._render_performance(verify.MemoryWatch(), calls))
        assert "| brief | 2 |" in text
        assert "| full | 1 |" in text
        assert "**全部**" in text and "**3**" in text

    def test_failed_calls_do_not_pollute_the_timings(self):
        calls = [self._call("brief", 1.0), self._call("brief", 99.0, ok=False)]
        text = "\n".join(verify._render_performance(verify.MemoryWatch(), calls))
        assert "| brief | 1 |" in text
        assert "99.00s" not in text

    def test_it_says_so_when_memory_was_not_sampled(self):
        watch = verify.MemoryWatch()
        watch.note = "没找到服务进程"
        text = "\n".join(verify._render_performance(watch, [self._call("brief", 1.0)]))
        assert "未采到" in text and "没找到服务进程" in text

    def test_memory_summary_reports_peak_not_just_endpoints(self):
        """峰值只在页面加载那两三秒里存在，只看首尾必然错过。"""
        watch = verify.MemoryWatch()
        watch.samples = [
            (100.0, 3, 0.0, 0, 10.0),
            (800.0, 9, 700.0, 6, 14.0),
            (120.0, 3, 0.0, 0, 16.0),
        ]
        info = watch.summary()
        assert info["peak"] == 800.0 and info["peak_processes"] == 9
        assert info["browser_peak"] == 700.0
        assert info["first"] == 100.0 and info["last"] == 120.0
        # 累计 CPU 秒是单调的，首尾之差才是这段窗口烧掉的算力
        assert info["cpu_seconds"] == 6.0
        assert info["cpu_cores"] == pytest.approx(3.0)   # 6s CPU / 2s 窗口

    def test_no_successful_call_degrades_gracefully(self):
        text = "\n".join(verify._render_performance(verify.MemoryWatch(), []))
        assert "没有成功的调用" in text

    # 「超预算」要能落到一个旋钮上：先说清多出来的是浏览器实例还是服务本体。
    # 拆分只在整棵树和浏览器进程都读全 PSS 的采样上取——少读一个会把浏览器报低、
    # 把服务本体报高，那比不拆更危险。

    def test_pss_peak_splits_into_browser_and_service(self):
        watch = verify.MemoryWatch()
        watch.samples = [
            verify.TreeSample(300, 5, 0, 0, 1.0, 260, 5, 0, 0),
            verify.TreeSample(1813, 17, 1290, 14, 2.0, 1024, 17, 729, 14),
            verify.TreeSample(1500, 12, 1000, 11, 3.0, 800, 12, 690, 11),
        ]
        info = watch.summary()
        assert info["pss_peak_browser"] == 729
        assert info["pss_peak_service"] == 1024 - 729   # 同一采样时刻，加起来是峰值
        assert info["browser_pss_peak"] == 729
        text = "\n".join(verify._render_performance(
            watch, [self._call("brief", 1.0)]))
        assert "| ├─ 其中浏览器 | 729 MiB" in text
        assert "| └─ 服务本体 | 295 MiB |" in text

    def test_a_browser_process_without_pss_cancels_the_split(self):
        watch = verify.MemoryWatch()
        # 14 个浏览器进程只读到 13 个：700 是个偏低的数，不能印出去。
        watch.samples = [
            verify.TreeSample(1813, 17, 1290, 14, 2.0, 1024, 17, 700, 13),
        ]
        info = watch.summary()
        assert info["pss_peak"] == 1024          # 整棵树读全了，峰值照给
        assert info["pss_peak_browser"] is None
        assert info["browser_pss_peak"] is None
        text = "\n".join(verify._render_performance(
            watch, [self._call("brief", 1.0)]))
        assert "├─ 其中浏览器" not in text
        assert "服务本体" not in text
        assert "峰值 PSS" in text          # 整棵树的峰值照给，只是不拆

    def test_legacy_samples_without_the_split_fields_still_render(self):
        """老采样是 5 元组，拆分那两行该安静缺席而不是崩。"""
        watch = verify.MemoryWatch()
        watch.samples = [(100.0, 3, 0.0, 0, 10.0), (800.0, 9, 700.0, 6, 14.0)]
        info = watch.summary()
        assert info["pss_peak"] is None and info["pss_peak_browser"] is None
        text = "\n".join(verify._render_performance(
            watch, [self._call("brief", 1.0)]))
        assert "峰值 RSS 合计" in text and "服务本体" not in text

    def test_tree_rss_accumulates_browser_pss_only_from_read_processes(self, monkeypatch):
        """采样器自己：谁算浏览器、读不到 PSS 的那个进程不能被当成 0。"""
        procs = {
            1: ("cmd", 200 * 1024, "python3", 1.0),
            2: ("cmd", 300 * 1024, "chrome", 2.0),
            3: ("cmd", 250 * 1024, "headless_shell", 3.0),
            4: ("cmd", 50 * 1024, "Xvfb", 0.5),
        }
        kids = {1: [2, 3, 4]}
        monkeypatch.setattr(verify, "_process_table", lambda: (procs, kids))
        readable = {1: 150.0, 2: 300.0, 3: 250.0}     # Xvfb 那次没读到

        def fake_pss(pid):
            value = readable.get(pid)
            return value * 1024 if value is not None else None
        monkeypatch.setattr(verify, "_pss_kib", fake_pss)

        sample = verify.tree_rss(1)
        assert sample.processes == 4 and sample.pss_processes == 3
        assert sample.pss_mib == pytest.approx(700.0)
        assert sample.browser_processes == 3          # chrome + headless_shell + Xvfb
        assert sample.browser_pss_processes == 2      # Xvfb 没读到，不算进浏览器 PSS
        assert sample.browser_pss_mib == pytest.approx(550.0)


# --- 指数专项的"资金流向"一列 ---------------------------------------------
# 三个坑都真出过：tech 没这一维却被判 ❌、full 的历史表头里有"净流入"导致
# SH000688 被判成 ✅ 有、"没有这一维"和"有但没取到"混成同一个符号。


class TestIndexFlowVerdict:
    FULL_688 = ("# 基本数据\n## 资金流向\n- 暂无实时资金流向\n"
                "## 历史资金流向\n| 日期 | 主力净流入 |\n")

    def test_a_tool_without_the_dimension_says_dash(self):
        assert verify._index_flow_verdict("tech", "SH000001", "## 资金流向\n- 今日主力净流入: 1亿\n") == "—"
        assert verify._index_flow_verdict("tech", "SH000688", self.FULL_688) == "—"

    def test_kechuang50_reads_the_same_in_every_tool(self):
        """同一个标的同一件事，brief / medium / full 不能三种说法。"""
        verdicts = {
            verify._index_flow_verdict(tool, "SH000688",
                                       "## 资金流向\n- 暂无实时资金流向\n" if tool != "full" else self.FULL_688)
            for tool in ("brief", "medium", "full")
        }
        # 科创50 在当时的兜底源上确实没取到，就如实报没取到——它不是"本来
        # 就没有"。三个工具口径一致这件事不变。
        assert verdicts == {"❌ 实时资金流没取到（主源被拒且页面兜底也没成）"}

    def test_a_history_table_header_no_longer_fakes_a_hit(self):
        """原来判的是全文 '净流入'，而历史表**表头**里就有这三个字。"""
        assert "✅ 有" not in verify._index_flow_verdict("full", "SH000688", self.FULL_688)

    def test_real_data_and_real_absence_are_distinguishable(self):
        assert verify._index_flow_verdict(
            "brief", "SH000001", "## 资金流向\n- 今日主力净流入: -224.7亿\n") == "✅ 有"
        assert verify._index_flow_verdict(
            "brief", "SH000001", "## 资金流向\n- 暂无实时资金流向\n").startswith("❌")
        assert verify._index_flow_verdict("brief", "SH000001", "# 基本数据\n") == "❌ 段落都不在"

    def test_the_pinned_date_note_is_scoped_to_the_section(self):
        """别再用全文子串——这正是上一个 bug 的成因。"""
        doc = "## 资金流向\n- 今日主力净流入: 1亿\n\n# 附注\n指定日期查询暂不展示实时资金流向\n"
        assert verify._index_flow_verdict("brief", "SH000001", doc) == "✅ 有"


# --- 诊断一节 --------------------------------------------------------------


class TestDiagnostics:
    LOG = (
        "2026-09-05 14:46:23,001 DEBUG Data task _fetch_kline_sync request_id=r tool=brief "
        "symbol=SH600519 admission=0.000s queue=1.00s service=11.50s\n"
        "2026-09-05 14:46:24,001 DEBUG Data task _fetch_kline_sync request_id=r tool=brief "
        "symbol=SH600519 admission=0.000s queue=0.10s service=0.40s\n"
        "2026-09-05 14:46:25,001 WARNING HTTP channel suspending impersonation for 300.0s "
        "after 4 consecutive failures; falling back to plain requests\n"
        "2026-09-05 14:46:26,001 WARNING 获取资金流向数据失败 600519: boom\n"
        "2026-09-05 14:46:27,001 INFO 资金流向页面兜底成功 SH600519 rows=120 cost=2.24s\n"
        "2026-09-05 14:46:28,001 INFO 资金流向页面兜底跳过 SH000688: 该标的没有资金流向页面\n"
        "2026-09-05 14:46:29,001 INFO 资金流向页面兜底跳过 SZ399006: 兜底名额已满(上限 3)，等 3.0s 未排到\n"
        "2026-09-05 14:46:30,001 INFO Realtime fund flow page request_id=r tool=brief "
        "symbol=SH600519 url=http://x how=new_tab outcome=today=True history=121 "
        "semaphore_wait=0.500s service=2.100s\n"
        "2026-09-05 14:46:45,001 WARNING Source breaker opened source=eastmoney_kline channel=x\n"
    )

    def _scan(self, tmp_path, since=None):
        path = tmp_path / "svc.log"
        path.write_text(self.LOG, encoding="utf-8")
        import datetime as dt
        return verify.scan_log(path, since or dt.datetime(2026, 9, 5, 14, 46, 22))

    def test_sources_are_aggregated_with_queue(self, tmp_path):
        diag = self._scan(tmp_path).diagnostics
        rows = diag["sources"]["_fetch_kline_sync"]
        assert sorted(v for v, _ in rows) == [0.40, 11.50]
        assert max(q for _, q in rows) == 1.00

    def test_fund_flow_gates_split_by_reason(self, tmp_path):
        gates = self._scan(tmp_path).diagnostics["fund_flow_gates"]
        assert gates["主源失败"] == 1 and gates["兜底成功"] == 1
        assert gates["兜底跳过：该标的没有资金流向页面"] == 1
        # 秒数被抹掉再归并，否则每条都是一个独立原因
        assert any("名额已满" in k and "Ns" in k for k in gates)

    def test_page_loads_survive_a_spaced_outcome(self, tmp_path):
        """outcome 里有空格（today=True history=121），用 \\S+ 会截断。"""
        loads = self._scan(tmp_path).diagnostics["page_loads"]
        assert len(loads) == 1
        how, outcome, wait, service = loads[0]
        assert how == "new_tab" and "history=121" in outcome
        assert (wait, service) == (0.5, 2.1)

    def test_degradation_events_are_ordered_with_detail(self, tmp_path):
        events = self._scan(tmp_path).diagnostics["events"]
        kinds = [(k, d) for _, k, d, _ in events]
        assert kinds == [("通道暂停伪装", "300s"), ("熔断打开", "eastmoney_kline")]

    def test_lines_before_the_run_are_ignored(self, tmp_path):
        import datetime as dt
        diag = self._scan(tmp_path, dt.datetime(2026, 9, 5, 14, 46, 44)).diagnostics
        assert not diag.get("sources")
        assert len(diag["events"]) == 1

    def test_the_coverage_column_says_how_much_of_the_run_was_degraded(self):
        """降级窗口盖住多少运行时间，决定第六节的耗时能不能当基准。

        2026-09-05 18:36 那次：运行 101s，伪装通道在第 2 秒暂停 300s——覆盖 98%，
        也就是那一份报告里的耗时全都量的是降级路径。这个数原先要自己拿日志算。
        """
        import datetime as dt

        span = (dt.datetime(2026, 9, 5, 18, 36, 47), dt.datetime(2026, 9, 5, 18, 38, 28))
        scan = verify.LogScan(diagnostics={
            "span": span,
            "events": [
                (dt.datetime(2026, 9, 5, 18, 36, 49), "通道暂停伪装", "300s", 300.0),
                (dt.datetime(2026, 9, 5, 18, 36, 57), "熔断打开", "eastmoney_kline", 120.0),
            ],
        })
        text = "\n".join(verify._render_diagnostics(scan))
        assert "98%（99/101s）" in text
        assert "90%（91/101s）" in text

    def test_an_early_close_truncates_the_coverage(self):
        """熔断没走满冷却就关了，按实际关闭时刻算，不按冷却时长算。"""
        import datetime as dt

        scan = verify.LogScan(diagnostics={
            "span": (dt.datetime(2026, 9, 5, 18, 36, 47), dt.datetime(2026, 9, 5, 18, 38, 28)),
            "events": [
                (dt.datetime(2026, 9, 5, 18, 36, 57), "熔断打开", "eastmoney_kline", 120.0),
                (dt.datetime(2026, 9, 5, 18, 37, 27), "熔断关闭", "eastmoney_kline", 0.0),
            ],
        })
        assert "30%（30/101s）" in "\n".join(verify._render_diagnostics(scan))

    def test_it_renders_without_a_log(self):
        scan = verify.LogScan(available=False, note="日志不存在")
        text = "\n".join(verify._render_diagnostics(scan))
        assert "没有可用的服务日志" in text and "日志不存在" in text

    def test_the_rendered_table_carries_the_shares(self, tmp_path):
        text = "\n".join(verify._render_diagnostics(self._scan(tmp_path)))
        assert "_fetch_kline_sync" in text and "兜底救回率" in text
        assert "通道暂停伪装" in text and "new_tab 1 次" in text


# --- /proc 解析（只在 Linux 上跑，所以更要测）------------------------------
# /proc 是 Linux 独有的：macOS 上这条路一次都走不到，而 Linux 部署全靠它。


class TestProcStatParsing:
    #: 一行真实形状的 /proc/<pid>/stat：pid comm state ppid ... utime stime ... rss
    def _stat(self, pid=42, comm="python3", ppid=7, utime=300, stime=100, rss=25600):
        fields = ["0"] * 50
        fields[0] = "R"            # state（去掉 pid/comm 之后的第 1 个字段）
        fields[1] = str(ppid)      # ppid
        fields[11] = str(utime)
        fields[12] = str(stime)
        fields[21] = str(rss)      # rss，单位是页
        return f"{pid} ({comm}) " + " ".join(fields)

    def test_it_reads_ppid_rss_and_cpu(self):
        row = verify._parse_proc_stat(self._stat())
        pid, ppid, rss_kib, comm, cpu = row
        assert (pid, ppid, comm) == (42, 7, "python3")
        assert rss_kib > 0                       # 页数 × 页大小
        assert cpu == pytest.approx(400 / verify._CLOCK_TICKS)

    def test_a_comm_with_spaces_does_not_shift_the_fields(self):
        """进程名里有空格时整行 split() 会把后面所有字段错位。"""
        row = verify._parse_proc_stat(self._stat(comm="Web Content"))
        assert row[3] == "Web Content"
        assert row[1] == 7                       # ppid 没被挤走

    def test_a_comm_with_parentheses_is_handled(self):
        row = verify._parse_proc_stat(self._stat(comm="weird (name)"))
        assert row[3] == "weird (name)" and row[1] == 7

    def test_a_chromium_comm_is_recognised_as_browser(self):
        assert any(h.lower() in "chrome_crashpad".lower() for h in verify._BROWSER_HINTS)

    def test_malformed_lines_are_skipped_not_raised(self):
        for bad in ("", "no-parens-here", "42 (x) R", "notapid (x) " + " ".join(["0"] * 50)):
            assert verify._parse_proc_stat(bad) is None


# --- 矩阵要和缺失明细、可用率三者一致 -------------------------------------
# 2026-09-05 那份报告里缺失明细列了 8 项、可用率扣到 98%，矩阵却全绿——因为矩阵
# 取的是"跨工具最好的那次"。三处说法不一致，读的人只能挨个核对。


class TestMatrixAgreesWithFindings:
    def _probe(self, tool, symbol, document):
        spec = verify.CallSpec(tool, {"symbol": symbol})
        result = verify.CallResult(spec=spec, exit_code=0, payload=document,
                                   stderr="", elapsed=1.0)
        payload = verify.Payload(documents={symbol: document})
        return result, payload, verify.check_completeness(tool, payload)

    #: 一份个股报告，可以按需抽掉某一维
    def _doc(self, with_pb=True):
        parts = ["# 基本数据", "- 股票代码: SZ000333", "- 股票名称: 美的",
                 "- 数据日期: 2026-09-05", "- 行业概念: 家电",
                 "- 总市值: 1亿", "- 流通市值: 1亿",
                 "- 市盈率(静): 10", "- 市盈率(动): 9"]
        if with_pb:
            parts += ["- 市净率: 2", "- 净资产收益率: 10%"]
        parts += ["## 价格", "- 当日: 1", "## 涨跌幅", "- 当日: 1%",
                  "## 振幅", "- 当日: 1%", "## 成交量(万手)", "- 当日: 1",
                  "## 成交额(亿)", "- 当日: 1",
                  "## 资金流向", "- 今日主力净流入: 1亿",
                  "## 换手率", "- 当日: 1%"]
        return "\n".join(parts) + "\n"

    def test_a_dimension_one_tool_missed_is_not_green(self):
        """brief 没拿到、medium 拿到了——不能显示成 ✅。"""
        probes = [self._probe("brief", "SZ000333", self._doc(with_pb=False)),
                  self._probe("medium", "SZ000333", self._doc(with_pb=True))]
        text = "\n".join(verify._render_matrix(probes))
        row = next(l for l in text.splitlines() if l.startswith("| 市净率 "))
        assert "◐" in row, row
        assert "✅" not in row, row

    def test_all_tools_ok_stays_green(self):
        probes = [self._probe(t, "SZ000333", self._doc()) for t in ("brief", "medium")]
        row = next(l for l in "\n".join(verify._render_matrix(probes)).splitlines()
                   if l.startswith("| 市净率 "))
        assert "✅" in row and "◐" not in row

    def test_all_tools_missed_keeps_the_hard_mark(self):
        probes = [self._probe(t, "SZ000333", self._doc(with_pb=False))
                  for t in ("brief", "medium")]
        row = next(l for l in "\n".join(verify._render_matrix(probes)).splitlines()
                   if l.startswith("| 市净率 "))
        assert "❌" in row and "◐" not in row

    def test_the_legend_explains_the_new_symbol(self):
        probes = [self._probe("brief", "SZ000333", self._doc())]
        text = "\n".join(verify._render_matrix(probes))
        assert "◐" in text and "有的工具拿到" in text

    def test_a_matrix_cell_never_contradicts_the_findings(self):
        """凡是缺失明细里出现过的 (标的,维度)，矩阵那一格就不能是 ✅。"""
        probes = [self._probe("brief", "SZ000333", self._doc(with_pb=False)),
                  self._probe("medium", "SZ000333", self._doc(with_pb=True))]
        flagged = {(f.symbol, f.dimension.name)
                   for _, _, c in probes for f in c.findings}
        text = "\n".join(verify._render_matrix(probes))
        for _, dim in flagged:
            row = next(l for l in text.splitlines() if l.startswith(f"| {dim} "))
            assert "✅" not in row, f"{dim} 在缺失明细里，矩阵却是 ✅：{row}"


class TestRunCallsPairing:
    """``run_calls`` 按完成顺序产出，下标必须跟着结果一起回来。

    这里出错不会抛异常，只会让基线配错对象——拿 A 的基线比 B 的新输出，报告上
    每份文档都是"整段新增 + 整段缺失"、一条值变化都没有，看着像上游全挂了。
    真出过一次：一致率 17%，实际一个数都没漂。
    """

    @staticmethod
    def _specs(n: int) -> list:
        return [verify.CallSpec(tool="brief", args={"symbol": f"SH60000{i}"})
                for i in range(n)]

    def test_index_identifies_the_spec_even_when_slow_calls_finish_last(self, monkeypatch):
        import time

        specs = self._specs(4)
        # 让第 0 个最慢、第 3 个最快，完成顺序必然和 specs 顺序相反。
        delays = {0: 0.20, 1: 0.10, 2: 0.05, 3: 0.0}

        def fake_run_call(spec, config, timeout_ms):
            time.sleep(delays[int(spec.args["symbol"][-1])])
            return verify.CallResult(spec=spec, exit_code=0, payload="x",
                                     stderr="", elapsed=0.0)

        monkeypatch.setattr(verify, "run_call", fake_run_call)
        produced = list(verify.run_calls(specs, Path("cfg.json"), 1000, 4))

        assert [i for i, _ in produced] != list(range(len(specs))), \
            "完成顺序应当和 specs 顺序不同，否则这个测试什么也没验到"
        for index, result in produced:
            assert result.spec is specs[index]

    def test_serial_mode_yields_indexes_too(self, monkeypatch):
        specs = self._specs(3)
        monkeypatch.setattr(
            verify, "run_call",
            lambda spec, config, timeout_ms: verify.CallResult(
                spec=spec, exit_code=0, payload="x", stderr="", elapsed=0.0),
        )
        produced = list(verify.run_calls(specs, Path("cfg.json"), 1000, 1))
        assert [i for i, _ in produced] == [0, 1, 2]
        for index, result in produced:
            assert result.spec is specs[index]


class TestMemoryAccounting:
    """RSS 逐进程相加会把 Chromium 的共享代码段算七八遍。

    2026-09-06 实测：RSS 合计 1482 MiB，而机器级曲线只涨了约 840 MiB，
    虚高 1.76 倍。拿虚高的数去比 500 MiB 预算，得到的结论是错的。
    """

    @staticmethod
    def _sample(rss, procs, pss=0.0, pss_procs=0, cpu=0.0):
        return verify.TreeSample(rss, procs, 0.0, 0, cpu, pss, pss_procs)

    def test_pss_is_reported_and_compared_against_the_budget(self):
        watch = verify.MemoryWatch()
        watch.samples = [self._sample(1482.0, 9, pss=840.0, pss_procs=9)]
        text = "\n".join(verify._render_performance(
            watch, [verify.CallResult(verify.CallSpec("brief", {}), 0, "x", "", 1.0)]))
        assert "峰值 PSS" in text and "840 MiB" in text
        assert "1482 MiB" in text, "RSS 要留着，用来看旋钮的代价"
        assert "❌ 超预算" in text

    def test_a_tree_inside_the_budget_says_so(self):
        watch = verify.MemoryWatch()
        watch.samples = [self._sample(700.0, 5, pss=420.0, pss_procs=5)]
        text = "\n".join(verify._render_performance(
            watch, [verify.CallResult(verify.CallSpec("brief", {}), 0, "x", "", 1.0)]))
        assert "✅ 在预算内" in text

    def test_a_partial_pss_read_is_discarded_rather_than_reported_low(self):
        """少读一个进程就偏低，而偏低的内存数会让超预算的版本看着合格。"""
        watch = verify.MemoryWatch()
        watch.samples = [self._sample(1482.0, 9, pss=300.0, pss_procs=4)]
        info = watch.summary()
        assert info["pss_peak"] is None
        text = "\n".join(verify._render_performance(
            watch, [verify.CallResult(verify.CallSpec("brief", {}), 0, "x", "", 1.0)]))
        assert "300 MiB" not in text
        assert "偏高的上界" in text, "拿不到 PSS 就必须说清 RSS 只是上界"

    def test_macos_without_pss_still_renders(self):
        watch = verify.MemoryWatch()
        watch.samples = [self._sample(900.0, 6)]
        text = "\n".join(verify._render_performance(
            watch, [verify.CallResult(verify.CallSpec("brief", {}), 0, "x", "", 1.0)]))
        assert "峰值 RSS 合计" in text and "900 MiB" in text
        assert "没拿到 PSS" in text

    def test_the_reader_returns_none_where_smaps_rollup_does_not_exist(self):
        """macOS 上没有 /proc，读不到要安静地返回 None，不是抛异常。"""
        assert verify._pss_kib(999999) is None


class TestRateTextNeverRoundsUp:
    """百分比文案绝不向上取整到 100%。

    2026-09-08 那份报告：表头写「维度完整率 100%」，同一行的明细写着 528/530
    ——`:.0f` 把 99.62 进位成了 100。这是发布前的闸门，读表头的人多半不会再去数明细，
    而"满分"和"少了两项"要采取的行动不同。
    """

    def test_the_case_that_started_this(self):
        assert verify.rate_text(528 * 100 / 530) == "99.6"

    def test_a_real_hundred_is_still_a_clean_hundred(self):
        for ok, total in ((530, 530), (22, 22), (29, 29), (1, 1)):
            assert verify.rate_text(ok * 100 / total) == "100"

    def test_it_never_rounds_down_to_zero_either(self):
        """0.4% 印成 0% 会让「几乎全挂」看着像「全挂」，两者要做的事不同。"""
        assert verify.rate_text(0.0) == "0"
        assert verify.rate_text(0.04) == "<0.1"
        assert verify.rate_text(0.4) == "0.4"

    @pytest.mark.parametrize("value", [0.05, 12.34, 50.0, 89.99, 99.0, 99.94, 99.999])
    def test_it_never_overstates(self, value):
        shown = verify.rate_text(value)
        got = 0.05 if shown == "<0.1" else float(shown)
        assert got <= value + 1e-9, f"{value} 显示成 {shown}，吹高了"
        assert value - got < 0.1 + 1e-9, f"{value} 显示成 {shown}，少报太多"

    def test_an_integral_rate_has_no_trailing_zero(self):
        assert verify.rate_text(95.0) == "95"
        assert verify.rate_text(90.0) == "90"

    def test_no_formatting_site_bypasses_it(self):
        """新加一处百分比时忘了用它，问题会原样回来。"""
        import inspect
        import re

        src = inspect.getsource(verify)
        # rate_text 自己的实现里有 :.0f，别把它算进来
        body = src.replace(inspect.getsource(verify.rate_text), "")
        offenders = [line.strip() for line in body.splitlines()
                     if re.search(r"(rate|overall|available)[^\"']*:\.0f\}%", line)]
        assert not offenders, offenders


# --- 市净率自洽 -------------------------------------------------------------
#
# 判据是恒等式 市净率 × 每股净资产 = 现价，三个数都在同一份报告里，不问外部源。
# 它只筛不判、不进可用率——所以这里守的是"该筛的筛出来、不该筛的别烦人"。


def _pb_doc(pb, price, bvps) -> str:
    return (f"# 基本数据\n- 市净率: {pb}\n\n# 交易数据\n\n## 价格\n- 当日: {price}\n\n"
            f"# 财务数据\n\n| 指标 | 2025年度 |\n| --- | --- |\n"
            f"| 每股净资产 | {bvps} |\n")


class _PbPayload:
    def __init__(self, documents):
        self.documents = documents


def _pb_probes(documents):
    return [(None, _PbPayload(documents), None)]


def test_a_wrong_pb_is_flagged():
    """2026-09-12 真实踩到的那一处：基线冻着 7.21，正确值是 4.57。

    两者共用同一个现价和每股净资产，所以这条恒等式当场就能分开它们——不必去翻网页。
    """
    suspects = verify._pb_consistency(_pb_probes({
        "SZ300373": _pb_doc(7.21, 84.36, 17.56),
    }))
    assert [s[0] for s in suspects] == ["SZ300373"]
    assert suspects[0][4] == pytest.approx(50.1, abs=0.5)


def test_the_right_pb_is_not_flagged():
    """负面对照：正确值必须**不**被筛出来，否则这一节每次都在喊狼来了。"""
    assert verify._pb_consistency(_pb_probes({
        "SZ300373": _pb_doc(4.57, 84.36, 17.56),   # 实测偏差 4.9%
        "SH600519": _pb_doc(6.34, 1275.16, 195.36),  # 实测偏差 2.9%
        "SZ300750": _pb_doc(4.10, 330.51, 73.87),   # 实测偏差 8.4%，正常簇里最大的
    })) == []


def test_the_structural_residual_stays_under_the_threshold():
    """阈值必须盖过结构性残差的上沿。

    财务表给的是**年度**每股净资产，市净率用的是最新一期，所以推算价通常略低于
    现价。2026-09-12 实测 28 个标的，正常簇最大 14.6%——阈值低于它就会天天报。
    """
    assert verify.PB_CONSISTENCY_TOLERANCE_PCT > 14.6
    # 也不能高到把实测的离群（最小 36.1%）放过去。
    assert verify.PB_CONSISTENCY_TOLERANCE_PCT < 36.1


@pytest.mark.parametrize("body", [
    "- 市净率: 1.2\n## 价格\n- 当日: 3.0\n",             # ETF：没有每股净资产
    "## 价格\n- 当日: 3.0\n| 每股净资产 | 2.0 |\n",       # 指数：没有市净率
    "- 市净率: 1.2\n| 每股净资产 | 2.0 |\n",              # 没有价格
])
def test_a_symbol_missing_any_of_the_three_is_skipped(body):
    """三个字段缺一个就跳过。ETF 和指数本来就没有净资产，报它们只是噪声。"""
    assert verify._pb_consistency(_pb_probes({"X": body})) == []


@pytest.mark.parametrize("pb,price,bvps", [
    (0, 84.36, 17.56),      # 市净率为 0
    (4.57, 0, 17.56),       # 价格为 0
    (4.57, 84.36, 0),       # 每股净资产为 0（会除零）
    (4.57, 84.36, -3.2),    # 资不抵债，负净资产
])
def test_degenerate_numbers_do_not_crash_or_flag(pb, price, bvps):
    assert verify._pb_consistency(_pb_probes({"X": _pb_doc(pb, price, bvps)})) == []


def test_suspects_come_back_worst_first():
    suspects = verify._pb_consistency(_pb_probes({
        "小偏差": _pb_doc(7.21, 84.36, 17.56),    # +50.1%
        "大偏差": _pb_doc(20.0, 84.36, 17.56),    # +316%
    }))
    assert [s[0] for s in suspects] == ["大偏差", "小偏差"]


def test_the_check_never_touches_availability():
    """这一项不进可用率——它筛的是"值得看一眼"，不是"数据缺了"。

    真把它接进分数，人就会为了绿去草率裁决，那正好反了。
    """
    import inspect
    source = inspect.getsource(verify._pb_consistency)
    assert "score" not in source and "可用率" not in source


# --- 闸门有没有真的跑到代码 -------------------------------------------------
# 有一次跑出来 67 份报告全部 `Report cache hit`、0 份 `Finished symbol`，三个分数
# 照样满分——量的是缓存里的旧输出。分数没变差，绿灯却是假的，所以这必须是独立一道闸。
# 关键口径：命中缓存的那份**不打** `Finished symbol`，所以分母是两者相加；拿渲染数
# 当分母会算出 195%，反而放行。


class TestGateMustExecuteCode:
    def _scan(self, hits: int, rendered: int) -> verify.LogScan:
        scan = verify.LogScan()
        scan.report_cache_hits = hits
        scan.reports_rendered = rendered
        return scan

    def test_a_run_where_everything_came_from_cache_is_invalid(self):
        score = verify.Score(tools_ok=25, tools_total=25, dims_ok=531, dims_total=531,
                             docs_ok=28, docs_total=28,
                             cache_hits=67, rendered=0)
        assert score.cache_invalid is True
        assert "闸门无效" in score.verdict and score.verdict.startswith("❌")

    def test_majority_cached_cannot_get_a_clean_pass(self):
        score = verify.Score(tools_ok=25, tools_total=25, dims_ok=531, dims_total=531,
                             docs_ok=28, docs_total=28, cache_hits=39, rendered=20)
        assert score.cache_invalid is False        # 至少执行过 20 份
        assert score.cache_majority is True
        assert score.verdict.startswith("⚠️") and "缓存" in score.verdict

    def test_a_cold_run_scores_exactly_as_before(self):
        cold = verify.Score(tools_ok=25, tools_total=25, dims_ok=531, dims_total=531,
                            docs_ok=28, docs_total=28, cache_hits=0, rendered=59)
        assert cold.verdict == "✅ 可发布"
        # 少数命中也不误伤：一次跑里同一标的重复探活本来就会命中
        few = verify.Score(tools_ok=25, tools_total=25, dims_ok=531, dims_total=531,
                           docs_ok=28, docs_total=28, cache_hits=4, rendered=55)
        assert few.verdict == "✅ 可发布"

    def test_no_log_says_it_cannot_prove_the_code_ran(self):
        """没有日志时不给假清白——但也不改判定，只把话说在前面。"""
        scan = verify.LogScan(available=False, note="日志不存在：logs/x.log")
        text, failed, _ = verify.render_report(
            __import__("datetime").datetime(2026, 9, 21, 22, 42),
            __import__("pathlib").Path("/tmp/mcporter.json"), [], [], scan)
        assert "无法证明这一跑真的执行过代码" in text
        assert failed is False                     # 没证据不等于有证据说不行

    def test_the_injection_actually_turns_the_light_red(self, tmp_path):
        """报"没问题"之前先证明这道闸测得出来：造一份全命中的日志。"""
        log = tmp_path / "cn-stock-mcp.log"
        log.write_text("\n".join([
            "2026-09-21 22:53:17,009 INFO Report cache hit request_id=a-1 tool=brief "
            "symbol=SH600519 epoch=closed-2026-09-21 phase=closed elapsed=0.002s chars=982",
            "2026-09-21 22:53:17,010 INFO Report cache hit request_id=a-2 tool=medium "
            "symbol=SH600519 epoch=closed-2026-09-21 phase=closed elapsed=0.001s chars=1008",
        ]) + "\n", encoding="utf-8")
        import datetime as dt
        scan = verify.scan_log(log, dt.datetime(2026, 9, 21, 22, 0))
        assert (scan.report_cache_hits, scan.reports_rendered) == (2, 0)
        text, failed, verdict = verify.render_report(
            dt.datetime(2026, 9, 21, 22, 42), __import__("pathlib").Path("/tmp/m.json"),
            [], [], scan)
        assert failed is True and "闸门无效" in verdict
        assert "报告来源" in text and "命中报告缓存直接返回 2 份" in text

    def test_rendered_reports_are_counted_once_each(self, tmp_path):
        log = tmp_path / "cn-stock-mcp.log"
        log.write_text("\n".join([
            "2026-09-21 22:43:13,009 INFO Report cache hit request_id=a-1 tool=brief "
            "symbol=SH600519 epoch=closed phase=closed elapsed=0.002s chars=982",
            "2026-09-21 22:43:27,261 INFO Finished symbol request_id=a-2 tool=medium "
            "symbol=SH600519 raw_data=28.586s render=0.001s total=28.588s chars=830",
            "2026-09-21 22:43:27,270 INFO Finished full query request_id=a-2 "
            "symbols=SH600519 cost=10.60s reports=4 errors=0 response_chars=40940",
        ]) + "\n", encoding="utf-8")
        import datetime as dt
        scan = verify.scan_log(log, dt.datetime(2026, 9, 21, 22, 0))
        # `Finished full query` 是批一级的，不能混进"每份报告一条"的分母
        assert (scan.report_cache_hits, scan.reports_rendered) == (1, 1)


def test_browser_pss_splits_by_launcher_family(monkeypatch):
    """有头那台（market_breadth 起）和无头池（页面腿起）要分开报——
    它们是两台实例，Xvfb 只为前者存在，混在一起就指不准该收哪一个。"""
    procs = {
        1: ("cmd", 200 * 1024, "python3", 1.0),
        2: ("cmd", 300 * 1024, "chrome", 2.0),
        3: ("cmd", 250 * 1024, "Xvfb", 0.5),
        4: ("cmd", 180 * 1024, "headless_shell", 1.5),
    }
    monkeypatch.setattr(verify, "_process_table", lambda: (procs, {1: [2, 3, 4]}))
    pss = {1: 150.0, 2: 300.0, 3: 60.0, 4: 180.0}
    monkeypatch.setattr(verify, "_pss_kib",
                        lambda pid: pss[pid] * 1024 if pid in pss else None)
    sample = verify.tree_rss(1)
    assert sample.browser_headed_pss_mib == pytest.approx(360.0)   # chrome + Xvfb
    assert sample.browser_headless_pss_mib == pytest.approx(180.0)
    assert sample.browser_pss_mib == pytest.approx(540.0)          # 两族相加=浏览器合计
    watch = verify.MemoryWatch()
    watch.samples = [sample]
    info = watch.summary()
    call = verify.CallResult(verify.CallSpec("brief", {}), 0, "x", "", 1.0)
    text = "\n".join(verify._render_performance(watch, [call]))
    assert "chrome/Xvfb 一族 360 MiB · headless_shell 一族 180 MiB" in text


# --- 跑之前就提醒"这一跑可能测不到代码"（省下的是一次白花的网关积分）--------


class TestCachePreflight:
    def test_reads_the_service_own_declaration_and_takes_the_last_startup(self, tmp_path):
        log = tmp_path / "cn-stock-mcp.log"
        log.write_text(
            "2026-09-21 10:00:00,000 INFO Cache initialised ns=report enabled=False\n"
            "2026-09-21 10:00:00,001 INFO Cache initialised ns=fund_flow enabled=True\n"
            "2026-09-22 09:00:00,000 INFO Cache initialised ns=report enabled=True\n",
            encoding="utf-8")
        assert verify._report_cache_state_from_log(log) is True   # 只看 report，且取最后一条

    def test_warns_when_on_and_says_how_to_get_a_valid_run(self, tmp_path):
        log = tmp_path / "a.log"
        log.write_text("2026-09-22 09:00:00,000 INFO Cache initialised ns=report enabled=True\n",
                       encoding="utf-8")
        note = verify._cache_preflight(log)
        assert note and "CACHE_REPORT_ENABLED=0" in note

    def test_recommended_switch_really_gates_the_report_cache(self, tmp_path, monkeypatch):
        """提醒里那个变量名必须是服务真的读的那个。

        写成没人读的名字（历史上有过 `REPORT_CACHE_ENABLED`，改名后就只剩文档里还认识它）
        比不提醒更糟：人照做、重启、再跑，仍然整批命中缓存，网关积分白花一遍。
        所以这里从提示语里把名字抠出来，真的去关一次。
        """
        from finmcp import config
        log = tmp_path / "c.log"
        log.write_text("2026-09-22 09:00:00,000 INFO Cache initialised ns=report enabled=True\n",
                       encoding="utf-8")
        note = verify._cache_preflight(log)
        name = re.search(r"（([A-Z_]+)=0", note).group(1)
        # conftest 把总开关设成 0，而它是导入期算定的模块常量（不是每次查 env），
        # 所以要 setattr 摆正；否则"关不掉"和"本来就是关的"两种情况读起来一样。
        monkeypatch.setattr(config, "CACHE_ENABLED", True)
        monkeypatch.delenv("CACHE_REPORT_ENABLED", raising=False)
        monkeypatch.delenv("REPORT_CACHE_ENABLED", raising=False)
        assert config.cache_enabled("report") is True          # 没设之前是开的
        monkeypatch.setenv(name, "0")
        assert config.cache_enabled("report") is False

    def test_silent_when_the_cache_is_off(self, tmp_path):
        log = tmp_path / "b.log"
        log.write_text("2026-09-22 09:00:00,000 INFO Cache initialised ns=report enabled=False\n",
                       encoding="utf-8")
        assert verify._cache_preflight(log) is None

    def test_missing_log_says_it_cannot_tell_instead_of_guessing(self, tmp_path):
        """不拿本地 .env 推远端进程的开关：那是凭空推断部署态。"""
        note = verify._cache_preflight(tmp_path / "does-not-exist.log")
        assert note and "还不知道" in note

    def test_a_fresh_process_that_has_not_declared_yet_is_not_guessed(self, tmp_path):
        """真场景（2026-09-22 冷跑撞上）：本进程还没写声明，归档里那个 True 属于**上个已停进程**。

        缓存对象是首次请求时才建的，所以"当前文件没有声明"有两种意思：本进程还没写过
        （不知道），或本进程活得比文件长、声明轮转走了（去归档找）。当前文件里有本次启动行
        就是前者，那时借归档的值会在开/关两个方向都说错——上一版我就是这么把一次
        `CACHE_REPORT_ENABLED=0` 的有效冷跑报成"缓存开着"的。
        """
        current = tmp_path / "cn-stock-mcp.log"
        current.write_text("2026-09-22 06:46:27,341 INFO cn-stock-mcp version=2.2.0\n",
                           encoding="utf-8")
        archived = tmp_path / "cn-stock-mcp.log.20260922-064626"
        archived.write_text("2026-09-22 02:35:50,886 INFO Cache initialised ns=report enabled=True\n",
                            encoding="utf-8")
        assert verify._report_cache_state_from_log(current) is None
        note = verify._cache_preflight(current)
        assert note and "还不知道" in note and "报告来源" in note   # 指向跑完那一节，不假装知道

    def test_uses_the_archive_only_when_this_process_outlived_the_file(self, tmp_path):
        """当前文件里没有本次启动行 = 进程比文件老，声明确实只在归档里。"""
        current = tmp_path / "cn-stock-mcp.log"
        current.write_text("2026-09-22 03:10:00 INFO 请求进来了\n", encoding="utf-8")
        archived = tmp_path / "cn-stock-mcp.log.20260922-030500"
        archived.write_text(
            "2026-09-22 00:34:08 INFO cn-stock-mcp version=2.2.0\n"
            "2026-09-22 00:34:08 INFO Cache initialised ns=report enabled=True ttl=30s\n",
            encoding="utf-8")
        assert verify._report_cache_state_from_log(current) is True
        assert verify._cache_preflight(current) and "CACHE_REPORT_ENABLED=0" in (
            verify._cache_preflight(current))

    def test_among_archives_takes_the_newest_startup(self, tmp_path):
        """多份归档都躺着历史声明时取最新那份：旧值会把已经关掉的缓存报成开着。"""
        current = tmp_path / "cn-stock-mcp.log"
        current.write_text("2026-09-22 03:10:00 INFO 请求进来了\n", encoding="utf-8")
        older = tmp_path / "cn-stock-mcp.log.20260922-003640"
        older.write_text("2026-09-22 00:34:08 INFO Cache initialised ns=report enabled=True\n",
                         encoding="utf-8")
        newer = tmp_path / "cn-stock-mcp.log.20260922-023000"
        newer.write_text("2026-09-22 02:30:00 INFO Cache initialised ns=report enabled=False\n",
                         encoding="utf-8")
        os.utime(older, (1_000_000, 1_000_000))
        os.utime(newer, (1_500_000, 1_500_000))
        os.utime(current, (2_000_000, 2_000_000))
        assert verify._report_cache_state_from_log(current) is False

    def test_prefers_the_running_files_declaration_over_an_older_archive(self, tmp_path):
        """当前文件有声明时不许被归档里的旧值盖掉：那会把已关掉的缓存报成开着。"""
        current = tmp_path / "cn-stock-mcp.log"
        current.write_text("2026-09-22 02:35:50 INFO Cache initialised ns=report enabled=False\n",
                           encoding="utf-8")
        archived = tmp_path / "cn-stock-mcp.log.20260922-003640"
        archived.write_text("2026-09-22 00:34:08 INFO Cache initialised ns=report enabled=True\n",
                            encoding="utf-8")
        assert verify._report_cache_state_from_log(current) is False
        assert verify._cache_preflight(current) is None
