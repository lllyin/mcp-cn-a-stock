"""个股 / 指数资金流这一维：请求类型、归一后的契约，以及它在平台层上的入口。

源在 ``platforms/eastmoney.py``：``eastmoney`` 是 push2his 的 ``fflow/daykline``（经
AkShare 封装，给全部历史），``eastmoney_delay`` 是同一个接口在 push2delay 主机上的
副本——**只回最近一天**，但它不在伪装通道的接管名单里，push2his 拒绝出口 IP 的同一
时刻它仍应答（2026-09-06 实测，三个标的当日行逐字节相同）。

为什么要第二条 HTTP 路：浏览器页面兜底覆盖不到没有资金流向页面的标的（科创 50 这类
指数），主源一次 ``RemoteDisconnected`` 就整维缺失。2026-09-06 14:35 那轮的
3 项缺失全在 ``SH000688`` 身上。

契约是 ``FundFlowHistory``：一张 AkShare 列名的日表，外加 ``complete``——这份是不是
该源能给的全部历史。编排层靠它决定还要不要付一次页面加载：``eastmoney`` 给的是全部
（哪怕新股只有 5 行），不用再补；``eastmoney_delay`` 只有一行，有页面的标的还该去
页面把 120 行历史取回来。**页面兜底不在这条链里**：它走浏览器、有自己的名额和熔断，
挂在 ``cn_stock_source`` 的 gather 之后，见那里的注释。

接一个新的资金流源不用改这个文件——写 ``platforms/<名字>.py`` 里的
``fetch_fund_flow``，再把名字加进 ``FUND_FLOW_PROVIDERS``。
"""

from __future__ import annotations

import datetime
import logging
import math
from dataclasses import dataclass
from typing import Optional

from . import platform as pf

logger = logging.getLogger("finmcp")

CAPABILITY = "fund_flow"
PROVIDER_ORDER_ENV = "FUND_FLOW_PROVIDERS"
#: 页面兜底（``fund_flow_page``）默认在链里：链里没写它就不走页面（mcp_app 按链推导），
#: 而不配置的部署没有付费网关——主源和备用集群都拒绝当前出口时，页面是剩下唯一的
#: 免费来源，不放进默认链就等于把这一段资金流直接判缺。
DEFAULT_PROVIDER_ORDER = ("eastmoney", "eastmoney_delay", "fund_flow_page")

#: 归一后的列，就是 ``ak.stock_individual_fund_flow`` 的列。金额是元，占比是百分数
#: （7.79 表示 7.79%），涨跌幅同样是百分数——下游 ``_build_fund_flow_history`` 按这个
#: 口径乘 0.01，所以谁提供都必须归一到它，不能有一家给小数。
FUND_FLOW_COLUMNS = (
    "日期", "收盘价", "涨跌幅",
    "主力净流入-净额", "主力净流入-净占比",
    "超大单净流入-净额", "超大单净流入-净占比",
    "大单净流入-净额", "大单净流入-净占比",
    "中单净流入-净额", "中单净流入-净占比",
    "小单净流入-净额", "小单净流入-净占比",
)

#: 一致性检测的容差。原始接口的金额是精确值，四档之和恒为 0、主力恒等于超大+大；
#: 页面兜底的金额经两位小数渲染再解析回来，误差随显示单位缩放：万粒度每格
#: ±50 元（四桶之和 ≤ 几百元），亿粒度每格 ±0.005 亿 = ±50 万元（四桶之和
#: 可达 ±200 万——2026-09-13 实测 3 月老日期整批误报的根源，当时容差按
#: 万粒度定为 1 万元）。所以页面路径的容差按行内最大金额的显示单位放宽，
#: API 路径维持严格；「扰动副本」档的偏差在 30%-50%，远高于两者。
#: 占比是两位小数的舍入值，主力+中+小三项之和恒为 0，每列 ±0.005 的舍入
#: 给 0.05 的和容差（与量级无关）。
_AMOUNT_TOLERANCE = 1e4      # 元（API 路径；页面万粒度同值）
_PAGE_YI_TOLERANCE = 2.1e6   # 元（页面亿粒度：0.01 亿步进的四桶舍入上界）
_PAGE_YI_SCALE = 1e8         # 行内最大金额到这个量级，页面按亿显示
_RATIO_TOLERANCE = 0.05      # 百分点
_VISIBLE_RELATIVE_TOLERANCE = 0.005


