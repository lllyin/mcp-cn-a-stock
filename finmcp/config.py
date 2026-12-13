"""
Configuration settings for the QTF MCP server.
"""

import datetime
import os
from dotenv import load_dotenv

# Load environment variables from .env file if it exists
load_dotenv()

_FALSEY = {"0", "false", "no", "off", "disabled", "none", ""}

# 所有配置项统一不带前缀。想和别的程序共存、担心重名时，设 ENV_PREFIX，例如
#
#     ENV_PREFIX=CNSTOCK_
#
# 之后全部配置就读 CNSTOCK_<NAME>。前缀这件事只发生在下面这一个函数里，声明处
# 一律写裸名字——原先每一项都顶着 CN_STOCK_ 前缀，读起来吵，改起来还要改几十处。
ENV_PREFIX = os.getenv("ENV_PREFIX", "")

def env(name: str, default=None):
    """按配置名取值。名字不带前缀写，前缀由 ENV_PREFIX 统一决定。"""
    return os.getenv(f"{ENV_PREFIX}{name}", default)

# 1.x 的配置项全部顶着这个前缀；2.0.0 去掉之后旧名字不再被读，也不会报错——
# 写着旧名的 .env 会静默退回默认值，线程池、缓存目录这些改了也不知道。
_LEGACY_PREFIX = "CN_STOCK_"

def legacy_env_names(environ=None, prefix: str | None = None) -> list[str]:
    """环境里还顶着 1.x 前缀、现在不会被读到的配置名，给启动日志报出来。

    ENV_PREFIX 恰好设成旧前缀时这些名字是有效的，不报。参数只为测试可注入。
    """
    environ = os.environ if environ is None else environ
    prefix = ENV_PREFIX if prefix is None else prefix
    if prefix == _LEGACY_PREFIX:
        return []
    return sorted(name for name in environ if name.startswith(_LEGACY_PREFIX))

def _parse_bool(raw, default: bool) -> bool:
    """Parse common operator spellings for an environment switch."""
    if raw is None:
        return default
    return str(raw).strip().lower() not in _FALSEY

# AkShare Proxy Patch Configuration
# 默认关闭：网关是付费的，每次认证都计积分，而 impersonate 通道在同样的东财主机
# 上已经能独立取到数据。没有显式开启的部署不应该在第一次调用时就开始扣费。
# 这一组保留 AKSHARE_PROXY_ 前缀：它们配的是第三方插件 akshare-proxy-patch，
# 前缀就是插件的身份，去掉之后看不出这几项跟哪个组件走。
AKSHARE_PROXY_ENABLED = str(env("AKSHARE_PROXY_ENABLED", "0")).strip().lower()
AKSHARE_PROXY_IP = env("AKSHARE_PROXY_GATEWAY") or env("AKSHARE_PROXY_IP")
AKSHARE_PROXY_PASSWORD = env("AKSHARE_PROXY_TOKEN") or env("AKSHARE_PROXY_PASSWORD")
# 一次网关请求最多尝试几次。三条路共用：插件全局模式（AKSHARE_PROXY_ENABLED=1）、
# 通道层 auto 回退、以及编排层的 eastmoney_gateway provider。每次尝试换一个新出口；
# 拿不到新出口（认证超时、吐回刚死的那个）也只算一次失败，隔一秒再要，N 次全用尽
# 才进冷却。住宅代理出口有一定比例当场死亡（2026-09-15 实测约 15%），死一个就冷却
# 会让网关频繁整段不可用；换 N 次把单次失败率压到 0.15^N 量级。旧名 AKSHARE_PROXY_RETRY 仍然认。
GATEWAY_EXIT_RETRIES = max(1, int(
    env("GATEWAY_EXIT_RETRIES") or env("AKSHARE_PROXY_RETRY") or "3"))
AKSHARE_PROXY_RETRY = GATEWAY_EXIT_RETRIES
AUTO_PROXY_AFTER_FAILURES = max(1, int(env("AUTO_PROXY_AFTER_FAILURES", "3")))
AUTO_PROXY_COOLDOWN_SECONDS = max(1.0, float(env("AUTO_PROXY_COOLDOWN_SECONDS", "300")))
# 网关数据失败（拿到出口但请求没成）大多坏在出口本身，换一个出口常就好了：
# 失败时作废缓存的认证让下一次立刻换出口，冷却也只用短的。认证失败（网关本身
# 没出口可给）才用长的 AUTO_PROXY_COOLDOWN_SECONDS。
AUTO_PROXY_DATA_COOLDOWN_SECONDS = max(1.0, float(env("AUTO_PROXY_DATA_COOLDOWN_SECONDS", "30")))
# 恢复判据：active 期间本地成功一次就退出网关回退。间歇性拒绝（本地成功率两三成）
# 下"连续 N 次"几乎永远攒不够，网关一激活就永久激活、所有流量持续付费；而误判
# 恢复的代价是有界的——再攒一轮连续失败才重新激活，那几个请求走逐级回退链，
# 数据不少，只是源降一级。间隔只限制探测的记账频率。
AUTO_PROXY_RECOVERY_PROBES = max(1, int(env("AUTO_PROXY_RECOVERY_PROBES", "1")))
AUTO_PROXY_RECOVERY_INTERVAL_SECONDS = max(1.0, float(env("AUTO_PROXY_RECOVERY_INTERVAL_SECONDS", "60")))
# 网关传输实现（finmcp/datasource/gateway.py 的 GatewayTransport）。默认
# akshare_proxy_patch；接新的代理库就是写一个实现类再加一个可选值。
GATEWAY_TRANSPORT = str(env("GATEWAY_TRANSPORT", "akshare_proxy_patch")).strip()
# 一份出口凭据的复用上限。插件按 28s 固定轮换，但实测一份凭据能稳定服务数分钟
# （2026-09-14 实测 13/13 横跨 2.5 分钟），按寿命轮换能省约 4/5 的认证消耗。
# 出口死亡是静默的（表现为请求失败），由失败即作废兜住。占位值，待 probe 量出
# 寿命分布后按最大值调整。
GATEWAY_AUTH_REUSE_SECONDS = max(1.0, float(env("GATEWAY_AUTH_REUSE_SECONDS", "600")))
# 同一 (host, 接口族) 已有网关请求在飞时，其余请求等它出结果的上限。超时或
# leader 失败就走原回退链，不无限排队。只管通道层自动回退——那条后面还有别的源
# 可退；资金流链尾的网关级后面没有回退，等待按 leader 的最坏耗时算，不看这一项。
GATEWAY_SINGLEFLIGHT_WAIT_SECONDS = max(0.5, float(env("GATEWAY_SINGLEFLIGHT_WAIT_SECONDS", "5")))

