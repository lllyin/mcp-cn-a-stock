import asyncio
import contextlib
import contextvars
from dataclasses import replace
import json
import logging
import os
import platform
import random
import re
import time
from playwright.async_api import async_playwright, Browser, BrowserContext

from ..config import (
    ALL_INDICES,
    BROWSER_CLAIM_PLATFORM,
    BROWSER_DISGUISE,
    BROWSER_HEADFUL,
    BROWSER_IDLE_TIMEOUT_CLOSED_SECONDS,
    BROWSER_IDLE_TIMEOUT_SECONDS,
    BROWSER_KEEP_PAGES,
    BROWSER_MAX_PAGES,
    FUND_FLOW_PAGE_COOLDOWN_SECONDS,
    FUND_FLOW_PAGE_FAILURE_WINDOW_SECONDS,
    FUND_FLOW_PAGE_MAX_LOADS,
    FUND_FLOW_PAGE_OPEN_AFTER_FAILURES,
    FUND_FLOW_PAGE_RETRY_DELAY_MS,
    FUND_FLOW_PAGE_REUSE_SECONDS,
    FUND_FLOW_PAGE_TABLE_WAIT_SECONDS,
)
from ..observability import log_context
from . import eastmoney_auth
from .breaker import SourceBreaker
from .fund_flow_page import (
    HISTORY_TABLE_ID,
    FundFlowPage,
    FundFlowPageError,
    parse_fund_flow_page,
    parse_percent,
    rows_from_klines,
)

logger = logging.getLogger("finmcp")

# ── 全局单例 ──────────────────────────────────────────────
_playwright = None
_browser: Browser | None = None
_context: BrowserContext | None = None
_lock = asyncio.Lock()

# 正在借用浏览器的调用方数量，以及空闲回收的定时器。
#
# 引用计数不是为了限并发（那是 SEMAPHORE 的事），而是为了让空闲回收不会在别人
# 用到一半时把浏览器拆掉。少了它就有一个真实的竞态：get_context() 返回后就释放
# 了 _lock，调用方随后才 new_page()，定时器如果落在这个窗口里，new_page() 抛异常
# 会被计成兜底失败、喂给熔断器——一个省内存的改动反过来制造数据丢失。
_browser_users = 0
_idle_timer: asyncio.TimerHandle | None = None
_idle_task: asyncio.Task | None = None

# 整个浏览器同时开着的页面数上限。页面在这段区间内创建也在区间内关闭，所以这个
# 值同时就是"同时几个渲染进程"，是峰值内存的直接决定项。见配置项的实测数据。
SEMAPHORE = asyncio.Semaphore(BROWSER_MAX_PAGES)

#: main 分支的浏览器身份：无头、固定这串 UA、不加任何伪装。2026-09-07 盘外两次交错
#: A/B（每种身份 36 次加载、同一批 6 只个股、同一判定）：这套身份今日块 36/36、kline 接口
#: 断连 0；只加 --disable-blink-features=AutomationControlled 就掉到 26/36、断连 16；再加
#: CDP 覆盖与注入脚本 23/36。东财 push2 的数据接口对"明显的无头"放行、对"伪装过的"拒绝，
#: 而滑块弹窗（checkuser）对谁都弹、不拦数据。所以 BROWSER_DISGUISE 关着时就用这一套。
LEGACY_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_LAUNCH_ARGS = [
    "--disable-gpu",
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-default-apps",
    "--no-first-run",
    "--mute-audio",
]

#: 资金流接口第一次断连之后，再给页面这么多秒让它自己重发。2026-09-07 实测 72 次
#: 非 main 身份的加载里有 12 次在首次断连后 1.9 到 3.7 秒内拿到了今日数据，是页面脚本
#: 自己重发的；第一次断连就判被拒等于把这些数据扔掉。6 秒盖住实测最长的 3.7 秒。
REFUSAL_GRACE_SECONDS = 6.0

#: 浏览器层自己的熔断器，只拦实时（require_today）那条路：滑块一出现，实时调用方
#: 照样一个标的接一个标的地连发（09-07 上午 15 只标的 95 次加载），把偶发的拒绝喂成
#: 整批的滑块。历史兜底（require_history）不受它管也不喂它——那是付费网关之前的
#: 最后一级免费途径，必须每次都真试。只有"要今日却被拒"才计失败——daykline 在
#: main 身份下也有一半被拒，历史缺失是常态，不能让它把实时停掉。
_PAGE_BREAKER = SourceBreaker(
    "fund_flow_browser",
    FUND_FLOW_PAGE_OPEN_AFTER_FAILURES,
    FUND_FLOW_PAGE_COOLDOWN_SECONDS,
    window=FUND_FLOW_PAGE_FAILURE_WINDOW_SECONDS,
)
_inflight: dict[str, asyncio.Task[dict]] = {}
_inflight_waiters: dict[str, int] = {}
_inflight_keep_alive: dict[str, bool] = {}

# 需要拦截的无用资源
BLOCKED_PATTERNS = [
    "**/*.{png,jpg,jpeg,gif,css,woff,woff2,ico,svg,mp4,webp}",
    "**/analytics*",
    "**/tracking*",
    "**/stat.*",
    "**/log.*",
    "**/*baidu*",
    "**/*cnzz*",
    "**/*umeng*",
    "**/*google*",
    "**/*advertisement*",
]

# 五档金额与占比全部就绪才允许提前交付，部分字段仍沿用完整等待/降级路径。
WAIT_FOR_DATA_JS = """
    () => {
        const fields = ['f62', 'f66', 'f72', 'f78', 'f84',
                        'f184', 'f69', 'f75', 'f81', 'f87'];
        return fields.every(fid => {
            const el = document.querySelector(`td[data-field="${fid}"]`);
            if (!el) return false;
            const txt = el.innerText.trim();
            return txt !== '' && txt !== '-' && txt !== '--';
        });
    }
"""

# 数据解析脚本
PARSE_JS = """
    () => {
        const get = (fid) => {
            const el = document.querySelector(`td[data-field="${fid}"]`);
            const txt = el ? el.innerText.trim() : '';
            return (txt && txt !== '-' && txt !== '--') ? txt : '0';
        };
        const titleEl = document.querySelector('.title') || document.querySelector('h1');
        return {
            name:  titleEl ? titleEl.innerText.trim() : '',
            f62:  get('f62'),  f184: get('f184'),
            f66:  get('f66'),  f69:  get('f69'),
            f72:  get('f72'),  f75:  get('f75'),
            f78:  get('f78'),  f81:  get('f81'),
            f84:  get('f84'),  f87:  get('f87'),
        };
    }
"""


INDEX_FUND_FLOW_URLS = {
    "000001": "https://data.eastmoney.com/zjlx/zs000001.html",
    "399001": "https://data.eastmoney.com/zjlx/zs399001.html",
    "399006": "https://data.eastmoney.com/zjlx/zs399006.html",
}

INDEX_FUND_FLOW_NAMES = {
    "000001": "上证指数",
    "399001": "深证成指",
    "399006": "创业板指",
}


def get_fund_flow_url(symbol: str) -> str | None:
    """Return the Eastmoney fund-flow page URL for a stock or index."""
    pure_code = "".join(filter(str.isdigit, symbol))
    if pure_code in INDEX_FUND_FLOW_URLS:
        return INDEX_FUND_FLOW_URLS[pure_code]
    if symbol == "dpzjlx":
        return "https://data.eastmoney.com/zjlx/dpzjlx.html"
    if pure_code in ALL_INDICES:
        return None
    # 用纯代码而不是入参：页面路径是 /zjlx/300408.html，带交易所前缀的
    # /zjlx/SZ300408.html 是一个不存在的页面，会静默返回一个没有数据区的框架。
    return f"https://data.eastmoney.com/zjlx/{pure_code}.html"


def page_key(symbol: str) -> str:
    """页面级单飞的键。

    同一个页面会被两个调用方以不同写法请求——实时路径给纯代码，资金流兜底给
    带前缀的规范代码——归一之后它们才会共享同一次加载，而不是各加载一次。
    """
    if symbol == "dpzjlx":
        return symbol
    return "".join(filter(str.isdigit, symbol)) or symbol


def get_fund_flow_display_name(symbol: str, parsed_name: str) -> str:
    """Return a stable display name for fund-flow output."""
    pure_code = "".join(filter(str.isdigit, symbol))
    if pure_code in INDEX_FUND_FLOW_NAMES:
        return INDEX_FUND_FLOW_NAMES[pure_code]
    return parsed_name or symbol