@dataclass(frozen=True)
class FundFlowRequest:
    """一次取数的全部输入。"""

    code: str                       # 纯六位码
    symbol: Optional[str] = None    # SH600519 这种带市场前缀的
    is_index: bool = False

    #: 纯代码猜市场时算沪市的前缀。``6`` 是主板加科创板 688，``5`` 是沪市基金/ETF。
    #:
    #: **不要加 ``9``。** 沪市 B 股是 900xxx，但北交所是 92xxxx，两者都以 9 开头，
    #: 加了会把北交所判成沪市。B 股这一档就先空着——本项目的标的池里没有 B 股，而
    #: 猜错市场的后果是静默取空（见 ``exchange``），不值得为一个没人查的档位冒险。
    _SHANGHAI_CODE_PREFIXES = ("6", "5")

    @property
    def exchange(self) -> str:
        """AkShare 的 ``market`` 参数：``sh`` / ``sz``。

        **带前缀的 ``symbol`` 优先。** 它是调用方给的权威答案，而按纯代码猜市场是
        有洞的：这里原先写 ``code.startswith("6")``（连同上面那句"原样搬自
        ``cn_stock_source``，一个字都没改"），把**沪市 5 开头的基金全判成深市**。

        踩过，而且是在线上：``SH512480`` 算出 secid ``0.512480``，东财返回
        ``rc=100``、0 行；正确的 ``1.512480`` 有 121 行。2026-09-08 的表现是伪装通道
        一进冷却，``eastmoney`` 被跳过、``eastmoney_delay`` 也因为共用这个错 secid 而
        拿不到，于是沪市 ETF 的资金流向整维变成"暂无资金流向数据"——当天落地 4 次
        （512480、588200 各两次，都在盘前和收盘后）。个股没露出来，是因为它们的
        secid 本来就是对的。同一秒的日志里 AkShare 那条 base_info 用的是
        ``secid=1.512480``，两处算法不一致正是这个 bug 的现场证据。

        没有 ``symbol`` 时才退回按代码猜，前缀表见 ``_SHANGHAI_CODE_PREFIXES``。
        其余一律 ``sz``——北交所也落这里，AkShare 的 market_map 里 sz 和 bj 是同一个
        市场号 0，secid 一样，不影响结果。

        ``is_index`` 不再参与判断：指数原先就是看 ``symbol`` 前缀的，而现在所有标的
        都先看它，那一支单独的分支已经被这一条包含了。
        """
        prefixed = (self.symbol or "").upper()
        if prefixed.startswith("SH"):
            return "sh"
        if prefixed.startswith(("SZ", "BJ")):
            return "sz"
        return "sh" if self.code.startswith(self._SHANGHAI_CODE_PREFIXES) else "sz"

    @property
    def secid(self) -> str:
        """东财接口的 ``secid``：沪市 1、其余 0，和 AkShare 的 ``market_map`` 一致。"""
        return f"{1 if self.exchange == 'sh' else 0}.{self.code}"


@dataclass(frozen=True)
class FundFlowHistory:
    """归一后的资金流日表，外加这份是不是该源能给的全部历史。"""

    frame: object          # pandas.DataFrame，列见 FUND_FLOW_COLUMNS
    complete: bool = True

    @property
    def rows(self) -> int:
        return 0 if self.frame is None else len(self.frame)