# --- Outbound HTTP channel (finmcp/datasource/http_channel.py) ---
# Some upstream quote hosts drop connections from plain HTTP clients, so requests
# to them are issued through one of three channels. The modes are mutually
# exclusive: the two non-plain implementations rewrite the same requests module
# attributes, so installing both would silently leave only the last one active.
#   proxy       - akshare-proxy-patch: authorised gateway, rotating egress, cookies
#   impersonate - local connection with a browser TLS fingerprint, no gateway
#   direct      - local connection with plain requests, i.e. the behaviour
#                 before this switch existed
#   auto        - proxy when the gateway is usable, otherwise impersonate
HTTP_MODES = ("auto", "proxy", "impersonate", "direct")
HTTP_MODE_DEFAULT = "auto"
# Accepted spelling for operators who think of the channel as a feature switch.
HTTP_MODE_ALIASES = {"off": "direct"}
# Requests per target host before giving up and replaying through plain requests.
IMPERSONATE_RETRY = max(1, int(env("IMPERSONATE_RETRY", "3")))
IMPERSONATE_TIMEOUT_SECONDS = max(1.0, float(env("IMPERSONATE_TIMEOUT_SECONDS", "8")))
# 东财 API 原生重放与网关发送的连接/读取超时上限；保留调用方更短的 timeout。
# 按当前环境的单次等待上限设置，较长或无限的库默认 timeout 会被收敛到此值。
EASTMONEY_FALLBACK_TIMEOUT_SECONDS = max(
    1.0,
    float(env("EASTMONEY_FALLBACK_TIMEOUT_SECONDS", "8")),
)
# curl_cffi browser profile to impersonate. Fixed rather than random so a
# per-thread session can keep reusing its TLS connection.
IMPERSONATE_BROWSER = env("IMPERSONATE_BROWSER") or "chrome"
# Consecutive requests that exhausted their retries before the impersonated path
# goes on cooldown -- counted per request, not per host. Without it, an
# environment where impersonation can never succeed pays the retry budget plus
# the plain-requests replay on every single call.
IMPERSONATE_SUSPEND_AFTER_FAILURES = max(
    1,
    int(env("IMPERSONATE_SUSPEND_AFTER_FAILURES", "4")),
)
IMPERSONATE_SUSPEND_SECONDS = max(
    0.0,
    float(env("IMPERSONATE_SUSPEND_SECONDS", "300")),
)

# --- Upstream source breaker (finmcp/datasource/cn_stock_source.py) ---
# Eastmoney rate-limits per endpoint: on 2026-09-03 the K-line and fund-flow
# endpoints on push2his refused this egress IP for over half an hour while the
# host's other paths stayed reachable. Every request then burned the full
# provider chain -- efinance retries, three impersonated attempts, AkShare
# retries -- before reaching the Tencent fallback that served it in ~0.2s.
# Skipping a source that is provably refusing saves 1.5-3.7s per request.
SOURCE_BREAKER_ENABLED = _parse_bool(env("SOURCE_BREAKER_ENABLED"), True)
# Consecutive failures before a source is skipped. Historical baseline is a
# scattered ~1.5% failure rate, so three in a row is 0.003% by chance; a real
# block produced 111 consecutive failures.
SOURCE_BREAKER_OPEN_AFTER_FAILURES = max(1, int(env("SOURCE_BREAKER_OPEN_AFTER_FAILURES", "3")))
# Cooldown before one request is allowed through to probe. Half-open probing
# means this value only bounds recovery latency, not the cost of staying open.
SOURCE_BREAKER_COOLDOWN_SECONDS = max(
    1.0,
    float(env("SOURCE_BREAKER_COOLDOWN_SECONDS", "120")),
)