# ── Browser 单例管理 ──────────────────────────────────────
async def _close_started_browser(playwright, browser: Browser | None) -> None:
    """关闭尚未发布为全局单例的浏览器资源。"""
    if browser is not None:
        try:
            await browser.close()
        except Exception:
            logger.warning("清理未完成初始化的 Chromium 失败", exc_info=True)
    if playwright is not None:
        try:
            await playwright.stop()
        except Exception:
            logger.warning("清理未完成初始化的 Playwright 失败", exc_info=True)


# 无头构建缺失、而真实 Chrome 上一定存在的几项。只补检测脚本必查的这几个，
# 不做通用 stealth：补得越多，越可能被"属性描述符/toString 特征"反查出来，
# 半成品的伪装比不伪装更显眼。plugins 那段带条件，所以换成完整构建后自动让路。
_HEADLESS_GAPS_SCRIPT = """
(() => {
  if (!window.chrome) {
    window.chrome = {
      runtime: {},
      loadTimes: function () { return {}; },
      csi: function () { return {}; },
      app: { isInstalled: false },
    };
  }
  if (navigator.plugins.length === 0) {
    const mk = (name) => ({
      name, filename: 'internal-pdf-viewer',
      description: 'Portable Document Format', length: 1,
    });
    const plugins = [
      mk('PDF Viewer'), mk('Chrome PDF Viewer'), mk('Chromium PDF Viewer'),
      mk('Microsoft Edge PDF Viewer'), mk('WebKit built-in PDF'),
    ];
    Object.defineProperty(navigator, 'plugins', {
      get: () => plugins, configurable: true,
    });
    Object.defineProperty(navigator, 'mimeTypes', {
      get: () => [
        { type: 'application/pdf', suffixes: 'pdf', description: '' },
        { type: 'text/pdf', suffixes: 'pdf', description: '' },
      ],
      configurable: true,
    });
    Object.defineProperty(navigator, 'pdfViewerEnabled', {
      get: () => true, configurable: true,
    });
  }
})();
"""

# 声明某个平台时，UA 里那段平台 token 和 navigator.platform 必须跟着一起改，
# 否则就是新的自相矛盾。这两串是 Chrome 冻结后的固定写法，真实浏览器就长这样：
# Apple Silicon 上的 Chrome 也照样报 "Intel Mac OS X 10_15_7"。
_UA_PLATFORM_TOKEN = {
    "macOS": "Macintosh; Intel Mac OS X 10_15_7",
    "Windows": "Windows NT 10.0; Win64; x64",
}
_NAVIGATOR_PLATFORM = {"macOS": "MacIntel", "Windows": "Win32"}
# 声明某个平台就得给个说得通的系统版本，空字符串本身也是特征。Linux 上真实
# Chrome 报的是内核版本，这里给一个常见的 LTS 值。
_PLATFORM_VERSION = {"macOS": "15.6.0", "Windows": "10.0.0", "Linux": "6.8.0"}
# 桌面上常见、风控见惯了的平台。Linux 桌面份额极低，一个自称 Linux 的访客本身
# 就是少数派特征，所以不在这个名单里的一律对外声明 macOS。
_COMMON_DESKTOP_PLATFORMS = ("Windows", "macOS")

# 真实构建自报的身份，只探一次。
_identity: dict | None = None


def _claimed_platform(real: str) -> str:
    """决定对外声明哪个平台。

    默认规则（``auto``）：Windows 和 macOS 照实报，其余——服务器上就是 Linux——
    统一报 macOS。Linux 桌面在真实访客里占比极低，照实报等于自带一个少数派特征。

    代价要写明：声明 macOS 之后，WebGL renderer（Linux 上是 SwiftShader/Mesa）和
    字体列表仍然是 Linux 的样子。如果对端交叉核对到那一层，声明 macOS 反而比照实
    报更可疑。所以留了 ``real`` 选项，好在目标部署环境上用 blocked_captcha 的占比做对照。
    """
    configured = (BROWSER_CLAIM_PLATFORM or "auto").strip().lower()
    if configured == "real":
        return real
    if configured in ("macos", "mac"):
        return "macOS"
    if configured == "windows":
        return "Windows"
    return real if real in _COMMON_DESKTOP_PLATFORMS else "macOS"


async def _browser_identity(context: BrowserContext) -> dict:
    """读一次真实 UA 与平台，拼出自洽的 UA / UA-CH 覆盖参数。"""
    global _identity
    if _identity is not None:
        return _identity
    page = await context.new_page()
    try:
        probe = await page.evaluate(
            "() => ({ua: navigator.userAgent, platform: navigator.platform,"
            " chPlatform: navigator.userAgentData"
            " ? navigator.userAgentData.platform : ''})"
        )
    finally:
        await page.close()

    ua = str(probe.get("ua") or "")
    match = re.search(r"(?:Headless)?Chrome/([\d.]+)", ua)
    full_version = match.group(1) if match else ""
    major = full_version.split(".")[0] if full_version else ""

    real_platform = probe.get("chPlatform") or ""
    if not real_platform:
        real_platform = (
            "Windows" if "Windows" in ua
            else "Linux" if "Linux" in ua
            else "macOS" if "Mac" in ua
            else ""
        )
    claimed = _claimed_platform(real_platform)

    # HeadlessChrome 是那句自报身份；平台 token 是第一个括号里的内容。两处一起改，
    # 版本号原样保留——报一个比引擎新的版本会被特性检测抓出来。
    ua = ua.replace("HeadlessChrome", "Chrome")
    token = _UA_PLATFORM_TOKEN.get(claimed)
    if token and claimed != real_platform:
        ua = re.sub(r"\([^)]*\)", f"({token})", ua, count=1)

    _identity = {
        "userAgent": ua,
        "acceptLanguage": "zh-CN,zh;q=0.9,en;q=0.8",
        "platform": _NAVIGATOR_PLATFORM.get(claimed) or probe.get("platform") or "",
        "userAgentMetadata": {
            "brands": [
                {"brand": "Not_A Brand", "version": "8"},
                {"brand": "Chromium", "version": major},
                {"brand": "Google Chrome", "version": major},
            ],
            "fullVersion": full_version or f"{major}.0.0.0",
            "platform": claimed,
            "platformVersion": _PLATFORM_VERSION.get(claimed, ""),
            "architecture": "arm" if "arm" in platform.machine().lower() else "x86",
            "model": "",
            "mobile": False,
        },
    }
    logger.info(
        "资金流向页面伪装身份 platform=%s(真实 %s) ua=%s",
        claimed,
        real_platform or "?",
        _identity["userAgent"],
    )
    return _identity


async def disguise_page(page, enabled: bool | None = None) -> None:
    """把 UA 与 client hints 一起改成自洽的非 Headless。

    ``Network.setUserAgentOverride`` 是 per-target 的，context 上装一次不会被后建
    的页面继承——实测在第一个页面上装完，后面新建页面的 sec-ch-ua 依旧是
    ``HeadlessChrome``。所以每个页面导航之前都要装一次。

    这条是这批伪装里唯一有明确机制的：``sec-ch-ua`` 在每个请求头里写着
    ``"HeadlessChrome";v="145"``，是自报身份，不是什么细微指纹。

    ``enabled`` 缺省跟配置走；scripts/probe_tuning.py 要在同一个进程里对照两种身份，
    显式传。
    """
    if not (BROWSER_DISGUISE if enabled is None else enabled):
        return
    try:
        context = page.context
        identity = await _browser_identity(context)
        session = await context.new_cdp_session(page)
        await session.send("Network.setUserAgentOverride", identity)
    except Exception:
        # 伪装失败不该让取数失败：拿不到数据的代价远大于指纹暴露。
        logger.debug("资金流向页面伪装失败，按原样继续", exc_info=True)


def launch_arguments(disguise: bool = BROWSER_DISGUISE) -> list:
    """Chromium 启动参数。

    伪装身份多一个 AutomationControlled 隐掉 navigator.webdriver。**结论随出口 IP
    反过来**：一个出口上量到"不带 0/8、带上 7/8"，另一个出口正相反，带上之后
    kline 接口断连从 0/36 涨到
    16/36。它只随伪装一起开，默认不带，见 config.BROWSER_DISGUISE。

    单拎成函数是让 scripts/probe_tuning.py 用**同一个定义**起对照浏览器——探测用的
    身份和线上不是一份，量出来的就不是线上的数。
    """
    launch_args = list(_LAUNCH_ARGS)
    if disguise:
        launch_args.insert(0, "--disable-blink-features=AutomationControlled")
    return launch_args


