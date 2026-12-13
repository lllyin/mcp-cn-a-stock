"""
pytest 配置和共享 fixture
"""

import datetime
import os

# 测试一律按裸配置名跑。开发机上如果设了 ENV_PREFIX，下面这些 setenv 写的裸名字
# 就没人读，表现是十几个测试莫名其妙地失败，而不是提示"你设了前缀"。
os.environ.pop("ENV_PREFIX", None)

# 通道安装会全局改写 requests，且发生在 finmcp.datasource 导入期。
# 测试固定为 direct（原生 requests），保证断言的是业务逻辑而不是某个通道的转发行为；
# 需要验证通道本身的测试自行调用 install_http_channel。
os.environ.setdefault("HTTP_CHANNEL", "direct")

# 东财凭据默认关。开着的话通道安装时会去读 .runtime 下真实采到的那份，于是断言
# 请求头的测试会看到一个来自上一次真实调用的 Cookie；要验这一层的测试自己把
# eastmoney_auth.EASTMONEY_AUTH_ENABLED 打开。
os.environ.setdefault("EASTMONEY_AUTH_ENABLED", "0")

# 缓存的磁盘层指到临时目录。不指的话测试会读到 .runtime/cache 下上一次真实调用
# 落盘的条目——桩掉的上游根本不会被调到，测的就不是这里想测的东西了。
import tempfile

os.environ.setdefault(
    "CACHE_DIR", tempfile.mkdtemp(prefix="finmcp-test-cache-"))

# 缓存整层默认关闭。它是个可选层，断言"是否回源"的测试必须在关闭状态下跑；要验缓存
# 本身的测试自己把对应命名空间打开。必须在任何 Cache 实例构造之前设——enabled 的
# 默认值是导入期从这个变量读的。
os.environ.setdefault("CACHE_ENABLED", "0")

# 各取数能力的来源顺序回到代码默认值。``finmcp.config`` 导入时会 ``load_dotenv()``，
# 而 ``.env`` 是**当前环境**的部署配置、不入库：里面写了什么，测试就按什么跑，
# 同一个 commit 在两台机器上给出不同结果。实际踩过——把 ``fund_flow_page`` 加进
# 实时链之后，断言"有页面的标的走原页面路径"的那组测试整批失败，代码本身没变。
#
# 在这里 pop 不够：``load_dotenv()`` 发生在 ``finmcp.config`` 被导入时，而本文件
# 这时还没 import 它，早了整整一轮，值照样会被填回来。所以放在下面的 autouse
# fixture 里——那时 ``finmcp`` 已经导入完，任何一次取数都看得见这个 pop。
# 只清"顺序"这一类：它们决定测试走哪条分支。别清别的配置——``.env`` 里调过的
# 超时、预算、并发上限是开发时有意设的，不该被测试悄悄抹掉。

import numpy as np
import pytest

from finmcp import cache as cache_module
from finmcp import research as research_module
from finmcp.datasource import realtime_ff as realtime_ff_module


@pytest.fixture(autouse=True)
def _code_default_provider_orders(monkeypatch):
    """来源顺序按代码默认值，不让部署用的 ``.env`` 决定测试走哪条分支。

    ``finmcp.config`` 导入期的 ``load_dotenv()`` 已经把 ``.env`` 灌进 ``os.environ``，
    所以清它的时机只能是每个测试之前。这里用 ``monkeypatch``：测试结束自动还原，
    需要显式设置顺序的测试照常 ``setenv``。
    """
    monkeypatch.delenv("REALTIME_FUND_FLOW_PROVIDERS", raising=False)


@pytest.fixture(autouse=True)
def _isolated_caches():
    """每个测试从空缓存、且整层关闭的状态开始。

    命名空间是进程级单例，条目会跨测试泄漏：上一个测试写进去的 board，下一个
    测试就命中了，于是它的桩一次都没被调到，断言"上游被问了几次"全成 0。
    """
    def reset():
        for cache in list(cache_module._caches.values()):
            # 只动跟市场走的那些。TTL 型的（交易日历、行业分类）装的是参考数据，
            # 不是测试可见的状态：清了它下一次判断就得重打上游，853 个测试各清一次
            # 整套会慢三倍（实测 8s → 23s），而它们的内容和被测代码毫无关系。
            if not cache.ns.epoch_bound:
                continue
            cache.clear()
            cache.enabled = False
    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def closed_realtime_window(monkeypatch):
    """默认让实时资金流窗口为关闭状态。

    报告链路在 load_raw_data 之前就启动实时抓取，所以只 mock load_raw_data
    不足以隔离浏览器。若沿用真实时钟，同一个测试在 09:15-17:00 之内会真的
    拉起 Chromium，之后事件循环无法关闭，表现为测试全部通过但进程挂住。
    需要实时分支的测试自行把它 patch 成 True，并同时 patch get_fund_flow。
    """
    monkeypatch.setattr(
        research_module, "is_realtime_fund_flow_window", lambda now=None: False
    )