# --- Fund-flow page fallback (finmcp/datasource/fund_flow_page.py) ---
# When the Eastmoney fund-flow endpoint refuses us, the same data is on
# data.eastmoney.com/zjlx/<code>.html, which the browser tier can already load.
# That path costs no gateway credits, but it costs a Chromium page load, so it
# must never become the steady state under load: with the endpoint failing for
# every symbol, an unbounded fallback would put four page loads per request
# behind a semaphore of two.
FUND_FLOW_PAGE_ENABLED = _parse_bool(env("FUND_FLOW_PAGE_ENABLED"), True)
# 同时允许几次页面加载。2026-09-04 实测（一批 4 标的 × 3 批，逐次记录）：
#
#   名额  获取率    最慢一批   单次加载
#     1   12/12     12.6s     ~2.3s
#     2   12/12      4.6s     ~2.3s     ← 取这个
#     4   12/12      5.4s      4.6s     并发再高就开始互相拖慢
#
# 并发不降获取率——风控没有因为同一出口 IP 并发而加严，所以"不敢并发"这个顾虑
# 不成立。4 不取：获取率没涨、单次加载反而变慢、内存最贵。
#
# 2026-09-05 在 2 核 4G 云主机上实测把它推到 3：那一轮 5 次丢失**全部**是"名额已满"，一次
# 上游拒绝都没有（29 次页面加载 29 次成功、零被拒零验证码），也就是说剩下的损失
# 纯粹是容量问题。用日志里的占用区间做离散事件回放：
#
#   名额  争用批次里服务到的标的数
#     2   7/11    ← 与实测吻合
#     3   9/11    多救回 2 个
#     4   11/11   多救回 4 个
#
# 取 3 不取 4：4 要把浏览器页面上限也推到 4，多两个并发渲染进程，而第 4 个页面能
# 多救回多少没量过——收益说不清就不动（§五）。
# 内存那笔要说清落在哪：目标环境实测的 PSS 峰值由**浏览器实例本身**决定，与同时开
# 第 3 还是第 4 个页面不是一个量级的变量（个位数加载与上百次加载的峰值同量级）。
# 所以这一项该按"救回多少等待"来定，不是按"会不会撑爆内存"来定；内存超没超 §四 是
# 实例在不在跑的问题，见 verify_release 报告里单列的"其中浏览器 / 服务本体"两行。
# 必须和 BROWSER_MAX_PAGES 一起提——只提这一个，浏览器信号量会立刻变成新的瓶颈，
# 收益为零。
#
# 2026-09-05 复盘：上面那段回放当时把"名额"当成了主要旋钮，其实不是。名额只决定
# 「前几个能立刻拿到」，第 N+1 个能不能等到，取决于 W 和 hold 的关系——见下一项。
# 名额留在 3 是因为它对慢尾巴更稳：批 4 标的、名额 3 时第 4 个只等一个 hold，
# p90 也在 W 之内；名额 2 时第 4 个要等两个 hold，p90 下就超了。
FUND_FLOW_PAGE_CONCURRENCY = max(
    1,
    int(env("FUND_FLOW_PAGE_CONCURRENCY", "3")),
)
# 单个标的等一个名额的上限。
#
# 原值 0.5s 是这条链上最贵的一个数：实测每个标的持有名额约 2.26s（要重试的到
# 6.6s，名额是在整个 fetch_history_page 外面持有的），于是
#
#     W / hold = 0.5 / 2.26 = 0.22
#
# 一批 4 个标的同时到达，算术上最多 1 个排得到，另外 3 个在碰到上游之前就被判了
# 缺数据。这不是负载下的偶发，是必然。补全优先，就得让 W 至少大于 hold。
#
# 但单纯放大 W 会把补全问题换成无界延迟问题：10×4 = 40 个标的、名额 1 个，就是
# 40×2.26 ≈ 90s。所以 W 只管单个标的，整体上界交给下面的请求预算。两者都置 0
# 可以退回"不等，直接跳过"。
#
# 2026-09-05 实测把它从 3s 提到 8s。判据是 W 和 hold 的关系，不是名额——名额只决定
# "前几个能立刻拿到"。**hold 随机器变，所以这一项必须在目标环境上量**：2 核 4G 云主机
# 上 hold 是 p50 3.38s / p90 7.49s，而页面加载快的开发机只有 2.26s——在快的机器上
# 这个问题量不出来。按慢的那一侧：
#
#     一批 4 个标的，前 3 个立刻拿到名额，第 4 个要等一个 hold
#     第 4 个需等 3.38s  vs  W=3.0s  ->  超上限，必被跳过
#
# **每一批 4 标的的第 4 个，结构上永远拿不到名额。** 那一轮丢的 4 项资金流正好
# 全部来自这里（名额已满 2 + 请求预算用尽 2），一次上游拒绝都没有。
#
# 取 8 是为了盖住 p90 的 7.49s，不是盖 p50——盖 p50 只是把必丢变成一半丢。
# 代价：需要兜底且满批时，尾部多等 3.4s（p90 情形 7.5s）。那一轮全程只有 20 次
# 页面加载，这条路不热，按第一条"数据完整 > 性能"这个换法是划算的。
FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS = max(
    0.0,
    float(env("FUND_FLOW_PAGE_QUEUE_WAIT_SECONDS", "8")),
)
# 一次请求里所有标的加起来最多为等名额花掉多少秒。
#
# 要解决的是"同一个请求里的标的在互相抢名额"：mcp_app 对 raw_symbols 是
# asyncio.gather 全并发，4 个标的各自独立去抢，3 个输给了自己的兄弟。按标的
# 计时无法表达"这一批整体值得等多久",所以预算按 request_id 归集。
#
# 这是个**截止时间**不是配额：从这一批第一个标的进来时开始计时，每个标的拿到的
# 耐心是 min(W, 剩余)。所以它必须大于 W，否则 W 提上去也会立刻被它削回来。
#
# 2026-09-05 随 W 从 3s 提到 8s 一起，这里从 8s 提到 15s。同一轮里有 2 项资金流
# 是被"请求预算已用尽"挡掉的（另 2 项是"名额已满"），说明 8s 对满批已经不够。
# 15s 的量级：4 个标的、名额 3 个，最坏是第 4 个等一个 p90 hold(7.5s) 再加自己的
# 加载，落在 15s 内。40 个标的的大批仍然会在 15s 处截断——延迟有界这一点不变。
# 置 0 关闭请求级预算,退回纯按标的计时。
FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS = max(
    0.0,
    float(env("FUND_FLOW_PAGE_REQUEST_BUDGET_SECONDS", "15")),
)
# Upper bound on waiting for the historical table to fill. It is only a
# backstop: the wait aborts as soon as a fund-flow request is refused, so a
# blocked page costs nothing regardless of this value. Measured 2026-09-04: a
# warm browser fills the table in 0.51s, a cold start needs over 4s, so a small
# fixed budget silently returned an empty table on the first load of a process.
FUND_FLOW_PAGE_TABLE_WAIT_SECONDS = max(
    0.5,
    float(env("FUND_FLOW_PAGE_TABLE_WAIT_SECONDS", "15")),
)
# 实时页面加载（require_today）的熔断阈值：窗口内多少次被拒后暂停实时那条路。
#
# 只管实时路径。历史兜底（require_history）不用这组值也不熔断——它是付费网关
# 之前的最后一级免费途径，必须每次都真试。
#
# 原值是"连续 2 次 + 冷却 300s"。它在名额只有 1 个的时候被实测证伪：一批里只有
# 1 个标的真的碰到上游,"连续 2 次失败"就不再是信号而是噪声。2026-09-04 把逐次
# 实测结果重放过熔断器:
#
#   预算 3   SH600519 ❌  SH601318 ✅第2次  其余 14 个 ✅第1次  ->  15/16 = 94%
#   预算 1   SH600519 ❌  SH601318 ❌  ⚡熔断打开 -> 后面 14 个全跳过  ->  0/16 = 0%
#
# 同一份上游行为,2 次噪声换来整层停 5 分钟。而同一批标的绕开闸门实测可获取
# 15/16 = 94%,单次被拒率只有 12.5% —— 这个量级的失败是噪声,不该触发停摆。
#
# 所以改成滑动窗口计数:60 秒内累计 4 次失败才开,冷却 60s。窗口计数比连续计数
# 更贴合"逐次随机被拒"这个已实测的上游行为:连续计数会被一次成功清零,也会被
# 两次噪声凑满,两头都不准。
FUND_FLOW_PAGE_OPEN_AFTER_FAILURES = max(
    1,
    int(env("FUND_FLOW_PAGE_OPEN_AFTER_FAILURES", "4")),
)
# 失败计数的滑动窗口秒数。置 0 退回原来的"连续失败"语义。
FUND_FLOW_PAGE_FAILURE_WINDOW_SECONDS = max(
    0.0,
    float(env("FUND_FLOW_PAGE_FAILURE_WINDOW_SECONDS", "60")),
)
# 冷却从 300s 降到 60s。300s 的原意是"被拒是分钟级的,等久点省页面加载",但那是
# 在阈值 2 容易误触的前提下;阈值改成窗口计数后误触少了,冷却长反而是纯损失——
# 实测持续封锁态确实是分钟级,60s 足够避开一轮,又不会在风控解除后继续空转 4 分钟。
FUND_FLOW_PAGE_COOLDOWN_SECONDS = max(
    1.0,
    float(env("FUND_FLOW_PAGE_COOLDOWN_SECONDS", "60")),
)
# "资金流某一行在上游不存在"这个结论的有效期。页面/网关探到目标日的行不存在
# （应答了但帧止于目标日之前）后记一次空探测，有效期内同一（标的, 目标日）
# 不再为对齐门重复付页面加载/网关积分——那不叫重试，重试对抗的是间歇性拒绝，
# 而"行不存在"在落地前是确定性的。有效期也是落地后的补数机会：行一落地，
# 免费的同步链立刻对齐，空探测自然作废。取值：跑 probe_tuning 的 fund-flow-landing
# 项，它按"同一（标的, 目标日, 腿）先探到行不存在、后拿到行"的配对给出**最大值**
# 和证据——按最大值是为了不砍掉落地最慢的那一截，那正是要保住的数据。没有样本时
# 保持默认或往小调：取小了只是多付一次探测，取大了会把已经落地的行挡在有效期外，
# 那是数据变少。
FUND_FLOW_EMPTY_PROBE_SECONDS = max(
    60.0,
    float(env("FUND_FLOW_EMPTY_PROBE_SECONDS", "3600")),
)