def context_options(disguise: bool = BROWSER_DISGUISE) -> dict:
    """``new_context`` 的参数。

    默认用 main 的身份：固定 UA 字符串 Chrome/120，client hints 照旧写着
    HeadlessChrome/145，自相矛盾——但这正是那一轮 A/B 里唯一 36/36 通过的身份
    （见 LEGACY_UA 的注释）。开了伪装才走 disguise_page 那套自洽的覆盖。
    """
    options = {
        "java_script_enabled": True,
        "bypass_csp": True,
    }
    if disguise:
        options.update(
            # 中文财经站的访客不会只带 en-US。locale 同时决定
            # navigator.language(s) 和 Accept-Language 请求头。
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            # 默认 1280x720 是 Playwright 的值，桌面浏览器少见；同时
            # 让 outerWidth 不再等于 innerWidth。
            viewport={"width": 1920, "height": 1080},
            screen={"width": 1920, "height": 1080},
        )
    else:
        options["user_agent"] = LEGACY_UA
    return options


async def get_context() -> BrowserContext:
    global _playwright, _browser, _context
    async with _lock:
        if _browser is None or not _browser.is_connected():
            new_playwright = None
            new_browser = None
            try:
                new_playwright = await async_playwright().start()
                new_browser = await new_playwright.chromium.launch(
                    headless=not BROWSER_HEADFUL,
                    args=launch_arguments(BROWSER_DISGUISE),
                )
                new_context = await new_browser.new_context(**context_options(BROWSER_DISGUISE))
                if BROWSER_DISGUISE:
                    await new_context.add_init_script(_HEADLESS_GAPS_SCRIPT)
            except BaseException:
                await _close_started_browser(new_playwright, new_browser)
                raise

            # 仅在完整初始化成功后发布，避免其他任务看到半初始化状态。
            _playwright = new_playwright
            _browser = new_browser
            _context = new_context
        return _context


@contextlib.asynccontextmanager
async def browser_lease():
    """借出浏览器上下文，借用期间空闲回收不会把它拆掉。

    计数刻意在 ``get_context()`` **之前**加，而不是之后：浏览器还不存在时把计数
    加上没有坏处（回收器只在计数为 0 时才拆），但反过来就有一个窗口——建好之后、
    计数加上之前，定时器可以插进来把它关掉。

    一次借用要盖住这个标的的全部重试。中途换浏览器意味着 tab 和 CDP 覆盖一起失效，
    而重试正是被拒之后最需要稳定的时候。
    """
    global _browser_users
    async with _lock:
        _cancel_idle_timer()
        _browser_users += 1
    try:
        yield await get_context()
    finally:
        async with _lock:
            _browser_users -= 1
            if _browser_users <= 0:
                _browser_users = 0
                _arm_idle_timer()


def _cancel_idle_timer() -> None:
    """撤掉待决的回收定时器。调用方必须已持有 ``_lock``。"""
    global _idle_timer
    if _idle_timer is not None:
        _idle_timer.cancel()
        _idle_timer = None


def idle_timeout_seconds(now=None) -> float:
    """当下该用哪个空闲回收超时。

    盘中（含午休）用长的，因为那 90 分钟的唯一依据就是"盖住午休 11:30-13:00"；
    盘外用短的，因为收盘后到次日开盘的 18 小时里没有午休要盖，让 378 MiB 的浏览器
    进程树空转 90 分钟纯属白占。两个值的收益与代价见 config.py 里的注释。

    时段判定走 ``market_session``——它是全项目时段边界的唯一定义处，缓存纪元也读它。
    这里再造一套"几点算收盘"必然和它漂移。

    ``BROWSER_IDLE_TIMEOUT_SECONDS=0`` 是**总开关**，置 0 就整个关掉回收，不看时段。
    分档之前它的语义就是"置 0 关闭空闲回收"，不保住的话，有人照着文档把它设成 0
    之后浏览器仍会在盘外被拆——一个已经写在文档里的开关静默失效，比多一个旋钮糟。
    只想在盘外不回收，把 ``BROWSER_IDLE_TIMEOUT_CLOSED_SECONDS`` 设 0。
    """
    from ..market_session import PHASE_LIVE, PHASE_LUNCH, phase_and_epoch

    if BROWSER_IDLE_TIMEOUT_SECONDS <= 0:
        return 0.0
    phase, _ = phase_and_epoch(now)
    if phase in (PHASE_LIVE, PHASE_LUNCH):
        return BROWSER_IDLE_TIMEOUT_SECONDS
    return BROWSER_IDLE_TIMEOUT_CLOSED_SECONDS


def _arm_idle_timer() -> None:
    """最后一个借用者离开时排一个回收定时器。调用方必须已持有 ``_lock``。

    用 ``call_later`` 而不是轮询循环：到点即拆，空闲期一次也不唤醒。全仓现有的
    ``create_task`` 全是请求内的，这是唯一一个常驻定时器，所以刻意做成"没有借用
    者时才存在"——有人在用的时候它是被撤掉的状态。

    超时值在**排定时器的这一刻**定下，不随时段变化重排。15:59 排下的定时器因此会
    按盘中口径留到 17:29，每天最多多留一个窗口；要跟着时段走就得周期性唤醒重算，
    那会毁掉上面那条"空闲期一次也不唤醒"。
    """
    global _idle_timer
    _cancel_idle_timer()
    timeout = idle_timeout_seconds()
    if timeout <= 0 or _browser is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _idle_timer = loop.call_later(timeout, _on_idle_timeout)


def _on_idle_timeout() -> None:
    """定时器回调。留住任务引用，否则可能在跑完之前被 GC 掉。"""
    global _idle_task
    _idle_task = asyncio.ensure_future(_close_if_idle())


async def _close_if_idle() -> None:
    async with _lock:
        if _browser_users > 0 or _browser is None:
            # 定时器排下之后又来了请求。撤销由 browser_lease 负责，这里只是兜底。
            return
        logger.info(
            "浏览器空闲 %.0f 分钟，回收实例", BROWSER_IDLE_TIMEOUT_SECONDS / 60
        )
        await _close_browser_locked()


async def close_browser():
    """服务退出时调用，清理资源。"""
    async with _lock:
        _cancel_idle_timer()
        await _close_browser_locked()


async def _close_browser_locked():
    """真正的拆除。调用方必须已持有 ``_lock``。"""
    global _playwright, _browser, _context, _identity
    # 身份是从具体这个构建探出来的，换浏览器要重探。
    _identity = None
    if _browser:
        await _browser.close()
        _browser = None
        _context = None
    if _playwright:
        await _playwright.stop()
        _playwright = None


class FundFlowPageUnavailable(RuntimeError):
    """该标的没有资金流向页面（三大指数之外的指数）。"""


class FundFlowPageRefused(RuntimeError):
    """页面加载成功，但资金流接口拒绝了请求。

    观察到的现象，不含机制推断：对 ``/fflow/`` 的请求在发出约 240 毫秒后以
    ``net::ERR_EMPTY_RESPONSE`` 失败——连接建立后服务端一个字节都没回就关闭。
    这不是慢：等满 10 秒也没有迟到的响应，而页面自己只轮询今日、从不重发历史。
    页面框架照常渲染，数据区留空。

    2026-09-04 15:50 抓到了机制：被拒时页面同时跑完整套滑块验证，且全部 200 ——
    ``websitecaptcha/api/checkuser``、``websitecaptcha/slidervalid``、
    ``smartvcode2.../Titan/api/captcha/get``、``icon_slide.png``，DOM 里挂着
    ``<iframe class="popwscps_d_iframe">``。也就是说风控判定这个出口 IP 需要过
    滑块，空响应就是风控本身，滑块是它给的解法。``captcha_present`` 就是从这些
    痕迹认出来的，只用于把原因写进错误信息。

    这种拒绝至少有两种时长，别把它们当成一回事：

    - **瞬时**：立刻重试就过。2026-09-04 15:51 的 SH512480 第一次
      ``blocked_captcha``、593 毫秒后的第二次拿到 ``today=True history=121``。
      早先 8 轮全新浏览器的观察也是"成功集中在前两次尝试"。``MAX_LOADS=2``
      就是为这一种设的，删掉它会白丢这些本可以拿到的数据。
    - **持续**：分钟级，重试无用。2026-09-04 15:35-15:50 实测背靠背 10 次全拒、
      静默 75 秒后 4 次全拒、16 分钟后仍拒。这一种只能等，多试只是白付页面加载。

    两者在单次日志里无法区分，所以现在的策略是"最多试两次然后放弃"——对瞬时态
    足够，对持续态最多浪费一次。要给持续态加长冷却，得先在目标环境上采够"进入
    风控 -> 恢复"的时间分布，否则冷却会在风控解除后继续空转。

    有头模式加上不关页面之所以"稳定能取到"，是因为人能看见并手动过掉滑块，
    过完的会话被保留下来复用——不是有头本身躲过了检测。实测无人值守的有头模式
    每次都丢弃页面时是 0/12，比无头还差。
    """