@dataclass(frozen=True)
class FundFlowResult:
    frame: object
    provider: str
    complete: bool
    positions_consumed: int = 0


def _honours_contract(value) -> bool:
    """必须是带全部标准列、至少一行的表。列不对正是接新源最容易出的错。"""
    if not isinstance(value, FundFlowHistory):
        return False
    columns = getattr(value.frame, "columns", None)
    if columns is None or value.rows == 0:
        return False
    return set(FUND_FLOW_COLUMNS) <= set(columns)


pf.define_capability(CAPABILITY, _honours_contract, describe="含标准列的资金流日表")


def configured_order() -> tuple:
    return pf.configured_order(CAPABILITY, PROVIDER_ORDER_ENV, DEFAULT_PROVIDER_ORDER)


#: 各提供方对应的上游端点。一致性告警带上它，日志读者不用再翻源码查
#: 「eastmoney 给的」到底是哪个接口。新提供方接入时在这里登记。
PROVIDER_ENDPOINTS = {
    "eastmoney": "push2his fflow/daykline(akshare)",
    "eastmoney_delay": "push2delay fflow/daykline",
    "eastmoney_gateway": "push2his fflow/daykline(付费网关)",
    "page_fallback": "zjlx 页面 table_ls",
    "page_fallback_today": "zjlx 页面今日一栏",
}


def provider_endpoint(name: Optional[str]) -> str:
    """提供方 → 上游端点描述。未登记的名字原样返回，不让告警哑掉。

    合并结果的复合名（``eastmoney_delay+page_fallback``）拆开逐个映射：
    整串查不到就打"未知来源"，"这份坏数据是谁给的"就白记了。
    """
    if name and "+" in name:
        return "+".join(provider_endpoint(part) for part in name.split("+"))
    return PROVIDER_ENDPOINTS.get(name or "", f"未知来源 {name or '-'}")


def merge_results(current, new) -> Optional[dict]:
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
    if not isinstance(new, dict):
        return None
    new_frame = new.get("fund_flow")
    if new_frame is None or len(new_frame) == 0:
        return None
    if not isinstance(current, dict):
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

    numeric_columns = set(FUND_FLOW_COLUMNS[1:])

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

def inconsistent_amounts(main, xl, large, medium, small) -> bool:
    return (abs(main - (xl + large)) > _AMOUNT_TOLERANCE
            or abs(xl + large + medium + small) > _AMOUNT_TOLERANCE)