# 一次请求内允许的页面加载次数。
#
# 定 2 的依据重测过一次。原注释写的是「8 轮全新浏览器,第三次一次都没多救回来」,
# 但那次实测早于 TABLE_WAIT_SECONDS 改到 15s 的修复,而那条注释自己写着"小预算
# 会静默返回空表"——当时量到的失败里混着表没填完的超时,依据不成立。
#
# 2026-09-04 重测,16 个沪深标的串行、逐次记录结果:
#
#   第 1 次加载命中   14 个
#   第 2 次加载命中    1 个   ← SH601318: captcha -> reload -> ok,只有 reload 救得回来
#   全部失败           1 个   ← SH600519: 三次全是 captcha,第三次也没救回来
#
# 结论和原来一致但依据换了:2 是对的——第 2 次（同一个 tab 上 reload）确实能救
# 回标的,第 3 次（开新 tab）在两次实测里都是零收益,而它要多付一次开页面。
#
# 这一项原先只在"本进程还没成功取到过数据"时生效,成功过一次之后预算就塌到 1
# （只 goto、不 reload）。那个区分站不住:
#
#   - 依据上站不住。它假设"成功过一次说明上游在放行",而项目自己的注释记着被拒
#     是逐次随机的、8 轮里有 3 轮当场重试就能成功。
#   - 代价是实测的。2026-09-04 并发 4×4 实测,批 1 有一个标的成功之后,后面
#     SH603986 和 SH600030 都只加载了一次就拿着 history=0 放弃了。
#   - 收益是零。重试只在"这次没拿到想要的数据"时才发生,顺利路径一次都不多花,
#     所以省不下任何东西。
FUND_FLOW_PAGE_MAX_LOADS = max(1, int(env("FUND_FLOW_PAGE_MAX_LOADS", "2")))

# --- 东财 nid18 凭据 (finmcp/datasource/eastmoney_auth.py) ---
# 自动取得并复用东财访问凭据，提高行情列表、快照和资金流接口的成功率。
# 关闭后继续走既有 HTTP 通道和备用数据源。
EASTMONEY_AUTH_ENABLED = _parse_bool(env("EASTMONEY_AUTH_ENABLED"), True)

# 多久主动刷新一次。到期后后台刷新，新值到手前继续使用旧值；连续被拒也会触发刷新。
# 看日志里的刷新原因来调：经常由连续被拒触发就调小，始终按周期刷新可适当调大。
EASTMONEY_AUTH_TTL_SECONDS = max(
    60.0,
    float(env("EASTMONEY_AUTH_TTL_SECONDS", "21600")),
)

# 采集凭据的页面，通常不需要修改。
EASTMONEY_AUTH_PAGE = (
    env("EASTMONEY_AUTH_PAGE") or "https://quote.eastmoney.com/center/gridlist.html"
)

# 连续多少次被拒后刷新凭据。单次失败不触发，避免上游抖动导致频繁启动浏览器。
EASTMONEY_AUTH_INVALIDATE_AFTER_FAILURES = max(
    1,
    int(env("EASTMONEY_AUTH_INVALIDATE_AFTER_FAILURES", "3")),
)

# 一次采集的总预算；超时后继续走既有请求链路。
EASTMONEY_AUTH_HARVEST_TIMEOUT_SECONDS = max(
    5.0,
    float(env("EASTMONEY_AUTH_HARVEST_TIMEOUT_SECONDS", "45")),
)

# 把无头浏览器的自报特征改成普通浏览器的样子。
#
# 默认关。盘外两次交错 A/B（2026-09-07，每种身份 36 次加载、同一批标的、同一判定）：
#   main 原样身份（无头、固定 UA、不伪装）                       今日块 36/36，kline 接口断连 0
#   只加 --disable-blink-features=AutomationControlled            26/36，断连 16
#   完整伪装（该参数 + CDP 覆盖 UA/client hints + 注入脚本 + zh-CN）23/36，断连 16
# 东财 push2 的数据接口对"明显的无头"放行、对"伪装过的"拒绝；滑块弹窗（checkuser）对
# 三种身份都弹，但不拦数据。所以伪装整套改为显式开启才生效，默认走 main 的身份。
# **这个结论会随出口 IP 反过来**：另一个出口上量到的是"不加参数 2/16、加上 15/16"，
# 和上表正好相反。不同出口面对的风控门不同，所以浏览器身份这一项只能在**将要部署的
# 那个出口**上量，别照搬任何一份现成的 .env（scripts/probe_tuning.py 就是干这个的）。
# 伪装的实现保留（CDP 覆盖 + locale，浏览器进程树 +2/+16 MiB），要对照时置 1。
BROWSER_DISGUISE = _parse_bool(
    env("BROWSER_DISGUISE"), False
)

# 对外声明哪个平台：auto | real | macos | windows。
#   auto  Windows 和 macOS 照实报，其余（服务器上就是 Linux）统一报 macOS。
#         Linux 桌面在真实访客里占比极低，照实报等于自带一个少数派特征。
#   real  照实报，用于在目标部署环境上做对照
# 注意代价：声明 macOS 之后 WebGL renderer 和字体列表仍是 Linux 的样子，若对端
# 交叉核对到那一层，声明 macOS 反而更可疑。所以要在目标部署环境上用 blocked_captcha
# 的占比比一比 auto 与 real，别凭感觉定。
BROWSER_CLAIM_PLATFORM = (
    env("BROWSER_CLAIM_PLATFORM") or "auto"
).strip().lower()

def _parse_range_ms(raw, default: str) -> tuple[float, float]:
    """把 "250,350" 解析成 (下界, 上界) 毫秒。

    只写一个数就是固定值，写 "0" 就是关闭，顺序写反也认。数字写坏了直接在启动时
    抛 ValueError：与本文件其它数值项一致，宁可起不来，也别让运维以为自己配上了。
    """
    text = str(raw).strip() if raw not in (None, "") else default
    values = sorted(max(0.0, float(part)) for part in text.split(",") if part.strip())
    if not values:
        raise ValueError(f"区间为空: {raw!r}")
    return values[0], values[-1]