# 兼容旧名字。
FundFlowPageBlocked = FundFlowPageRefused


async def _race_with_refusal(coro, refused: asyncio.Event):
    """等 coro 完成，但一旦资金流接口被拒就立刻放弃。

    固定超时在这里是个两难：给短了，冷启动的页面来不及填表（实测 4 秒不够、
    需要十几秒）；给长了，端点被拒时每次都白等满。用"被拒"这个事件抢答就不用
    折中——正常时按页面自己的速度返回（热加载约 0.5 秒），被拒时立即返回。
    """
    task = asyncio.ensure_future(coro)
    refusal = asyncio.ensure_future(refused.wait())
    try:
        await asyncio.wait(
            {task, refusal}, return_when=asyncio.FIRST_COMPLETED
        )
        if refusal.done() and not task.done() and REFUSAL_GRACE_SECONDS > 0:
            # 被拒之后页面脚本会自己重发一次，给它几秒；等到了就当没被拒过。
            await asyncio.wait({task}, timeout=REFUSAL_GRACE_SECONDS)
    finally:
        for pending in (task, refusal):
            if not pending.done():
                pending.cancel()
        # 取一次异常，避免 "never retrieved" 告警。
        if task.done() and not task.cancelled():
            task.exception()


# 页面上两块数据由不同端点填充，而且会独立失败：2026-09-04 09:49 的抓包里
# fflow/kline/get 返回 200 而 fflow/daykline/get 被拒，页面就是今日有值、历史
# 为空。所以抢答必须各盯各的，否则一个失败会连累另一个。
#
# 只认 /fflow/：同一次抓包里 qt/stock/get 也失败了，而今日一栏照样填出了
# 9443.9402万——它是页头行情和延时提示（cb=quotedelaytip0）用的，不供给这两块
# 数据。把它算成失败信号会凭空掐掉今日的等待，让今日一栏变成一串 0。
TODAY_ENDPOINTS = ("/fflow/kline/get",)
HISTORY_ENDPOINTS = ("/fflow/daykline/get",)


async def _wait_for_today(page, refused: asyncio.Event) -> None:
    """等今日一栏的 Ajax 填充完成。超时不算错：停牌或非交易时段本就是空的。"""

    async def wait():
        try:
            await page.wait_for_selector("text=今日主力净流入", timeout=_FUND_FLOW_TODAY_SELECTOR_TIMEOUT_MS)
            await page.wait_for_function(WAIT_FOR_DATA_JS, timeout=_FUND_FLOW_TODAY_DATA_TIMEOUT_MS)
        except Exception:
            pass

    await _race_with_refusal(wait(), refused)


async def _wait_for_history(page, refused: asyncio.Event) -> None:
    """等历史表的 Ajax 填充完成。"""

    async def wait():
        try:
            await page.wait_for_selector(
                f"#{HISTORY_TABLE_ID} tbody tr",
                timeout=int(FUND_FLOW_PAGE_TABLE_WAIT_SECONDS * 1000),
            )
        except Exception:
            pass

    await _race_with_refusal(wait(), refused)


async def load_fund_flow_page(
    symbol: str,
    context: BrowserContext,
    *,
    loads: int = 1,
    satisfies=None,
    stats: dict | None = None,
) -> FundFlowPage:
    """加载页面，解析出今日与历史两块。

    今日和历史都在同一个页面上、都由 ``/fflow/`` 接口填充，所以分两次加载既浪费
    一次 Chromium，又多一次被拒的机会。两个等待并发进行，耗时上限与合并前一致。

    ``loads`` 是这一个 tab 允许的加载次数：第一次 goto，页面空着但没被拒（冷启动没填
    完、开盘前）就在同一个 tab 上 reload。实测 reload 便宜一半——同一标的第二次加载
    p50 0.240s，而关掉再开新 tab 是 0.452s。

    **被拒不 reload。** 同一个 tab 刷新带不走滑块，新 tab 才带得走：09-07 线上日志
    首加载被拒后靠重试救回的 10 次里，新 tab 7 次、reload 3 次。被拒直接抛给
    ``_load_page_shared``，由它决定还要不要换 tab。缺的那一块是接口拒的（今日到了、
    历史被拒，或反过来）也不再加载，再来一次只是再被拒一次；拿到的那块交给调用方。

    ``stats`` 给调用方回填 ``loads``（实际加载次数）和 ``refused``（被拒且仍缺的块）。

    reload 刻意留在同一段信号量持有区间内：整个浏览器同时开着的 tab 数是靠
    ``SEMAPHORE`` 隐式限住的（页面在这段区间里创建也在这段区间里关闭），tab 一旦
    活过这段区间，那个上限就失效了——4 个标的并发时会变成 4 个 tab、每个约 120 MiB。
    """
    wait_started_at = time.perf_counter()
    await SEMAPHORE.acquire()
    semaphore_wait = time.perf_counter() - wait_started_at
    outcome = "error"
    url = None
    how = "-"
    started_at = time.perf_counter()
    # 这一次加载有没有自己记过日志。日志是一次加载一行，而 unsupported 和加载途中
    # 抛出的异常根本走不到那一行，靠这个标记在 finally 里补记，别让它们在日志里消失。
    logged = True
    try:
        url = get_fund_flow_url(symbol)
        if url is None:
            outcome = "unsupported"
            logged = False
            raise FundFlowPageUnavailable(symbol)

        page = await context.new_page()
        try:
            # 必须在 goto 之前：覆盖是 per-target 的，导航之后再装，这一次请求的
            # sec-ch-ua 已经带着 HeadlessChrome 发出去了。reload 不用重装。
            await disguise_page(page)

            # 拦截无用资源，降低带宽和 CPU。路由是页面级的，reload 之后依旧生效。
            async def block_route(route):
                await route.abort()

            for pattern in BLOCKED_PATTERNS:
                await page.route(pattern, block_route)

            if stats is None:
                stats = {}
            stats["loads"] = 0
            stats["refused"] = set()
            last_refusal = None
            parsed = None
            for index in range(max(1, loads)):
                if index:
                    delay = await _sleep_before_retry()
                    logger.info(
                        "资金流向页面没数据，同一 tab reload symbol=%s 第%d/%d次 "
                        "等待=%.0fms",
                        symbol,
                        index + 1,
                        loads,
                        delay * 1000,
                    )
                started_at = time.perf_counter()
                how = "reload" if index else "new_tab"
                outcome = "error"
                logged = False
                parsed, last_refusal, refused_blocks = await _load_once(
                    page, symbol, url, reload=bool(index)
                )
                stats["loads"] += 1
                stats["refused"] = refused_blocks
                outcome = (
                    "blocked_captcha"
                    if last_refusal is not None and last_refusal.captcha
                    else "blocked" if last_refusal is not None
                    else f"today={parsed.has_today} history={len(parsed.history)}"
                    if parsed is not None else "empty"
                )
                _log_page_load(
                    symbol,
                    url,
                    how,
                    outcome,
                    semaphore_wait if not index else 0.0,
                    time.perf_counter() - started_at,
                )
                logged = True
                if last_refusal is not None:
                    # 被拒：不在这个 tab 上 reload，交给上层换 tab（或放弃）。
                    break
                if parsed is None:
                    continue
                if satisfies is None or satisfies(parsed):
                    return parsed
                if refused_blocks:
                    # 缺的那一块是接口拒的，reload 填不上；把拿到的这块交出去。
                    return parsed
            if parsed is not None:
                # 拿到了数据但不满足调用方要的那一块，交给上层决定要不要换 tab 再试。
                return parsed
            raise last_refusal or FundFlowPageError(
                f"{symbol} 页面既无今日数据也无历史表"
            )
        finally:
            if BROWSER_KEEP_PAGES:
                # 调试模式：留着页面供人工观察。每个页面是一个独立渲染进程，实测
                # 约 120 MiB，会持续占着，只在排查时开。
                logger.info("调试模式保留页面 symbol=%s url=%s", symbol, url)
            else:
                await page.close()
    finally:
        if not logged:
            _log_page_load(
                symbol,
                url or "-",
                how,
                outcome,
                semaphore_wait,
                time.perf_counter() - started_at,
            )
        SEMAPHORE.release()


