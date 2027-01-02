# -*- coding: utf-8 -*-
"""research 模块全局配置：所有常量集中在这，想改行为先看这里。"""
import os
from pathlib import Path

# ---------- 路径 ----------
BASE_DIR = Path(__file__).resolve().parent            # research\
# 产物目录整体可重定：设置环境变量 HOTWORD_SCOUT_RUNTIME=D:\你的路径 即可
# （db/报告/热词/cookies/日志全部跟过去；定时任务/编排脚本自由选盘，默认仍在仓库内）
_rt_env = os.environ.get("HOTWORD_SCOUT_RUNTIME")
RUNTIME_DIR = Path(_rt_env).resolve() if _rt_env else BASE_DIR / "runtime"
RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = RUNTIME_DIR / "xianyu.db"
COOKIE_PATH = RUNTIME_DIR / "cookies.txt"             # 空文件=匿名；上小号时整串替换
SAMPLE_PATH = RUNTIME_DIR / "sample_search.json"      # 首次成功响应样本（--mock 回归用）
HOT_KEYWORDS_PATH = RUNTIME_DIR / "hot_keywords.txt"  # 下游爬虫消费的输出
ALERT_DIR = RUNTIME_DIR / "alerts"
KEYWORDS_FILE = BASE_DIR / "keywords.txt"
PROBE_KEYWORDS_FILE = BASE_DIR / "keywords_probe.txt"  # 漏斗探针词（state=probe，普通采集不含）

# ---------- 接口 ----------
SEARCH_API_URL = "https://h5api.m.goofish.com/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/"
APP_KEY = "34839810"        # 闲鱼网页版公共 appKey（签名用，与 goofish 网页一致）

# 搜索请求 data 模板（来源：goofish-client / 掘金逆向文交叉验证）
SEARCH_DATA_TEMPLATE = {
    "pageNumber": 1,
    "keyword": "",
    "fromFilter": False,
    "rowsPerPage": 30,
    "sortValue": "",
    "sortField": "",
    "customDistance": "",
    "gps": "",
    "propValueStr": {},
    "customGps": "",
    "searchReqFromPage": "pcSearch",
    "extraFilterValue": "{}",
    "userPositionJson": "{}",
}

# 请求头刻意精简：多余的 Sec-Fetch 头会触发风控超时（52pojie 有案例）
# 指纹一致性（2027-01-01 风控第7条）：旧组合 UA/sec-ch-ua=Chrome159 而
# curl_cffi TLS/JA3=chrome131，版本错位是现成机器特征。离线核查已装
# curl_cffi 0.17.1 的 BrowserType 枚举：Windows Chrome 最高 chrome154
# （亦为其 DEFAULT_CHROME），无 159 目标。故全链路对齐 154——一致性
# 优先于版本号新。验证点：冷却到期后的 1 请求探针即验新指纹，探针
# 成功才进恢复阶梯；若探针命中风控，冷却自动递增，不要 --force 硬闯。
FINGERPRINT_CHROME_VERSION = 154
HTTP_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   f"(KHTML, like Gecko) Chrome/{FINGERPRINT_CHROME_VERSION}.0.0.0 Safari/537.36"),
    "Accept": "application/json",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Content-Type": "application/x-www-form-urlencoded",
    "Origin": "https://www.goofish.com",
    "Referer": "https://www.goofish.com/",
    "Sec-Ch-Ua": (f'"Google Chrome";v="{FINGERPRINT_CHROME_VERSION}", '
                  f'"Not/A)Brand";v="8", "Chromium";v="{FINGERPRINT_CHROME_VERSION}"'),
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-site",
    "Priority": "u=1, i",
}
# curl_cffi（pip install curl_cffi）TLS/JA3 指纹模拟目标；未装库则回退原生 requests。
# 与 UA/sec-ch-ua 同源于 FINGERPRINT_CHROME_VERSION，改版本只改上面一处。
IMPERSONATE = f"chrome{FINGERPRINT_CHROME_VERSION}"