# 同一个 tab 上 reload 之前的随机等待区间，毫秒，写作 "下界,上界"。只作用在重试
# 路径上：那一次已经没拿到数据、本来就要再付一次页面加载，所以顺利路径一秒都不
# 多花。睡的次数是每个 tab 的那次 reload 各一次，即 ⌊MAX_LOADS/2⌋ 次，
# 默认就是每个标的每次请求最多多等一次 350ms。
#
# 为什么随机而不是固定：没拿到数据后 0 毫秒就刷新同一个页面，本身是个机器节奏。
# 收益没有实测数据支撑——量它的时候出口 IP 正处于持续封锁态，命中率变化量不出来；写下这一点
# 是为了以后别把它当成已验证的结论。代价可量化，见下面副作用一条。
#
# 副作用要连带看隔壁阈值：资金流兜底走这条路时，名额是在整个 fetch_history_page
# 外面持有的，多睡 300ms 就多占 300ms，而 FALLBACK_WAIT_SECONDS 只有 0.5s，
# 可能让"名额已满跳过"更容易触发。重试路径本身少见，所以判断是可以接受；
# 真在日志里看到跳过变多，把这两个值一起调。置 0 关闭。
FUND_FLOW_PAGE_RETRY_DELAY_MS = _parse_range_ms(
    env("FUND_FLOW_PAGE_RETRY_DELAY_MS"), "250,350"
)

# 调试开关，默认关。开启后浏览器有头运行、抓完不关页面，用于人工观察页面到底
# 渲染成了什么样。两者都会显著抬高内存（每个页面是一个独立渲染进程），只在排查
# 时开；Linux 上有头模式需要 DISPLAY，start.sh 会拉起 Xvfb。
BROWSER_HEADFUL = _parse_bool(
    env("BROWSER_HEADFUL"), False
)
BROWSER_KEEP_PAGES = _parse_bool(
    env("BROWSER_KEEP_PAGES"), False
)

# 解析结果的复用窗口。页面级单飞只能合并并发的加载，而实时预取和资金流兜底在
# 一次请求里是先后发生的（实测相隔约 4 秒），于是同一个页面被加载两次。每次加载
# 都可能再被拒一次，不只是一次 Chromium 开销。默认与报告缓存的盘中 TTL 对齐，
# 不引入超出既有约定的陈旧度。置 0 关闭复用。
FUND_FLOW_PAGE_REUSE_SECONDS = max(
    0.0,
    float(env("FUND_FLOW_PAGE_REUSE_SECONDS", "30")),
)

# 整个浏览器同时开着的页面数上限。这也是峰值内存的直接决定项——页面在信号量
# 持有区间内创建、也在区间内关闭,所以"同时几个页面"就是"同时几个渲染进程"。
#
# 原值 2 的由来是小规格部署：2 核 4G 上建议并发不超过 2,那是 CPU 侧的约束——每个
# 渲染进程要跑页面上的 JS 和图表。下面的内存数据是另一条独立的约束,两条都要满足。
#
# 2026-09-04 单棵干净的 headless 树实测每页边际内存（macOS RSS）:
#
#   空载 -> 1 页  +378 MiB   含一次性 renderer/GPU 初始化
#        -> 2 页  +127 MiB   ← 每多一个并发页的边际代价
#        -> 3 页  +137 MiB
#        -> 4 页   +85 MiB
#   全部关闭后回落到 +25.9 MiB,不漏
#
# 2026-09-05 随 FUND_FLOW_PAGE_CONCURRENCY 一起从 2 提到 3。两者必须
# 一起动：兜底名额和这个上限是串联的两道闸门，只提其中一个，另一个立刻变成新的
# 瓶颈，收益为零。收益的量化见那一项的注释（争用批次里多服务 2 个标的）。
#
# 代价是多一个并发渲染进程，按上表的边际值约 +130 MiB。这个数是 macOS RSS，会把
# 共享框架页在每个进程里重复计入，偏高；Ubuntu 上的真实峰值仍需按项目口径复测。
# scripts/verify_release.py 的性能一节现在会打印进程树峰值 RSS，就是为了让这次
# 上调的代价能在目标部署环境上直接读出来，而不是靠推断。
#
# 不再往上提到 4：那要多两个渲染进程，而 §四 的 500 MiB 判定还没清。
BROWSER_MAX_PAGES = max(
    1,
    int(env("BROWSER_MAX_PAGES", "3")),
)

# 多久没人用就把浏览器整个拆掉,秒。置 0 关闭空闲回收。
#
# 收益（2026-09-04 实测）:一次页面加载之后常驻的浏览器进程树是 257.6 MiB,
# close_browser() 用 0.03s 就回收到 0 MiB / 0 进程,不留残余。257.6 MiB 是 §四
# 预算 500 MiB 的一半,收盘后到次日开盘有 18 个小时,这半份预算是白占的。
# 附带收益:实测"4 个页面全部关闭后仍回落 +25.9 MiB",即每轮留下约 26 MiB 的
# 慢渗漏,定期整体拆掉能把它清零。
#
# 代价:空闲后第一个请求多付 +2.19s（冷 2.88s vs 热 0.69s,其中建浏览器
# 0.38~0.65s）。收益远大于代价,量级清楚。
#
# 取 90 分钟是为了盖住午休（11:30-13:00 正好 90 分钟）。注意这是个边界值:真的
# 一整个午休零调用时会恰好在 13:00 前后拆掉,开盘第一个请求付那 2.2s。要确保
# 盖过午休就设 95 分钟以上。
#
# 与 P0 的联动（重要）:拆掉浏览器等于会话回到全新冷态,所以 close_browser() 必须
# 连带复位 _session_warm,否则标志还是 True 而预算塌到 1,只 goto 不 reload,这条
# 特性会反过来降低获取率。
BROWSER_IDLE_TIMEOUT_SECONDS = max(
    0.0,
    float(env("BROWSER_IDLE_TIMEOUT_SECONDS", "5400")),
)