def _log_page_load(
    symbol: str,
    url: str,
    how: str,
    outcome: str,
    semaphore_wait: float,
    service: float,
) -> None:
    """一次页面加载记一行。同一个 tab 上的 reload 也是一行，用 how 区分。

    semaphore_wait 只在这个 tab 的第一次加载上有意义：reload 时名额早已在手。
    """
    request_id, tool, _ = log_context()
    logger.info(
        "Realtime fund flow page request_id=%s tool=%s symbol=%s url=%s "
        "how=%s outcome=%s semaphore_wait=%.3fs service=%.3fs",
        request_id,
        tool,
        symbol,
        url,
        how,
        outcome,
        semaphore_wait,
        service,
    )


class _PageRefusal(FundFlowPageRefused):
    """带上"是不是滑块"的被拒，好让日志分开 blocked 和 blocked_captcha。"""

    def __init__(self, message: str, *, captcha: bool) -> None:
        super().__init__(message)
        self.captcha = captcha


#: 历史表的来源接口。页面自己也调它，只是用的 JSONP。
_HISTORY_API = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
_HISTORY_FIELDS2 = ",".join(f"f{i}" for i in range(51, 66))
#: 在页面里取一次历史的上限。页面已经在手上，这只是一次同域 XHR。
_HISTORY_FETCH_TIMEOUT_MS = 8000


def _history_api_url(symbol: str) -> str | None:
    """这个标的的历史资金流接口地址。算不出 secid 就返回 None。

    secid 一律问 ``FundFlowRequest``，**不在这里自己拼**：按纯代码猜市场是有洞的，
    沪市 5 开头的基金会被判成深市，``SH512480`` 算出 ``0.512480`` 后东财回 0 行——
    那是线上发生过的事（见 ``FundFlowRequest.exchange`` 的注释）。两处各拼一套
    正是那个 bug 的成因，所以这里只负责把参数摆对：第一个位置参数是**纯六位码**，
    带前缀的写法要放进 ``symbol``，它才是判市场的权威依据。
    """
    from .fund_flow_source import FundFlowRequest

    # 必须**正好**六位。只判非空不够：``沪深300`` 这种写法能抠出 ``300``，拼成
    # ``secid=0.300`` 照样是个格式合法的请求，上游回 0 行——静默取错比取不到糟。
    pure_code = "".join(filter(str.isdigit, symbol))
    if len(pure_code) != 6:
        return None
    try:
        secid = FundFlowRequest(pure_code, symbol=symbol).secid
    except Exception:
        return None
    return (f"{_HISTORY_API}?lmt=0&klt=101&secid={secid}"
            f"&fields1=f1,f2,f3,f7&fields2={_HISTORY_FIELDS2}"
            f"&ut=b2884a393a59ad64002292a3e90d46a5")


async def _fetch_history_in_page(page, symbol: str) -> list:
    """在已经打开的资金流页面里，自己把历史表取回来。

    **为什么页面自己取不到而这样取得到**：页面填那张表用的是 JSONP——
    ``<script src="...fflow/daykline/get?cb=jQuery...">``。东财会拒掉这种请求
    （浏览器侧表现为 ``net::ERR_EMPTY_RESPONSE``），却放行同一个 URL 的 XHR。
    2026-09-12 在同一个页面、同一时刻、用页面自己那个 URL 实测：页面的 JSONP 失败，
    ``fetch()`` 连续三次都是 HTTP 200、120 行。同期服务端直连该接口是 0/15。

    所以这不是重试——重试同一条 JSONP 只会再被拒一次，页面自己已经试过了。

    取不到一律返回空列表：这是给空表补数的一条额外路径，它自己失败只能回到
    "没有历史"，不能把这次页面加载的其余成果（今日块、页头行情）带下水。
    """
    url = _history_api_url(symbol)
    if url is None:
        logger.debug("页面内取历史资金流跳过 %s：拼不出 secid", symbol)
        return []
    try:
        payload = await page.evaluate(
            # 失败要带着**原因**回来，不能塌成 null。三种失败的处置完全不同：
            #   TypeError: Failed to fetch  连接被拒或缺 CORS 头 —— 这一维没救，换源
            #   AbortError                  超时 —— 预算给小了，调 _HISTORY_FETCH_TIMEOUT_MS
            #   SyntaxError: Unexpected '<' 回的是 HTML 不是 JSON —— 多半是滑块/拦截页
            #   HTTP 4xx/5xx                请求到了但被拒 —— 看状态码和 ut/secid
            # 塌成 null 的代价是实测过的：线上 10/10 失败，日志只说得出"没拿到"。
            # 顺带带上 ms：区分"立刻被拒"和"耗到超时"，光看状态码看不出来。
            """async ([u, ms]) => {
                const ctrl = new AbortController();
                const timer = setTimeout(() => ctrl.abort(), ms);
                const t0 = Date.now();
                try {
                    const r = await fetch(u, {credentials: 'include', signal: ctrl.signal});
                    if (!r.ok) {
                        return {__fail: 'http', status: r.status, ms: Date.now() - t0};
                    }
                    return await r.json();
                } catch (e) {
                    return {__fail: 'throw', name: e && e.name ? e.name : 'Error',
                            message: String((e && e.message) || e), ms: Date.now() - t0};
                } finally {
                    clearTimeout(timer);
                }
            }""",
            [url, _HISTORY_FETCH_TIMEOUT_MS],
        )
    except Exception as error:
        # 这一族日志都在 DEBUG：结果本身已经由调用方的 ``outcome=...history=N``
        # 在 INFO 记着了，这里补的是**为什么**。main.py 把 finmcp 这个 logger 固定设成
        # DEBUG，所以它们在任何部署上都会落盘，不存在"调了级别就看不见"。
        #
        # 关键是**一条都不能少**：原先只有这一条打 DEBUG、另外三条直接静默 return，
        # 于是 history=0 时查不出是"没进来补"还是"补了没补上"，而这两件事的排查方向
        # 正好相反（AGENTS §二：每一级失败留下能定位到源的日志）。
        logger.debug("页面内取历史资金流失败 %s: %s: %s",
                    symbol, type(error).__name__, error)
        return []
    if payload is None:
        # 理论上到不了这里（JS 的每条路径都带原因返回），留着是因为
        # page.evaluate 的返回值经过一次 JSON 通道，塞进来个 null 也不该崩。
        logger.debug("页面内取历史资金流没拿到 %s：页面返回 null", symbol)
        return []
    if isinstance(payload, dict) and payload.get("__fail"):
        if payload["__fail"] == "http":
            logger.debug("页面内取历史资金流被拒 %s：HTTP %s，耗时 %sms",
                        symbol, payload.get("status"), payload.get("ms"))
        else:
            logger.debug("页面内取历史资金流报错 %s：%s: %s，耗时 %sms",
                        symbol, payload.get("name"), payload.get("message"),
                        payload.get("ms"))
        return []
    if not isinstance(payload, dict):
        logger.debug("页面内取历史资金流返回了意料之外的类型 %s: %s",
                    symbol, type(payload).__name__)
        return []
    data = payload.get("data")
    klines = data.get("klines") if isinstance(data, dict) else None
    rows = rows_from_klines(klines)
    if not rows:
        logger.debug("页面内取历史资金流拿到空表 %s：rc=%s klines=%s",
                    symbol, payload.get("rc"),
                    "None" if klines is None else len(klines))
        return []
    logger.debug("页面内取回历史资金流 %s rows=%d（页面自己那次 JSONP 是空的）",
                symbol, len(rows))
    return rows