# ---------- 详情采集（想要数） ----------
# 2026-10 实测：搜索列表响应已不带想要数（wantNum 恒 0），需逐个商品调详情接口。
# DETAIL_SAMPLE_SIZE = 每个关键词抽搜索结果前 N 条调详情拿想要数，其余用 均值x在售数 估算。
# 调小=更省请求更稳，调大=更准；=60(每词2页总量) 时等价全量精确。
# 2026-12-31 熔断教训：15 时每词 17 请求、一轮上限约 1326，35 词约 595 请求
# 58 分钟撞 RGV587。降到 8：每词 10 请求、一轮上限约 780（-41%）；存量口径
# 已是采样中位数，8 条中位数精度损失小，换风控窗口余量。
DETAIL_SAMPLE_SIZE = 8
DETAIL_API_URL = "https://h5api.m.goofish.com/h5/mtop.taobao.idle.pc.detail/1.0/"
DETAIL_DATA_TEMPLATE = {"itemId": "", "needFlash": False}

# ---------- 采集节奏（风控红线：日级低频，不加速） ----------
MAX_PAGES_PER_KEYWORD = 2    # 每词抓几页（每页 30 条）
SLEEP_MIN = 4.0              # 相邻请求随机延时下限（秒）——15:43 从 2.0 上调：速率型限流下换更长单轮窗口
SLEEP_MAX = 8.0              # 上限
REQUEST_TIMEOUT = 30         # 单请求超时（秒）
NETWORK_RETRY = 2            # 网络错误重试次数
NETWORK_RETRY_WAIT = 5       # 网络重试间隔（秒）
TOKEN_RETRY = 1              # token 错误重试次数（Set-Cookie 新值重算签名再试一次）

# ---------- 风控熔断补强（2026-12-31） + 风控四条（2027-01-01） ----------
# 教训：595 请求/58 分钟撞 RGV587，6h 冷却后 6 词再撞——问题在累计量+
# 账号/IP 已被标记，不在间隔。六个本地闲鱼项目审计结论：单次量极小、
# 撞了停号、单号等自然消退给 24h（ai-goofish-monitor FailureGuard）。
CAPTCHA_COOLDOWN_HOURS = 24  # 熔断冷却锁：captcha 后 N 小时内拒绝再采（6->24，
                             # 6h 已实测不够）；状态落盘 guard_state，重启不解除；
                             # main.py --force 可越过（打印警告）
COOLDOWN_MAX_HOURS = 72      # 探针/恢复期再熔断冷却递增 24->48->72 封顶
RECOVERY_DAILY_CAPS = (10, 25, 50)  # 探针成功后阶梯爬坡：首日/次日/第三日（方案1测试后2027-01-02恢复）
                             # 单日请求上限（含探针本身），第四日起恢复正常单日顶
REQUEST_BUDGET_PER_RUN = 150  # 单轮请求硬顶（搜索/详情/联想/token 与网络重试全算）
REQUEST_BUDGET_PER_DAY = 300  # 单日请求硬顶（跨轮累计，落盘 request_daily）
# 传输层统一节流：按类型分档宽抖动、start-to-start 计时（guard.RequestGate）。
# 搜索/联想 60-75s、详情 12-20s（Kun 2027-01-02 拍板：先只改搜索/联想）。
# 方案1实测依据：统一60-75s广扫230词460请求（搜索+联想）全程未触发，
# 当日累计跑到715请求没撞，远超25-40s间隔的248撞墙线；深挖首个详情请求
# 撞RGV587（本轮467请求/8h43m，当日累计722）——详情风控独立/更严，
# 详情节流保持12-20s不变，深挖拆日/限量另议。
THROTTLE_INTERVALS = {"search": (60.0, 75.0), "suggest": (60.0, 75.0),
                      "detail": (12.0, 20.0)}
DETAIL_CACHE_DAYS = 3        # 详情跨天缓存：近 N 天拉过的商品跳过详情请求用缓存 want
DETAIL_FAIL_STREAK_LIMIT = 10  # 详情接口连续失败达此数 -> 提前熔断（软封禁信号，
                               # 不把剩余词的详情请求全烧完）；成功一次清零，跨词累计
SEARCH_FAIL_STREAK_LIMIT = 5   # 搜索接口连续失败达此数（词）-> 提前熔断；成功一次清零

# ---------- 指标权重（正常期；warm-up 期缺增速项按 metrics.py 逐行再归一化） ----------
# 综合分权重（2026-12-31 增量改造）：有增量数据时四项齐全；无增量时
# 降级为存量想要中位数 + 竞争度并按可用权重再归一化（metrics.compute_scores）。
WEIGHT_INC_RATIO = 0.35      # 增量供需比 = Δ想要/天 ÷ 新增样本数
WEIGHT_DELTA_VOLUME = 0.25   # Δ想要/天规模（同商品两期想要差）
WEIGHT_NEW_WANT = 0.20       # 新品想要中位数（新进样本起量速度）
WEIGHT_COMPETITION = 0.20    # 竞争度（负向：卖家集中度+重复标题率）
# 旧存量权重保留兼容（不再进综合分）
WEIGHT_DEMAND_SUPPLY = 0.30
WEIGHT_VOLUME = 0.25
WEIGHT_GROWTH = 0.25