# 盘外（收盘后、非交易日）的空闲回收超时,秒。置 0 = 盘外不回收（盘中照旧）。
# 注意上面那个是总开关:它置 0 就整层关掉,不看时段。
#
# 为什么要分成两个值:上面那个 90 分钟的唯一依据是"盖住午休",而午休只在盘中存在。
# 收盘后到次日开盘有 18 小时、周末更长,同样空转 90 分钟纯属白占——2026-09-06 在
# 2 核 4G 云主机上实测,热空闲时服务进程树 621 MiB,其中浏览器那四个进程（driver 111 +
# gpu 102 + 主进程 93 + network 72）合计 378 MiB,占 61%;拆掉之后只剩 243 MiB。
#
# 收益:盘外约 18 小时/天加整个周末,常驻从 621 MiB 降到 243 MiB。
# 代价:盘外空闲后第一个请求多付 2.19s（冷 2.88s vs 热 0.69s）。
# 两者都有量级,且不在同一个数量级上,所以分档。
#
# 取值时机是**排定时器的那一刻**（_arm_idle_timer）,不是到期时。所以 15:59 排下的
# 定时器会按盘中口径留到 17:29——每天最多多留一个窗口。换成到期时再判就要引入
# 周期性唤醒,而这个定时器刻意做成"没有借用者时才存在",空闲期一次也不唤醒。
BROWSER_IDLE_TIMEOUT_CLOSED_SECONDS = max(
    0.0,
    float(env("BROWSER_IDLE_TIMEOUT_CLOSED_SECONDS", "300")),
)

class HttpModeError(ValueError):
    """Raised when an explicitly requested channel mode cannot be honoured."""

def resolve_http_mode(
    requested=None,
    proxy_enabled: bool = AKSHARE_PROXY_ENABLED,
    proxy_gateway=AKSHARE_PROXY_IP,
) -> tuple[str, str]:
    """Return the effective channel mode plus the reason, for startup logging.

    ``auto`` never raises: an unusable gateway degrades to ``impersonate`` so
    that a partial configuration cannot stop the service from starting. Only an
    explicit ``proxy`` request is strict, because there the intent is stated.
    """
    raw = requested if requested is not None else env("HTTP_CHANNEL")
    mode = str(raw or "").strip().lower()
    mode = HTTP_MODE_ALIASES.get(mode, mode)
    if not mode:
        mode = HTTP_MODE_DEFAULT
    if mode not in HTTP_MODES:
        return HTTP_MODE_DEFAULT, f"invalid_value:{mode}"

    if mode == "proxy":
        if not proxy_gateway:
            raise HttpModeError(
                "HTTP_CHANNEL=proxy requires AKSHARE_PROXY_GATEWAY; "
                "use auto to fall back to impersonate instead."
            )
        return "proxy", "requested"
    if mode in ("impersonate", "direct"):
        return mode, "requested"

    proxy_value = str(proxy_enabled).strip().lower()
    if proxy_value == "auto":
        return "impersonate", "auto:request_fallback"
    if proxy_value in _FALSEY:
        return "impersonate", "auto:proxy_disabled"
    if not proxy_gateway:
        return "impersonate", "auto:proxy_gateway_missing"
    return "proxy", "auto:proxy_configured"

# 盘中行情跨源校验的相对偏差告警阈值（百分比），默认 0 关闭。
# 排查数据口径时按当前环境设置阈值；开启会串行请求所有剩余来源，增加延迟和请求数。
INTRADAY_QUOTE_CROSS_CHECK_PCT = max(
    0.0,
    float(env("INTRADAY_QUOTE_CROSS_CHECK_PCT", "0")),
)

# 跨源校验这一整轮的总预算（秒），0 表示不限。
#
# 为什么要有：校验挡在报价返回之前，要问完剩下的**所有**源。没有总预算的话，一个
# 挂住的源就给每个标的加满一份单次超时，而这只是个观察点——正是 AGENTS §三 点名的
# 「N × 单次超时」结构。预算会穿给各 provider，让它们把自己的超时压到剩余量以内，
# 所以这里是真正的上限，不是"调小单次超时换个系数"。
#
# 默认 2 秒的依据（实测定值）：三个网络源健康时单次都在 0.14s 以内，问完一轮约
# 0.4s，2 秒是它的五倍余量，够盖住网络抖动和冷 DNS；而校验只在显式开启时才跑。
# 怎么为自己的环境取值：按**最大值**定不按分位数——分位数按定义会砍掉尾部，而
# 尾部正是这个预算要兜住的东西。量一轮各源的单次最大耗时，乘上源的个数再留余量。
INTRADAY_QUOTE_CROSS_CHECK_BUDGET_SECONDS = max(
    0.0,
    float(env("INTRADAY_QUOTE_CROSS_CHECK_BUDGET_SECONDS", "2")),
)

# 盘中实时资金流一条链的总预算（秒），0 表示只按各级自己的最坏值累加。
#
# 为什么要有：链上每级都可能打满自己的超时。直连的两级各 15s（缓存单飞等待 30s），
# 网关那一级按它自己的重试预算算约 105s——三级加起来 165s，一次 brief 就变成分钟级。
# 那是 AGENTS §三 点名的「N × 单次超时」结构，调小单次超时只是换个系数。
#
# 这个预算会真的夹住阻塞请求（``request_control.budget_scope`` 把 connect/read 压到
# 剩余时间），所以是真正的上限，不是进循环时看一眼。用尽后按"页面部分值 → 日表当天
# 行 → 暂无"收尾，不会因为超预算就少印已经拿到的那些档。
#
# 怎么为自己的环境取值：按**最大值**定，不按分位数——尾部正是这个预算要兜住的东西。
# 拿归档里"实时资金流"那条链的成功耗时量一遍，取其中的最大值再留一点余量。
# 低于那个值会砍掉本来能拿到的一行；高于它则一次上游抖动会把请求拖长。
# 0 表示不限（回到"各级最坏值累加"），只在排查时用。
FUND_FLOW_REALTIME_BUDGET_SECONDS = max(
    0.0,
    float(env("FUND_FLOW_REALTIME_BUDGET_SECONDS", "90")),
)

# 交易日历的进程内缓存时长。交易日历是提前一年公布的，一天刷一次绰绰有余；
# 取一次实测 0.18s / 8797 行 / 69 KiB，缓存住之后对每次判断是零成本。
CACHE_CALENDAR_TTL_SECONDS = max(
    0.0,
    float(env("CACHE_CALENDAR_TTL_SECONDS", "86400")),
)

# 板块分级表的进程内缓存时长。行业分类一年动一两次，一天刷一次绰绰有余；
# 取一次实测 31+131 行、约 2.4s，缓存住之后对每次查询是零成本。
CACHE_TAXONOMY_TTL_SECONDS = max(
    0.0,
    float(env("CACHE_TAXONOMY_TTL_SECONDS", "86400")),
)

# Synchronous AkShare/efinance calls are I/O bound. Keep the executor bounded,
# while allowing deployments to tune it for their upstream capacity.
FETCH_MAX_WORKERS = max(1, int(env("FETCH_MAX_WORKERS", "8")))
# Bound submitted and running work separately from the executor's unbounded
# internal queue. The default keeps one queued task per worker at saturation.
FETCH_MAX_IN_FLIGHT = max(
    1,
    int(env("FETCH_MAX_IN_FLIGHT", "16")),
)

# Bound concurrent report batches before they fan out into data and browser work.
BATCH_CONCURRENCY = max(
    1,
    int(env("BATCH_CONCURRENCY", "2")),
)