async def _load_once(page, symbol: str, url: str, *, reload: bool):
    """在给定页面上跑一次加载。

    返回 ``(解析结果 或 None, 被拒异常 或 None, 被拒且仍缺的块)``。第三项是
    ``{"today", "history"}`` 的子集：接口断连过、页面自己重发也没补上的那一块。
    调用方据此决定还要不要重试——缺的块是接口拒的，再加载只是再被拒一次。
    """
    refused: list = []
    today_refused = asyncio.Event()
    history_refused = asyncio.Event()

    def on_request_failed(request) -> None:
        # 被拒的特征是资金流接口被直接断连，而页面框架本身加载成功。
        failed_url = request.url
        if any(part in failed_url for part in TODAY_ENDPOINTS):
            refused.append(failed_url)
            today_refused.set()
        elif any(part in failed_url for part in HISTORY_ENDPOINTS):
            refused.append(failed_url)
            history_refused.set()

    # 监听器现挂现摘：refused 是这一次的账，不能跨 reload 累计。
    page.on("requestfailed", on_request_failed)
    progress = _active_page_progress.get()
    started = time.perf_counter()
    history_task = None
    today_at = None
    history_at = None
    goto_elapsed = 0.0

    async def wait_history():
        nonlocal history_at
        await _wait_for_history(page, history_refused)
        history_at = time.perf_counter() - started
    try:
        if reload:
            await page.reload(wait_until="domcontentloaded", timeout=_FUND_FLOW_NAV_TIMEOUT_MS)
        else:
            await page.goto(url, wait_until="domcontentloaded", timeout=_FUND_FLOW_NAV_TIMEOUT_MS)
        goto_elapsed = time.perf_counter() - started
        history_task = asyncio.create_task(wait_history())
        await _wait_for_today(page, today_refused)
        if progress is not None:
            content = await page.content()
            try:
                today_page = parse_fund_flow_page(content)
            except FundFlowPageError:
                today_page = None
            if today_page is not None and today_page.has_complete_today:
                today_at = time.perf_counter() - started
                if history_at is None:
                    # A DOM snapshot may contain a history row still being
                    # filled. It must not outrank the complete today fields or
                    # become a history-cache hit for a later full consumer.
                    today_page = replace(today_page, history=[])
                await eastmoney_auth.remember_from_context(getattr(page, "context", None))
                # Let already scheduled consumers register their demand before
                # deciding to close the tab. This is a scheduling turn, not a
                # timed grace period or an extra browser load.
                await asyncio.sleep(0)
                # A full/pinned consumer keeps the same tab alive. Without one,
                # do not wait for history or issue a history XHR just for brief.
                if not progress.history_waiters:
                    progress.today_only_complete = True
                    return today_page, None, set()
                if not progress.today.done():
                    progress.today.set_result(today_page)
        await history_task
        content = await page.content()
        # 这个页面本来就在 .eastmoney.com 上，加载时 JS 已经把 nid18 写好了。顺手
        # 读一次，纯 API 那条路就不必再单独开一个浏览器去采（见 eastmoney_auth）。
        # 用 getattr 取 context：这里是取数路径，取凭据这件事不能因为拿不到 context
        # 就把这次取数搞掉——它是白捡的，不是必需的。
        await eastmoney_auth.remember_from_context(getattr(page, "context", None))
    finally:
        page.remove_listener("requestfailed", on_request_failed)
        if history_task is not None:
            if not history_task.done():
                history_task.cancel()
            await asyncio.gather(history_task, return_exceptions=True)
        request_id, tool, _ = log_context()
        logger.debug(
            "Fund flow page readiness request_id=%s tool=%s symbol=%s "
            "goto=%.3fs today_ready=%s history_wait_done=%s elapsed=%.3fs history_required=%s",
            request_id, tool, symbol, goto_elapsed,
            "-" if today_at is None else f"{today_at:.3f}s",
            "-" if history_at is None else f"{history_at:.3f}s",
            time.perf_counter() - started,
            progress is None or bool(progress.history_waiters),
        )

    try:
        parsed = parse_fund_flow_page(content)
    except FundFlowPageError:
        parsed = None

    # 页面那张历史表是空的，就在同一个页面里自己把它取回来。理由见
    # _fetch_history_in_page：页面用 JSONP，东财拒 JSONP 放行 XHR。
    #
    # 进不进这个分支要留一行：``outcome=today=True history=0`` 只说得出结果，
    # 说不出是"没进来补"还是"补了没补上"，而这两件事的排查方向完全不同。
    if parsed is not None and not parsed.history:
        logger.debug("页面历史表为空，尝试在页面内取回 %s", symbol)
        xhr_started = time.perf_counter()
        rows = await _fetch_history_in_page(page, symbol)
        request_id, tool, _ = log_context()
        logger.debug(
            "Fund flow page history_xhr request_id=%s tool=%s symbol=%s "
            "elapsed=%.3fs rows=%d",
            request_id, tool, symbol, time.perf_counter() - xhr_started, len(rows),
        )
        if rows:
            parsed.history = rows
            history_refused.clear()

    # 页面渲染成功但两块都没值，同时相关请求被拒。停牌和开盘前也会得到空值，
    # 但那时不会有请求失败，所以两个条件必须同时成立才算"被拒"。
    refused_blocks = set()
    if today_refused.is_set() and not (parsed is not None and parsed.has_today):
        refused_blocks.add("today")
    if history_refused.is_set() and not (parsed is not None and parsed.history):
        refused_blocks.add("history")

    got_nothing = parsed is None or (not parsed.history and not parsed.has_today)
    if got_nothing and refused:
        captcha = parsed is not None and parsed.captcha_present
        reason = (
            # 只写观察事实，不写机制推断：实测存在"弹了滑块但数据加载成功"，
            # "过验证前接口不会返回数据"是过强的推断。
            "检测到滑块验证且资金流接口请求失败，未取得有效数据"
            if captcha
            else "页面数据区为空"
        )
        return None, _PageRefusal(
            f"{symbol} 资金流接口拒绝了 {len(refused)} 个请求（空响应），{reason}",
            captcha=captcha,
        ), refused_blocks
    if parsed is None:
        return None, None, refused_blocks
    return parsed, None, refused_blocks


def _page_to_realtime_dict(symbol: str, page: FundFlowPage) -> dict:
    """把解析结果转成实时资金流的既有返回结构。

    净额取原样文本、占比取解析后的百分数，与之前 PARSE_JS 的行为逐字一致，包括
    占位符回落成 ``"0"``。名称取页面上第一个 ``.title`` 的原文，也和
    ``document.querySelector('.title')`` 一致。
    """
    text = page.today_text
    # 与 PARSE_JS 的 get() 一致：空串和 - / -- 都回落成 "0"，而不是把占位符原样
    # 输出。这一层是给报告直接打印的，不是给计算用的。
    placeholders = {"", "-", "--"}

    def amount(field_id: str) -> str:
        raw = (text.get(field_id) or "").strip()
        return "0" if raw in placeholders else raw

    def ratio(field_id: str) -> float:
        value = parse_percent(text.get(field_id, ""))
        return 0.0 if value is None else value

    return {
        "标的名称":      get_fund_flow_display_name(symbol, page.title_text),
        "主力净流入":    amount("f62"),
        "主力净比(%)":   ratio("f184"),
        "超大单净流入":  amount("f66"),
        "超大单净比(%)": ratio("f69"),
        "大单净流入":    amount("f72"),
        "大单净比(%)":   ratio("f75"),
        "中单净流入":    amount("f78"),
        "中单净比(%)":   ratio("f81"),
        "小单净流入":    amount("f84"),
        "小单净比(%)":   ratio("f87"),
    }


# ── 页面级单飞 ────────────────────────────────────────────
# 外层 _inflight 管的是消费者取消语义（预取可以被丢弃）；这一层管的是"同一个页面
# 不要为今日和历史各加载一次"。两者时间上会重叠：实时预取在 process_item 开头就
# 启动，而资金流兜底在数据 gather 之后才决定要不要走。
_page_inflight: dict[str, asyncio.Task] = {}
#: 每个在飞页面任务的等待者数。fetch_page_shared 用它决定最后一个消费者离开时
#: 要不要取消任务——shield 只保护"还有别人在等"的情形。
_page_inflight_waiters: dict[str, int] = {}


class _PageProgress:
    def __init__(self):
        self.today = asyncio.get_running_loop().create_future()
        self.history_waiters = 0
        self.bypass_breaker = False
        self.today_only_complete = False