GROWTH_BASE_WINDOW_DAYS = (2, 10)   # 增速基期：[today-10, today-2] 内最近一个有数据的日子
GROWTH_CLIP = (-1.0, 3.0)           # 增速裁剪区间，防极端值污染归一化
MIN_SAMPLE_SIZE = 10                # 在售数 < 此值 → 报告标"样本少"
ZERO_RESULT_ALERT_DAYS = 3          # 连续 N 天 0 在售 → 报告提醒人工复核

# ---------- 滚雪球自动选词（PLAN #7：自动找词 + 自动挑词，人工只剩锚点词） ----------
# 词池状态机：候选(四道门槛) -> trial 试爬 -> 达标转 active；active 上限，末位淘汰。
# 出词：hot_keywords.txt 只出 active 池复合分 Top-M（原来全量透传）。
SNOWBALL_ENABLED = True             # 总开关：False = 老行为（只爬种子词，全量出榜）
MAX_NEW_WORDS_PER_DAY = 5           # 每日新进 trial 词数上限（词数=请求量，RGV587 教训）
SNOWBALL_ADMIT_NEW = True           # 2026-11-19 重新开启新词挖掘（2026-10-26 曾因在售上限 ~50 关闭消化存量）。
                                     # 只停"新候选进 trial"；trial 判定/active 末位淘汰/修饰词表照常。
                                     # 想再开挖掘改 True 即可。
ACTIVE_POOL_CAP = 40                # 雪球 active 词池上限（种子锚点词不计入、不可被淘汰）
TRIAL_DAYS = 3                      # trial 试爬天数（有数据的天数，够了才评估）
TRIAL_MIN_ITEMS = 50                # trial 达标①：日均在售数（有竞争=有市场；2页60条可见）
TRIAL_MIN_RATIO = 1.0               # trial 达标②：日均供需比 ≥1（想要追得上在售）
ACTIVE_BAD_RATIO = 1.0              # active 末位淘汰线：供需比连续 N 天低于此值
ACTIVE_BAD_DAYS = 5                 # 连续 N 天 → 退役

# 词形与黑名单（门槛①②）
CAND_MIN_CHARS, CAND_MAX_CHARS = 2, 8   # 候选词长度（去空白后）
GENERIC_WORDS = ("资料", "真题卷", "真题", "模板", "教程", "大全", "合集", "电子版", "汇总",
                 "整理", "全套", "系列", "资料包", "素材", "课程", "包", "合集包")
                 # 泛词剥掉后没有剩字的候选不收（单"资料/教程"不收），与 publisher copywriter 同源口径
BLACKLIST = ("网课", "破解", "盗版", "外挂", "辅助", "账号", "租号", "借号", "代练", "代刷",
             "刷单", "引流", "网赚", "兼职", "微信", "加v", "威信", "vx", "私聊", "低价出",
             "免费领", "白嫖", "福利", "回收", "出租", "多少钱", "怎么样", "百度网盘", "网盘资源",
             "拍下", "秒发", "后续费用", "包更新", "售后服务", "拍下即",
             "终身制", "不满意退",
             # 2026-10-20 增补（三轮垃圾词实爆）：灰产红线 + 卖家话术碎片
             "充值", "礼品", "代充", "switch", "xbox", "ps5", "任天堂", "付费app",
             "套路", "市面上", "自用", "保姆", "紧跟", "专业版", "额外领取",
             "手机浏览器", "打开链接",
             # 2026-10-26 增补（10-21/24 话术词两批自动转正实爆，人工清理 32 词的词形汇总）
             "优惠券", "抵扣", "馅饼", "辛苦费", "客服删除", "不会超过", "库存充足", "支持中文",
             "并非课程", "全新玩法", "整理资料", "自行承担", "人工服务费", "用来下载",
             "游戏", "讲透", "链路", "变现", "无理由", "申诉", "认真了解", "无法控制",
             "wangpan", "三角洲", "执业律师", "法律援助", "虚拟资料", "arcade",
             # 2026-12-31 jieba 验收增补：卖家话术/平台提示碎片（12-23 标题实测）
             "不要发送", "敏感信息", "默认存在", "存在笔记", "网盘发货", "固定上新",
             "高分必备", "每周固定", "画面细节", "表达参考", "镜头表达", "支持网盘",
             "请勿发送", "发送违规", "自动发货", "标价就是", "营闲")
             # 平台红线/导流词 + 卖家承诺话术 + 灰产类目（充值卡/共享账号/盗版游戏机）
             # + 话术碎片（"没有任何套路/自用请勿"式 boilerplate，2026-10-14/19/20 三批实爆）：
             # 候选含任一即弃（substring 匹配）