# Financial abstracts normally change only after periodic reports are published.
# Cache successful results to keep recurring batch scans off the upstream API.
FINANCE_CACHE_TTL_SECONDS = max(
    0.0,
    float(env("FINANCE_CACHE_TTL_SECONDS", "21600")),
)
FINANCE_CACHE_MAX_ENTRIES = max(
    1,
    int(env("FINANCE_CACHE_MAX_ENTRIES", "512")),
)

# --- 缓存 (finmcp/cache.py) ---
# 缓存唯一的正当理由是"这段时间里这份数据不会变"。防风控、省积分、变快都是这条
# 成立之后自然得到的好处，不是判据。设计见 docs/cache-design.md。
#
# 总开关关掉之后所有命名空间既不读也不写——prove_equivalence.py 的"关掉缓存再比对"
# 要的就是这个语义，关不干净那个证明就是假的。
CACHE_ENABLED = _parse_bool(env("CACHE_ENABLED"), True)
# 盘中软过期秒数的默认值；设为 0 时盘中绝不复用。
# 30 秒是陈旧度与积分的折中：基于下游真实捕获比对，60 秒窗口内主力净流入的
# P90 相对漂移为 21%，30 秒窗口降至 7.7%，而代价只是约 2.8 个百分点的积分降幅。
CACHE_INTRADAY_TTL_SECONDS = max(
    0.0,
    float(env("CACHE_INTRADAY_TTL_SECONDS", "30")),
)
# 软过期后刷新失败，是否继续用旧值。用了一定会在输出里标注——悄悄返回旧数据比少
# 一段数据更糟：少一段看得见，旧一天看不见。
CACHE_STALE_ON_ERROR = _parse_bool(env("CACHE_STALE_ON_ERROR"), True)
# 第二层，跨重启保留。闭市纪元长达 16 小时（周末 64 小时），只有内存层的话
# 每次重部署都把它丢光。
CACHE_DISK_ENABLED = _parse_bool(env("CACHE_DISK_ENABLED"), True)
# 相对项目根目录解析，不是相对进程 CWD：清扫器会删这底下的目录，一个从别处抄来的
# .env 里的相对路径不能落到意外的地方。
_PROJECT_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
CACHE_DIR = os.path.normpath(
    os.path.join(_PROJECT_ROOT, env("CACHE_DIR") or ".runtime/cache")
)

# 相邻两根 K 线之间允许缺多少个**交易日**，超过就判该源失败、让链路回退。
# 置 0 关闭这道闸门。
#
# 防的是**序列断裂**：缺列会让契约当场判失败，而断裂的序列列是齐的、数值也都在
# 合理区间，源「成功」返回，没有任何东西会拦它。实际发生过：SH000688 的涨跌幅报成
# +20.17%（真实 +2.41%），成因是同花顺某个年份文件取失败被静默
# 跳过，今天前面那一根从 1577.36 变成了 1344.07；同一份报告 240 日均价 1540 → 1148、
# 240 日最高 2255 → 1626（等于当天最高，历史高点整段没了）。
#
# **单位是交易日不是自然日**，这一点是关键。第一版数自然日、阈值 15，那只是「别把
# 长假当缺口」的代理指标：得坐在最长连休之上又远低于丢掉一整年。实测余量很薄——
# 2015 年以来春节最长 11 个自然日，对 15 只剩 4 天。改成问交易日历之后长假在结构上
# 就是 0（33 条真实序列实测缺 0 个交易日），阈值只剩一个真问题要回答：容忍几天停牌。
#
# 10：2018 年之后重大资产重组停牌基本以 10 个交易日为上限，合规范围内的停牌不触发
# 额外那一轮回退；而漏一个年份文件是 242 个交易日、漏一个季度 60，都远在阈值之上。
# 日历取不到时退回按星期数，最长的长假被数成 6，仍在 10 之内。
#
# 这是**偏好不是硬条件**：真实的长期停牌会让每个源都给出同样带缺口的序列，那时候
# kline_source.resolve() 会宽松再问一轮、放行带缺口的序列并留下 kline_gap_tolerated。
# 硬拦的后果是 K 线和均线整段消失，比均线偏一点严重得多。
KLINE_MAX_GAP_TRADING_DAYS = max(0, int(env("KLINE_MAX_GAP_TRADING_DAYS", "10")))

# 同花顺取一次 K 线的**总**预算（秒），置 0 关闭。用尽即判该源失败，链路回退到下一个源。
#
# 它按年份取文件，一个跨 N 年的窗口要 N 个请求，每个各自一次 DNS + connect + read。
# 没有这一项时最坏耗时是「文件数 × 单次超时 × 重试」，随窗口线性增长、没有上界；
# 调小单次超时治不了，只是换个系数。
#
# 取值有两个下界，取大的那个：一是**本环境成功取数的最大耗时**，二是**一次取数要发
# 的请求数 × 单次超时**（跨几年就几个请求）。低于任何一个都会砍掉本来能拿到的结果，
# 指数的成交量随之退到腾讯口径（低约 3.5%）——那是拿正确的数换耗时。
# 用 `probe_tuning.py tonghuashun` 量一遍当前环境，它会把两个下界都算进去。
KLINE_TONGHUASHUN_BUDGET_SECONDS = max(
    0.0,
    float(env("KLINE_TONGHUASHUN_BUDGET_SECONDS", "45")),
)

# 市场云图一次取数的总预算。全市场需要逐页取数，单页超时不能约束整次调用；
# 预算用尽时返回已取到的页并明确标注缺页。按完整市场健康取数的最大耗时留余量来调。
MARKET_MAP_BUDGET_SECONDS = max(
    1.0,
    float(env("MARKET_MAP_BUDGET_SECONDS", "30")),
)

# 服务日志文件的路径，``health`` 工具读它。start.sh 启动时会把实际路径导进来，
# 正常不用配；只有直接跑 main.py 又把输出重定向到别处时才需要。
LOG_FILE = env("LOG_FILE") or os.path.join(_PROJECT_ROOT, "logs", "cn-stock-mcp.log")

def cache_ttl(namespace: str, default: float) -> float:
    """某个命名空间的 TTL 覆盖：``CACHE_<NS>_TTL_SECONDS``。"""
    return max(0.0, float(env(f"CACHE_{namespace.upper()}_TTL_SECONDS", str(default))))

# 资金流历史一条最多存多少行。主源 lmt=0 给全部历史,老标的数千行、一条 182 KiB
# （1200 行实测）,条数上限再乘上去就不是可忽略的内存了。截断到 250 行之后一条
# 38 KiB,而实测用到的最大 fund_flow_limit 是 60,页面兜底本来也只给 120 行。
# 请求要的行数超过存下来的,命中判定会失败、照常打上游——见 docs/cache-design.md §4.7。
CACHE_FUND_FLOW_MAX_ROWS = max(
    1,
    int(env("CACHE_FUND_FLOW_MAX_ROWS", "250")),
)