_page_progress: dict[str, _PageProgress] = {}
_active_page_progress = contextvars.ContextVar("fund_flow_page_progress", default=None)
# 已解析结果的短期复用：key -> (完成时刻, 结果)。单飞只覆盖并发，这一层覆盖
# "一次请求里两个用途先后要同一个页面"。
_page_cache: dict[str, tuple[float, FundFlowPage]] = {}


def _cached_page(
    key: str, *, require_history: bool, require_today: bool
) -> FundFlowPage | None:
    """取可复用的解析结果，但只在它满足调用方的需求时。

    页面的两块由不同端点填充、会独立失败，所以一次加载可能只拿到其中一块。把这
    种残缺结果交给需要另一块的调用方，等于用缓存把一次失败固化下来：而那两个端点
    是间歇性可用的，隔几秒重新加载相当有机会拿到。2026-09-04 10:48 就是如此——
    实时路径拿到 today=True history=0，兜底复用了它，于是报告有实时、没历史。
    """
    if FUND_FLOW_PAGE_REUSE_SECONDS <= 0:
        return None
    entry = _page_cache.get(key)
    if entry is None:
        return None
    cached_at, page = entry
    if time.monotonic() - cached_at > FUND_FLOW_PAGE_REUSE_SECONDS:
        _page_cache.pop(key, None)
        return None
    if require_history and not page.history:
        return None
    if require_today and not page.has_today:
        logger.debug("资金流向页面不复用 key=%s reason=%s", key,
                     "history-only" if page.history else "today-not-ready")
        return None
    return page


def _remember_page(key: str, page: FundFlowPage) -> None:
    if FUND_FLOW_PAGE_REUSE_SECONDS <= 0:
        return
    previous = _page_cache.get(key)
    if (previous is not None and previous[1].today == page.today
            and len(previous[1].history) > len(page.history)
            and time.monotonic() - previous[0] <= FUND_FLOW_PAGE_REUSE_SECONDS):
        # A today's-only waiter can resume after the full waiter cached history.
        # Keep that richer result and its original age.
        return
    _page_cache[key] = (time.monotonic(), page)
    # 只保留还在窗口内的条目：标的数不设上限，靠过期回收即可。
    deadline = time.monotonic() - FUND_FLOW_PAGE_REUSE_SECONDS
    for stale in [k for k, (at, _) in _page_cache.items() if at < deadline]:
        _page_cache.pop(stale, None)


def _complete_page_inflight(symbol: str, task: asyncio.Task) -> None:
    if _page_inflight.get(symbol) is task:
        _page_inflight.pop(symbol, None)
        _page_inflight_waiters.pop(symbol, None)
        progress = _page_progress.pop(symbol, None)
        if progress is not None and not progress.today.done():
            progress.today.cancel()
    if not task.cancelled():
        task.exception()  # 取一次异常，避免"never retrieved"告警


def _satisfies(page: FundFlowPage, require_history: bool, require_today: bool) -> bool:
    if require_history and not page.history:
        return False
    if require_today and not page.has_today:
        return False
    return True


async def _sleep_before_retry() -> float:
    """reload 之前随机等一小会儿，返回实际等待的秒数（供日志核对）。

    没拿到数据后 0 毫秒就刷新同一个页面是个机器节奏。这一觉睡在信号量持有区间
    内——tab 必须留着才能 reload，换不来名额，只能认这点占用；区间上界因此要和
    FALLBACK_WAIT_SECONDS 一起看。
    """
    low, high = FUND_FLOW_PAGE_RETRY_DELAY_MS
    if high <= 0:
        return 0.0
    delay = random.uniform(low, high) / 1000
    await asyncio.sleep(delay)
    return delay


_FUND_FLOW_NAV_TIMEOUT_MS = 25000
_FUND_FLOW_TODAY_SELECTOR_TIMEOUT_MS = 10000
_FUND_FLOW_TODAY_DATA_TIMEOUT_MS = 12000


def realtime_page_budget_seconds() -> float:
    """允许冷启动、既有排队和各次页面加载的完整等待。"""
    from ..config import BATCH_CONCURRENCY, FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS

    _, retry_high = FUND_FLOW_PAGE_RETRY_DELAY_MS
    ready = max((_FUND_FLOW_TODAY_SELECTOR_TIMEOUT_MS + _FUND_FLOW_TODAY_DATA_TIMEOUT_MS) / 1000,
                FUND_FLOW_PAGE_TABLE_WAIT_SECONDS)
    load = _FUND_FLOW_NAV_TIMEOUT_MS / 1000 + ready + REFUSAL_GRACE_SECONDS
    page = FUND_FLOW_PAGE_MAX_LOADS * load + max(0, FUND_FLOW_PAGE_MAX_LOADS - 1) * retry_high / 1000
    # Playwright 冷启动；同批及已准入的 4 标的批次可能在浏览器槽位前排队。
    waves = (4 * BATCH_CONCURRENCY + BROWSER_MAX_PAGES - 1) // BROWSER_MAX_PAGES
    return 30.0 + FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS + max(1, waves) * page


async def _load_page_shared(
    symbol: str, *, require_history: bool = False, require_today: bool = False
) -> FundFlowPage:
    """加载页面；没拿到调用方要的那一块时按配置多试几次。

    重试条件是"这次拿到的还不满足调用方"，不只是"被拒"：一次加载可能只拿到两块
    中的一块，而调用方要的恰好是另一块。

    次数上限见 FUND_FLOW_PAGE_MAX_LOADS 的注释——它数的是页面加载次数，
    不是 tab 数。一个 tab 消耗两次（goto + reload），所以默认 2 就是"一个 tab 试
    两次"，与改动前的总加载次数一致；调到 3 才会开第二个 tab。

        1 次  新 tab + goto
        2 次  同一个 tab reload
        3 次  关掉，开下一个 tab + goto
        4 次  reload
    """
    # 整段重试盖在一次借用里：中途被空闲回收拆掉浏览器，会让 tab 和 CDP 覆盖一起
    # 失效，而被拒之后的重试正是最需要稳定的时候。
    async with browser_lease() as context:
        # 熔断器只拦实时那条路（require_today）：它防的是滑块被连发喂大。历史兜底
        # 是付费网关之前的最后一级免费途径，必须每次都真加载——它被熔断的话，请求
        # 直接落到网关付积分，而页面还有逐次成功的可能。历史路径也不喂这个熔断器：
        # 它的成败与"实时要不要停"无关。
        progress = _active_page_progress.get()
        if (require_today and not (progress and (progress.bypass_breaker or progress.history_waiters))
                and _PAGE_BREAKER.should_skip()):
            # 浏览器层刚被连续拒过：这一刻再加载只会把滑块续下去，直接告诉调用方没有。
            raise FundFlowPageRefused(f"{symbol} 浏览器层熔断中，暂不加载页面")
        budget = FUND_FLOW_PAGE_MAX_LOADS
        predicate = lambda page: _satisfies(
            page, require_history or bool(progress and progress.history_waiters), require_today
        )
        last_error = None
        used = 0

        while used < budget:
            # 每个 tab 最多两次加载：goto，空着但没被拒就 reload。剩余预算不足就少给。
            loads = min(2, budget - used)
            stats: dict = {}
            try:
                page = await load_fund_flow_page(
                    symbol, context, loads=loads, satisfies=predicate, stats=stats
                )
            except FundFlowPageRefused as e:
                # 被拒时 load_fund_flow_page 只加载了一次就抛出来，按实际次数记账。
                used += stats.get("loads", loads)
                last_error = e
                if used < budget:
                    logger.info(
                        "资金流向页面被拒，换一个 tab symbol=%s 已用%d/%d次加载",
                        symbol,
                        used,
                        budget,
                    )
                    continue
                if require_today:
                    _PAGE_BREAKER.record(success=False)
                raise
            used += stats.get("loads", loads)
            if predicate(page):
                if require_today:
                    _PAGE_BREAKER.record(success=True)
                return page
            refused = stats.get("refused") or set()
            if refused:
                # 缺的那一块是接口拒的，换 tab 也填不上。只有"要今日却被拒"才喂给熔断器：
                # 历史那一块在 main 身份下本来就有一半被拒，不能让它把实时停掉。
                logger.info(
                    "资金流向页面缺的那块被接口拒绝，不再重试 symbol=%s 今日=%s 历史=%d 被拒=%s",
                    symbol,
                    page.has_today,
                    len(page.history),
                    ",".join(sorted(refused)),
                )
                if require_today and "today" in refused:
                    _PAGE_BREAKER.record(success=False)
                return page
            if used >= budget:
                return page
            logger.info(
                "资金流向页面数据不全，换一个 tab symbol=%s 已用%d/%d次加载 今日=%s 历史=%d",
                symbol,
                used,
                budget,
                page.has_today,
                len(page.history),
            )

        raise last_error if last_error else FundFlowPageError(f"{symbol} 页面加载失败")