def consistency_violations(frame, *, rendered: bool = False) -> list:
    """一行一格地报出违反资金流内部恒等式的行。

    恒等式来自分桶的定义本身：主力 = 超大单 + 大单，超大+大+中+小 = 0，
    占比口径同理（主力占比+中单占比+小单占比 = 0）。它们对任何真实交易日都
    成立，违反时保留异常供日志、提示和缓存守卫判断。

    起因是 2026-09-11 的发现：push2his 会按请求身份给一部分客户端发一份金额
    被扰动过的副本——HTTP 200、行数齐全、收盘价和涨跌幅是真值，只有各单净额
    偏 30%-50%，任何可用性指标都看不见它。这项检测是唯一一道能当场咬住的
    闸门；调用方按返回的 violations 决定记 warnings 还是换源重取。

    ``rendered=True`` 表示这批行来自页面兜底，金额经两位小数的"万/亿"渲染，
    金额容差按行内显示单位放宽（见 _PAGE_YI_TOLERANCE）；占比容差不变。

    容差按行判，不按帧判。帧带 ``_src`` 列（合并帧）时逐行取来路——混合帧里
    页面行和 API 行各有各的容差；没有 ``_src`` 列（未合并的帧、旧缓存条目）
    回落到帧级 ``rendered``。放宽只生效于行内最大金额到 ``_PAGE_YI_SCALE``
    的行：页面的万粒度行按 API 同值容差（1 万元），不放松检测。

    只做算术，不发请求、不比 K 线。金额列有 NaN 的行跳过——那是页面占位符
    （停牌之类），让 None 与 0 的区分保持原样。
    """
    issues: list = []
    if frame is None or getattr(frame, "empty", True):
        return issues
    required = {"日期",
                "主力净流入-净额", "超大单净流入-净额", "大单净流入-净额",
                "中单净流入-净额", "小单净流入-净额",
                "主力净流入-净占比", "中单净流入-净占比", "小单净流入-净占比"}
    if not required <= set(frame.columns):
        return issues
    has_row_src = "_src" in frame.columns
    # itertuples 的命名元组会把中文列名改写成 _5 这类位置名，按列位取值。
    order = list(frame.columns)
    for values in frame.itertuples(index=False, name=None):
        row = dict(zip(order, values))
        date = row.get("日期", "?")
        row_rendered = (
            "page_fallback" in str(row.get("_src") or "")
            if has_row_src else rendered
        )
        major, xl, big, mid, small = (row.get(name) for name in
            ("主力净流入-净额", "超大单净流入-净额", "大单净流入-净额",
             "中单净流入-净额", "小单净流入-净额"))
        row_issues = []
        amounts_known = [v for v in (major, xl, big, mid, small)
                         if isinstance(v, (int, float))]
        amount_tol = _AMOUNT_TOLERANCE
        if row_rendered and amounts_known and max(map(abs, amounts_known)) >= _PAGE_YI_SCALE:
            amount_tol = _PAGE_YI_TOLERANCE
        if None not in (major, xl, big) and all(
                isinstance(v, (int, float)) for v in (major, xl, big)):
            drift = major - (xl + big)
            if abs(drift) > amount_tol:
                row_issues.append(f"主力({major:.0f}) != 超大+大({xl + big:.0f})，差 {drift:+.0f} 元")
        if None not in (xl, big, mid, small) and all(
                isinstance(v, (int, float)) for v in (xl, big, mid, small)):
            total = xl + big + mid + small
            if abs(total) > amount_tol:
                row_issues.append(f"四档之和={total:+.0f} 元，应为 0")
        mratio, mratio_mid, mratio_small = (row.get(name) for name in
            ("主力净流入-净占比", "中单净流入-净占比", "小单净流入-净占比"))
        if None not in (mratio, mratio_mid, mratio_small) and all(
                isinstance(v, (int, float)) for v in (mratio, mratio_mid, mratio_small)):
            total = mratio + mratio_mid + mratio_small
            if abs(total) > _RATIO_TOLERANCE:
                row_issues.append(f"占比之和(主力+中+小)={total:+.2f}%，应为 0")
        if row_issues:
            issues.append(f"{date}: " + "；".join(row_issues))
    return issues


def consistency_warnings(frame, *, rendered: bool = False) -> list:
    """用户提示只展示四档金额扣除舍入容差后的相对偏差 > 0.5% 的行。

    分母为四档金额绝对值之和。页面按每项金额的万/亿/万亿两位小数估算舍入上限，
    API 金额不扣页面舍入容差。合并帧逐行读取 _src，旧帧使用 rendered。
    内部原始异常仍由 consistency_violations 记录，并供缓存守卫使用。
    """
    columns = ("超大单净流入-净额", "大单净流入-净额",
               "中单净流入-净额", "小单净流入-净额")
    if (frame is None or getattr(frame, "empty", True)
            or not {"日期", *columns} <= set(frame.columns)):
        return []
    issues = []
    has_row_src = "_src" in frame.columns
    order = list(frame.columns)
    for values in frame.itertuples(index=False, name=None):
        row = dict(zip(order, values))
        amounts = [row[name] for name in columns]
        if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in amounts):
            continue
        scale = math.fsum(abs(v) for v in amounts)
        if scale == 0:
            continue
        row_rendered = (
            "page_fallback" in str(row.get("_src") or "")
            if has_row_src else rendered
        )
        rounding = 0.0
        if row_rendered:
            for value in amounts:
                magnitude = abs(value)
                if magnitude >= 1e12:
                    unit = 1e12
                elif magnitude >= _PAGE_YI_SCALE:
                    unit = _PAGE_YI_SCALE
                else:
                    unit = 1e4
                rounding += unit * 0.005
        total = math.fsum(amounts)
        excess = max(0.0, abs(total) - rounding)
        relative = excess / scale
        if relative > _VISIBLE_RELATIVE_TOLERANCE:
            issues.append(
                f"{row['日期']}: 四档之和={total:+.0f} 元，舍入容差={rounding:.0f} 元，"
                f"超出容差的相对偏差={relative:.3%}"
            )
    return issues