def cache_enabled(namespace: str) -> bool:
    """某个命名空间的单独开关：``CACHE_<NS>_ENABLED``，缺省跟随总开关。

    存在的理由是 A/B：要量"这一层缓存值多少"，就得只关掉它、别的照旧。
    只有总开关时，关掉它连报告缓存一起没了，测出来的是两层加起来的收益，
    没法归因到某一层。``CACHE_<NS>_MAX_ENTRIES=0`` 不能当开关用——那一项会被
    夹到至少 1，留一条的缓存在同一批标的里照样命中。
    """
    return _parse_bool(env(f"CACHE_{namespace.upper()}_ENABLED"), CACHE_ENABLED)

def cache_max_entries(namespace: str, default: int) -> int:
    """某个命名空间的条数上限覆盖：``CACHE_<NS>_MAX_ENTRIES``。"""
    return max(1, int(env(f"CACHE_{namespace.upper()}_MAX_ENTRIES", str(default))))

def _parse_hhmm(raw, default: datetime.time) -> datetime.time:
    """Parse a four-digit HHMM clock, falling back to ``default``."""
    text = str(raw or "").strip()
    if len(text) != 4 or not text.isdigit():
        return default
    try:
        return datetime.time(int(text[:2]), int(text[2:]))
    except ValueError:
        return default

# --- 市场纪元边界 (finmcp/market_session.py) ---
# 交易所的时刻表是死的（09:30/11:30/13:00/15:00，那些是常量），但**上游不在这些
# 时刻定稿**：盘前上游已经在更新当日数据，盘后东财的资金流页面还在整理。提前多少、
# 延后多少取决于上游当时的行为，会变，所以这四项是配置。
# 越界会夹回合法区间并打 WARNING，约束和理由见 market_session._resolve_boundaries。
MARKET_EPOCH_WARMUP_TIME = _parse_hhmm(
    env("MARKET_EPOCH_WARMUP_TIME"), datetime.time(9, 15)
)
MARKET_EPOCH_SETTLE_TIME = _parse_hhmm(
    env("MARKET_EPOCH_SETTLE_TIME"), datetime.time(15, 30)
)
# 16:00：资金流从"抓页面"切回"读接口"，同时是纪元边界。曾经是 17:00，依据是
# "AkShare 的当日资金流行在 17:00 之后几分钟才落地"。提前到 16:00 本身有风险——
# 那一行要是还没落地，一份缺当日资金流的报告会被冻进 16-64 小时的 CLOSED 纪元。
# 兜住这个的是 cache._fund_flow_is_lagging：没落地就不进 CLOSED，留在 POSTCLOSE
# 的短 TTL 里等。所以配早了只是少命中几次缓存，不会掉数据。
# 真正合适的值等交易日实测当日资金流行的落地时刻再定。
MARKET_EPOCH_FINAL_TIME = _parse_hhmm(
    env("MARKET_EPOCH_FINAL_TIME"), datetime.time(16, 0)
)
MARKET_EPOCH_BUFFER_MINUTES = max(
    0,
    int(env("MARKET_EPOCH_BUFFER_MINUTES", "5")),
)

# --- 参考数据文件的定位 ---
# confs/*.json 是随包发布的参考数据（代码表、指数名单、板块表），不是用户配置——
# 用户配置在 .env 里。所以它们住在包内，`pip install` 一定带得走。
#
# 曾经它们在仓库根目录，而定位方式有三种：config.py 用 `__file__/../confs`，
# symbols.py 和 datafeed.py 用 CWD 相对的 "confs/xxx.json"。装成包之后
# `__file__/../` 指到 site-packages，那里没有 confs——**装成包运行时** SH_INDICES
# 因此为空，SH000001 被"纠正"成 SZ000001，上证指数报成了平安银行。
# 开发时跑 `python main.py`，包就在仓库里，三种找法都命中，照不出这个洞：
# 这个 bug 只在 `pip install` 之后的部署形态下出现。
#
# 现在只有这一个入口，四处调用点（config / symbols / datafeed / cache 指纹）共用。
# CONF_DIR 可以指到别处，用于运维临时替换名单而不重装。
_PACKAGED_CONF_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "confs")

def conf_path(name: str) -> str:
    """返回参考数据文件的绝对路径。CONF_DIR 覆盖优先，否则用包内那份。

    覆盖目录里缺哪个文件就只回退哪个文件，不是整个目录一起回退——运维只想换
    indices.json 时，不该被迫把 markets.json 也复制一份过去。
    """
    override = env("CONF_DIR", "")
    if override:
        candidate = os.path.join(os.path.expanduser(override), name)
        if os.path.exists(candidate):
            return candidate
    return os.path.join(_PACKAGED_CONF_DIR, name)

# --- Market Indices Configuration ---
import json
import logging as _logging

_INDICES_FILE = conf_path("indices.json")

# 内置兜底名单。过去它写在 except 里，而"文件不存在"不抛异常——于是文件缺失时
# 兜底永远不执行，三个集合保持空集，_symbol_to_akshare 把每一个 SH000xxx 都判成
# 深市。静默返回另一只证券比整段缺数据危险得多，所以现在先给默认值再尝试覆盖。
_FALLBACK_SH_INDICES = frozenset({"000001", "000300", "000016", "000905", "000688", "000852"})
_FALLBACK_SZ_INDICES = frozenset({"399001", "399006", "399005", "399300", "399007"})

def _load_indices(path: str) -> tuple[set[str], set[str]]:
    """读指数名单。读不到就回落到内置名单，并且必须在日志里说出来。

    空名单和"没读到"一律当失败：空集会让沪市指数被判成深市个股，那是错数据，
    不是缺数据——宁可用一份不全但正确的内置名单。
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            conf = json.load(handle)
        sh = set(conf.get("sh_indices", []))
        sz = set(conf.get("sz_indices", []))
        if not sh or not sz:
            raise ValueError(f"名单为空 sh={len(sh)} sz={len(sz)}")
        return sh, sz
    except Exception as exc:
        _logging.getLogger("finmcp").warning(
            "指数名单读取失败，改用内置兜底名单 file=%s %s: %s"
            "（SH000xxx 的沪深归属靠它判定，名单不全会把沪市指数当成深市个股）",
            path,
            type(exc).__name__,
            exc,
        )
        return set(_FALLBACK_SH_INDICES), set(_FALLBACK_SZ_INDICES)

SH_INDICES, SZ_INDICES = _load_indices(_INDICES_FILE)
ALL_INDICES: set[str] = SH_INDICES | SZ_INDICES