# 源①：快照标题 n-gram 挖掘（主力，零新增协议）
NGRAM_MIN_LEN, NGRAM_MAX_LEN = 2, 4  # 滑窗长度（字），中文词组主力区间（jieba 未装时的回落路径）
NGRAM_MIN_HITS = 15                  # n-gram 至少出现在 N 个不同商品标题（热度证据）
SNOWBALL_USE_JIEBA = True            # 装了 jieba 走词级挖掘（1~3 连续词，治跨词碎片），未装自动回落字符窗
CAND_MAX_KEYWORD_SPREAD = 3          # 命中横跨 >= N 个在爬词 = 跨市场通用语（"自动发货"式），弃

# 源②：搜索联想接口（买家下拉真实搜索词，+1 mtop 调用/词）
SUGGEST_API_URL = "https://h5api.m.goofish.com/h5/mtop.taobao.idlemtopsearch.pc.search.suggest/1.0/"
SUGGEST_DATA_TEMPLATE = {"inputWords": "", "searchReqFromPage": "xyPcHome", "bucketId": 30, "type": 0}
SUGGEST_FOR_TOP_N = 8                # 只对当日榜单前 N 词调联想（请求预算）
SUGGEST_ENABLED = True               # 接口失败自动降级（n-gram 独撑），不毁主链

# 源③：自家品反馈闭环（publish_log 的 itemId 与每日快照交叉，想要数涨的市场加权扩张）
# 路径优先级：环境变量 HOTWORD_SCOUT_PUBLISH_LOG > RUNTIME_DIR 兄弟目录 publisher\publish_log.jsonl
# （本仓库独立开源，默认找不到文件 = 反馈源关闭，不影响其他源）
FEEDBACK_PUBLISH_LOG = ""
FEEDBACK_BOOST = 3.0                 # 反馈命中的候选分数乘数（雪往钱多处滚）
FEEDBACK_MAX_AGE_DAYS = 60           # 只看发布距今 N 天内的自家品（太老的市场信号过期）

# ---------- 漏斗模式（2026-12-31：广扫发现品类 + 深挖验证供需） ----------
# 广扫：全词池（种子+trial+探针）只调搜索第1页+联想（2请求/词，零详情）；
# 深挖：广扫分前 FUNNEL_DEEP_N 词补第2页+详情采样（1+DETAIL_SAMPLE_SIZE 请求/词）。
# 请求预算：漏斗预算顶与单轮/单日硬顶取小（2027-01-01 起单轮 150 生效，
# 203 词广扫 406 超顶 -> 分片轮采：每轮广扫约 45 词+深挖约 6 词，
# 游标落盘轮换，多轮覆盖全池；见 funnel.plan_funnel）。
FUNNEL_DEEP_N = 30
FUNNEL_REQUEST_BUDGET = 600   # 漏斗自身预算顶（与单轮/单日顶取小后才是实际顶）
# 最新发布排序供给增量（预留，默认关）：sortField/sortValue 的真实参数值未经实测
# 确认（冷却期不联网验证），开启前须在浏览器 DevTools 抓一次「最新发布」排序的
# 搜索请求核对参数，填入下面两项再置 True。切勿猜值默认开启。
LATEST_SORT_ENABLED = False
LATEST_SORT_FIELD = ""   # 待实测确认
LATEST_SORT_VALUE = ""   # 待实测确认

# 出词与联动
TOP_M_OUTPUT = 60                    # hot_keywords.txt 只出 active 复合分 Top-M（给 restock）；2026-10-26 25→60：调研批加 37 词后 active 将至 ~53，25 会让过半新词出不了货
NGRAM_TOP_PATH = RUNTIME_DIR / "ngram_top.txt"   # 当日高频修饰词表（喂 copywriter 标题长尾）
NGRAM_TOP_N = 40                     # 修饰词表条数（门槛比候选宽：泛词/真题/冲刺正是要的修饰词）