@dataclass(frozen=True)
class FundFlowNeed:
    """一次查询对资金流历史的要求。链按它决定"还要不要问下一个源"：
    拿到满足需求的就停，不满足才继续——付费的网关级尤其不能在需求已满足时被调用。
    """

    history_rows: int = 0             # 需要的历史行数（full 的历史表）
    pinned_date: Optional[str] = None  # 钉日期：历史里必须有这一天
    observed_history_rows: int = 0    # K 线确认至少应有的行数，汇合后才可得


def _is_finite_flow_value(value) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def missing_required_data(frame, need: Optional[FundFlowNeed]) -> bool:
    if frame is None or len(frame) == 0:
        return True
    rows = need.history_rows if need is not None else 0
    columns = FUND_FLOW_COLUMNS[1 if rows else 3:]
    return any(
        not _is_finite_flow_value(cell)
        for row in frame.tail(rows or 1).reindex(columns=columns).itertuples(index=False, name=None)
        for cell in row
    )


def required_window(history: FundFlowHistory, need: FundFlowNeed):
    """Select eligible daily rows; None means the requested window is not covered."""
    frame = history.frame
    if history.rows == 0:
        return None
    if need.pinned_date:
        if "日期" not in frame:
            return None
        dates = frame["日期"].astype(str).str[:10]
        if not (dates == need.pinned_date).any():
            try:
                from .. import market_session

                pinned = datetime.date.fromisoformat(need.pinned_date)
            except ValueError:
                return None
            if history.complete and not need.observed_history_rows and need.pinned_date < dates.min():
                return frame.iloc[:0]
            # 休市日只免当天精确命中；截止日前的历史仍须满足行数和字段要求。
            if not history.complete or market_session._is_trading_day(pinned):
                return None
        frame = frame[dates <= need.pinned_date]
    if len(frame) < need.observed_history_rows:
        return None
    if not history.complete and len(frame) < need.history_rows:
        return None
    return frame


def satisfies(history: Optional[FundFlowHistory], need: Optional[FundFlowNeed]) -> bool:
    """Stop only when the eligible window contains the fields this query needs."""
    if history is None or history.rows == 0:
        return False
    if need is None:
        return history.complete and not missing_required_data(history.frame, None)
    frame = required_window(history, need)
    return frame is not None and (frame.empty or not missing_required_data(frame, need))


@dataclass(frozen=True)
class FundFlowSupply:
    """本次请求**该有几行**、**给到几行**，以及要渲染的那几个下标。

    渲染层那句"只取到 N/M"和报告缓存拦不拦，都从这一个判定里取数。两边各自数一遍
    就会数出两个答案：基准取 ``limit`` 的那一侧会把"新股只有 20 个交易日"当成缺 40 天
    而拦住缓存，取 K 线交易日数的那一侧又放过"源自称全份却只给 3 行"。
    """

    indices: tuple[int, ...]     # 要渲染的下标，按日期从新到旧
    want: int                    # 该有几行；0 = 无从判断，不主张缺失

    @property
    def rows(self) -> int:
        return len(self.indices)

    @property
    def short(self) -> bool:
        return 0 < self.want and self.rows < self.want