async def fetch_page_shared(
    symbol: str, *, require_history: bool = False, require_today: bool = False,
    bypass_breaker: bool = False,
) -> FundFlowPage:
    """同一标的的页面加载只做一次，今日与历史两个用途共享结果。

    require_* 声明调用方要哪一块：今日五档完整时交付今日快照，历史等待者继续
    使用同一个 tab。今日字段不全时仍等完整加载，不能因提前返回少一档数据。

    等待者计数：shield 保证一个等待者被取消不打断另一个；但**最后一个**消费者
    离开时任务还在白跑（一次页面加载 ~120 MiB 内存加十几秒事件循环），所以
    没人等了就把任务取消。取消前先从登记表摘掉，新请求不会附到一个正在取消的
    任务上。
    """
    key = page_key(symbol)
    cached = _cached_page(
        key, require_history=require_history, require_today=require_today
    )
    if cached is not None:
        logger.debug("资金流向页面复用解析结果 symbol=%s key=%s", symbol, key)
        return cached
    task = _page_inflight.get(key)
    if task is None or task.done():
        progress = _PageProgress()

        async def load():
            token = _active_page_progress.set(progress)
            try:
                return await _load_page_shared(
                    symbol, require_history=require_history, require_today=require_today
                )
            finally:
                _active_page_progress.reset(token)

        task = asyncio.create_task(load())
        _page_inflight[key] = task
        _page_progress[key] = progress
        task.add_done_callback(
            lambda completed, k=key: _complete_page_inflight(k, completed)
        )
    progress = _page_progress[key]
    # Calls without a declared need retain the legacy complete-load behavior.
    needs_history = require_history or not require_today
    progress.history_waiters += int(needs_history)
    progress.bypass_breaker |= bypass_breaker
    _page_inflight_waiters[key] = _page_inflight_waiters.get(key, 0) + 1
    try:
        # shield：一个等待者被取消不能中断另一个等待者需要的加载。
        if require_today and not require_history:
            await asyncio.wait({task, progress.today}, return_when=asyncio.FIRST_COMPLETED)
            if progress.today.done() and not progress.today.cancelled():
                page = progress.today.result()
            else:
                page = await asyncio.shield(task)
        else:
            page = await asyncio.shield(task)
        if needs_history and progress.today_only_complete and not page.history:
            # A history consumer can join after the tab has committed to close
            # but before its task completes. It must make its own full attempt,
            # rather than inheriting the earlier caller's today-only result.
            return await fetch_page_shared(
                symbol, require_history=require_history, require_today=require_today,
                bypass_breaker=bypass_breaker,
            )
        _remember_page(key, page)
        return page
    finally:
        progress.history_waiters -= int(needs_history)
        if _page_inflight.get(key) is task:
            remaining = max(0, _page_inflight_waiters.get(key, 1) - 1)
            if remaining > 0:
                _page_inflight_waiters[key] = remaining
            else:
                _page_inflight_waiters.pop(key, None)
                if not task.done():
                    # 没有消费者了：取消前先从登记表摘掉，新请求不会附到一个
                    # 正在取消的任务上。
                    _page_inflight.pop(key, None)
                    _page_progress.pop(key, None)
                    if not progress.today.done():
                        progress.today.cancel()
                    task.cancel()


# ── 单个 Symbol 抓取 ──────────────────────────────────────
async def fetch_single(symbol: str, context: BrowserContext) -> dict:
    """取今日资金流。返回结构与合并前完全一致，包括失败时的 error 形态。"""
    try:
        return _page_to_realtime_dict(symbol, await load_fund_flow_page(symbol, context))
    except FundFlowPageUnavailable:
        return {"error": "暂无实时资金流向", "url": ""}
    except Exception as e:
        return {"error": str(e), "url": get_fund_flow_url(symbol) or ""}


async def fetch_history_page(symbol: str) -> FundFlowPage:
    """取历史资金流。失败一律抛异常，由调用方决定是否降级。"""
    return await fetch_page_shared(symbol, require_history=True)


async def fetch_today_page(symbol: str) -> FundFlowPage:
    """The final free fallback must load even if the realtime breaker is open."""
    return await fetch_page_shared(symbol, require_today=True, bypass_breaker=True)


async def fetch_realtime_page(symbol: str) -> FundFlowPage:
    """Fetch today's page block using the normal realtime breaker policy."""
    return await fetch_page_shared(symbol, require_today=True)


async def _fetch_single_with_context(symbol: str) -> dict:
    try:
        page = await fetch_page_shared(symbol, require_today=True)
        return _page_to_realtime_dict(symbol, page)
    except FundFlowPageUnavailable:
        return {"error": "暂无实时资金流向", "url": ""}
    except Exception as e:
        return {"error": str(e), "url": get_fund_flow_url(symbol) or ""}


def _complete_inflight(symbol: str, task: asyncio.Task[dict]) -> None:
    """Remove a completed shared fetch from the in-flight registry."""
    if _inflight.get(symbol) is task:
        _inflight.pop(symbol, None)
        _inflight_waiters.pop(symbol, None)
        _inflight_keep_alive.pop(symbol, None)
    if not task.cancelled():
        task.exception()


async def fetch_single_shared(
    symbol: str,
    *,
    keep_alive_on_cancel: bool = True,
) -> dict:
    """Deduplicate only simultaneous live fetches for the same symbol."""
    request_id, tool, _ = log_context()
    task = _inflight.get(symbol)
    role = "follower"
    if task is None or task.done():
        task = asyncio.create_task(_fetch_single_with_context(symbol))
        _inflight[symbol] = task
        _inflight_waiters[symbol] = 0
        _inflight_keep_alive[symbol] = keep_alive_on_cancel
        task.add_done_callback(lambda completed, key=symbol: _complete_inflight(key, completed))
        role = "leader"
    elif keep_alive_on_cancel:
        # A normal request attaching to a prefetch promotes the shared task to
        # the existing disconnect-safe behavior.
        _inflight_keep_alive[symbol] = True

    _inflight_waiters[symbol] = _inflight_waiters.get(symbol, 0) + 1
    started_at = time.perf_counter()
    try:
        # Shield the shared fetch so cancelling one waiter never interrupts
        # another waiter for the same symbol.
        result = await asyncio.shield(task)
        logger.info(
            "Realtime fund flow result request_id=%s tool=%s symbol=%s "
            "singleflight_role=%s wait=%.3fs outcome=%s",
            request_id,
            tool,
            symbol,
            role,
            time.perf_counter() - started_at,
            "error" if "error" in result else "success",
        )
        return result
    finally:
        if _inflight.get(symbol) is task:
            remaining = max(0, _inflight_waiters.get(symbol, 1) - 1)
            if remaining > 0:
                _inflight_waiters[symbol] = remaining
            else:
                _inflight_waiters.pop(symbol, None)
                if (
                    not _inflight_keep_alive.get(symbol, True)
                    and not task.done()
                ):
                    # Prefetch-only work has no consumer left. Remove it before
                    # cancellation so a new request cannot attach to a task
                    # that is already cancelling.
                    _inflight.pop(symbol, None)
                    _inflight_keep_alive.pop(symbol, None)
                    task.cancel()


# ── 主入口 ────────────────────────────────────────────────
async def get_fund_flow(
    symbols: list,
    *,
    keep_alive_on_cancel: bool = True,
) -> str:
    """
    批量查询资金流向。返回 JSON 字符串以保持与测试版完全一致。
    symbols 示例: ["dpzjlx", "000333", "600900", "300750"]
    """
    if not symbols:
        return json.dumps({}, ensure_ascii=False)

    tasks = [
        fetch_single_shared(sym, keep_alive_on_cancel=keep_alive_on_cancel)
        for sym in symbols
    ]
    raw_results = await asyncio.gather(*tasks, return_exceptions=True)

    results = {}
    for sym, res in zip(symbols, raw_results):
        if isinstance(res, Exception):
            results[sym] = {"error": str(res)}
        else:
            results[sym] = res

    return json.dumps(results, ensure_ascii=False, indent=2)