@pytest.fixture(autouse=True)
def forbid_real_browser(monkeypatch):
    """触达真实 Playwright 的测试应当立刻失败，而不是挂住。

    与 closed_realtime_window 配套：前者消除时钟依赖，这一条保证"想跑实时
    分支但忘了 patch"会得到明确报错。

    两层都换掉：报告链路走 research.get_fund_flow，在这一层报错才能带出可读
    信息（get_fund_flow 自己会把每个标的的 Exception 收敛成结果里的 error
    字段）；realtime_ff 那一层是最后一道栅栏，保证任何调用方都无法真的拉起
    Chromium。用 pytest.fail 而非 AssertionError，因为它继承 BaseException，
    能穿透链路上的 except Exception。
    """

    async def refuse_report_path(symbols, **kwargs):
        pytest.fail(
            f"测试触达了真实 Playwright（symbols={symbols}）。"
            "请 patch research.get_fund_flow；需要实时分支时同时 patch "
            "is_realtime_fund_flow_window。",
            pytrace=False,
        )

    async def refuse_browser(symbol):
        pytest.fail(
            f"测试触达了真实浏览器（symbol={symbol}）。", pytrace=False
        )

    monkeypatch.setattr(research_module, "get_fund_flow", refuse_report_path)
    monkeypatch.setattr(realtime_ff_module, "_fetch_single_with_context", refuse_browser)
    # 资金流向页面兜底是第二个会拉起 Chromium 的入口，同样要拦住：主源在测试
    # 环境里必然失败，兜底会被触发。
    monkeypatch.setattr(realtime_ff_module, "fetch_history_page", refuse_browser)
    monkeypatch.setattr(realtime_ff_module, "fetch_today_page", refuse_browser)


@pytest.fixture(scope="session", autouse=True)
def no_browser_left_behind():
    """会话结束时确认没有测试起过浏览器。

    这里刻意不去关它：Playwright 对象绑定创建它的事件循环，用新循环调
    close_browser() 可能抛错甚至挂住，而挂住正是这两道 guard 要消除的问题。
    浏览器还在说明 guard 被绕过了，那是需要修测试而不是兜底掩盖。
    """
    yield
    if realtime_ff_module._browser is not None:
        pytest.fail(
            "会话结束时浏览器仍然存活，说明某个测试绕过了 forbid_real_browser；"
            "事件循环可能无法关闭。请修正该测试的 mock。",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def isolate_report_cache():
    """报告缓存单独再关一次：它有专门的 set_report_cache 注入点，很多测试在用。"""
    cache_module.set_report_cache(
        cache_module.Cache(cache_module.REPORT_NAMESPACE,
                           enabled=False, disk_enabled=False)
    )
    yield
    cache_module.set_report_cache(None)


@pytest.fixture(scope="session")
def sample_dates():
    """示例日期数据（纳秒时间戳）"""
    dates = []
    for i in range(30):
        dt = datetime.datetime(2024, 1, 1) + datetime.timedelta(days=i)
        dates.append(int(dt.timestamp() * 1e9))
    return np.array(dates, dtype=np.int64)


@pytest.fixture(scope="session")
def sample_prices(sample_dates):
    """示例价格数据"""
    n = len(sample_dates)
    np.random.seed(42)

    close = 100 + np.cumsum(np.random.randn(n) * 0.5)
    high = close + np.abs(np.random.randn(n) * 0.5)
    low = close - np.abs(np.random.randn(n) * 0.5)
    open_ = low + np.random.rand(n) * (high - low)

    return {
        "open": open_.astype(np.float64),
        "high": high.astype(np.float64),
        "low": low.astype(np.float64),
        "close": close.astype(np.float64),
    }


@pytest.fixture
def sample_stock_data_dict(sample_dates, sample_prices):
    """示例股票数据字典（兼容旧 API 格式）"""
    n = len(sample_dates)
    return {
        "NAME": "测试股票",
        "DATE": sample_dates,
        "OPEN": sample_prices["open"],
        "HIGH": sample_prices["high"],
        "LOW": sample_prices["low"],
        "CLOSE": sample_prices["close"],
        "VOLUME": np.random.rand(n) * 1e6,
        "AMOUNT": np.random.rand(n) * 1e8,
        "CLOSE2": sample_prices["close"],
        "PRICE": sample_prices["close"],
        "SECTOR": ["银行", "金融"],
        "TCAP": np.array([1e10] * n),
        "GCASH": np.zeros(n),
        "GSHARE": np.zeros(n),
    }