def fund_flow_supply(flow_dates, kline_dates, limit: int,
                     query_ns: Optional[int] = None) -> FundFlowSupply:
    """数一遍这次能渲染几行、该有几行。

    基准取 ``min(limit, 同一份报告里的 K 线交易日数)`` 而不是 ``limit``：新股上市不足
    limit、K 线窗口本身短于 limit 时那个差额是正当的，报成缺失是把没坏的东西喊出来。
    K 线那一维没给日期时 ``want`` 记 0——宁可不主张缺失，也不误伤。
    """
    limit = int(limit or 0)
    dates = list(flow_dates) if flow_dates is not None else []
    if query_ns is None:
        from .. import market_session

        today_ns = date_to_ns(market_session.now_shanghai().date().isoformat())
        kept = [i for i, day in enumerate(dates) if day <= today_ns]
        kline = [d for d in kline_dates if d <= today_ns] if kline_dates is not None else []
    else:
        kept = [i for i, day in enumerate(dates) if day <= query_ns]
        kline = [d for d in kline_dates if d <= query_ns] if kline_dates is not None else []
    if limit <= 0:
        kept = []
    else:
        kept = kept[-limit:][::-1]
    if kline_dates is None or limit <= 0:
        want = 0
    else:
        want = min(limit, len(kline))
    return FundFlowSupply(indices=tuple(kept), want=want)


def date_to_ns(value) -> Optional[int]:
    """``YYYY-MM-DD`` → 日期数组用的同一套 ns 时间戳。解析不了返回 None（＝不裁剪）。

    取数层和渲染层要裁的是同一条线，换算也得是同一处：两边各写一遍 ``strptime``，
    一边漏了本地时区口径就会差一天，而差一天的表现是"该报的没报"，看不见。
    """
    if not value:
        return None
    try:
        return int(datetime.datetime.strptime(str(value)[:10], "%Y-%m-%d").timestamp() * 1e9)
    except ValueError:
        return None


def resolve(
    request: FundFlowRequest,
    *,
    order: Optional[tuple] = None,
    status: Optional[dict] = None,
    need: Optional[FundFlowNeed] = None,
) -> Optional[FundFlowResult]:
    """按配置逐级合并日期与互补字段，够用即停止。"""
    order = configured_order() if order is None else order
    value = None
    for position, name in enumerate(order, start=1):
        result = pf.resolve(CAPABILITY, request, order=(name,), status=status)
        if result is not None:
            history = result.value
            incoming = {"fund_flow": history.frame, "complete": history.complete, "provider": name}
            value = merge_results(value, incoming) or value
            if satisfies(FundFlowHistory(value["fund_flow"], value.get("complete", False)), need):
                return FundFlowResult(value["fund_flow"], value["provider"], value.get("complete", False), position)
    if value is None:
        return None
    return FundFlowResult(value["fund_flow"], value["provider"], value.get("complete", False), len(order))


def registered() -> tuple:
    return pf.registered(CAPABILITY)


def execution_order(order: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """切出可并行的免费同步前缀；其后的配置位置原样保留。

    页面需要事件循环，付费网关需要先用 K 线日期验证当前结果。两者都在
    gather 之后执行，不能越过它们先问后来配置的免费源。
    """
    for index, name in enumerate(order):
        if name in {"fund_flow_page", "eastmoney_gateway"}:
            return order[:index], order[index:]
    return order, ()


__all__ = [
    "CAPABILITY",
    "DEFAULT_PROVIDER_ORDER",
    "FUND_FLOW_COLUMNS",
    "FundFlowHistory",
    "FundFlowNeed",
    "FundFlowRequest",
    "FundFlowResult",
    "PROVIDER_ORDER_ENV",
    "configured_order",
    "consistency_violations",
    "consistency_warnings",
    "provider_endpoint",
    "registered",
    "resolve",
    "satisfies",
    "execution_order",
]
