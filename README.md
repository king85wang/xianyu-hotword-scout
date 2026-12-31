# 闲鱼热词侦察 xianyu-hotword-scout

按关键词每日采集闲鱼在售商品数据，自动计算 **供需比 / 想要数增速 / 价格带 / 竞争度**，产出爆款关键词排行榜。纯 Python、零数据库服务（SQLite 单文件），依赖见 requirements.txt（requests/curl_cffi/jieba），每天跑一次一次几毛钱请求量。

适合场景：虚拟资料/选品调研——你维护一份种子关键词表，它每天告诉你哪个词背后的市场值得做。

## 协议现状（2026-10 实测，看这个能省你半天）

| 事项 | 状态 |
|---|---|
| 搜索接口 `mtop.taobao.idlemtopsearch.pc.search/1.0` | ✅ 可用，**需登录 cookies**（匿名直调已被 `RGV587_ERROR::SM` 风控拦截，换 UA 无效） |
| **搜索列表的想要数** | ❌ **2026 起已清空**：`clickParam.args.wantNum` 恒 `"0"`、`exContent.want` 恒空串（2024-2025 的老教程/老项目都在吃这个坑） |
| 想要数正确来源 | ✅ 详情接口 `mtop.taobao.idle.pc.detail/1.0` 的 `data.itemDO.wantCnt`，本工具按此实现 |
| 搜索联想 `mtop.taobao.idlemtopsearch.pc.search.suggest/1.0` | ✅ 可用（2026-10 实测，PC 端下拉联想；data: `{inputWords, searchReqFromPage:"xyPcHome", bucketId:30, type:0}`，取 `data.items[].suggest`） |
| 搜索接口 v2（`/2.0/`） | ❌ 不存在（`FAIL_SYS_API_NOT_FOUNDED`） |
| 请求头 | ⚠️ 精简到 4 项即可；多余的 `Sec-Fetch-*` 头会触发风控超时 |
| 签名 | 标准 h5 mtop：`md5(token & t & appKey34839810 & data)`，token 取 cookie `_m_h5_tk` 下划线前段 |

## 效果示例（真实数据，Day 1）

```
| 排名 | 关键词           | 综合分 | 供需比 | 想要总数 | 在售 | 增速 | 价格P25/P50/P75 |
|   1  | PPT模板          | 0.87  | 535.9 | ~32155  | 60  |  —  | 1/1/1  |
|   2  | 考研资料         | 0.72  | 435.7 | ~26142  | 60  |  —  | 1/2/3  |
|   3  | 注册电气工程师资料 | 0.13  |  32.3 |  ~1938  | 60  |  —  | 4/12/36 |
```

第 8 天起增速指标自动启用（需要历史数据），榜单从"当日快照"升级为"趋势判断"。

## 快速开始

```
git clone https://github.com/cumin777/xianyu-hotword-scout.git
cd xianyu-hotword-scout
python -m venv .venv && .venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe selftest.py   # 环境自测（Python 3.10+）
```

1. **填 cookies**（必需）：浏览器登录闲鱼 www.goofish.com → F12 → 网络 → 随便搜个词 →
   点列表里 `h5api.m.goofish.com` 的请求 → 标头 → 请求标头 → 复制整行 `cookie:` 值 →
   粘贴到 `runtime\cookies.txt`（单行，文件在首次运行后自动建目录，手动建也行）。
   格式详见 `cookies.example.txt`。粘的串里需含 `unb=`、`cookie2=`、`_m_h5_tk=`。
2. **改关键词表**：`keywords.txt`，每行一个，`#` 开头是注释。这就是你的选品范围（滚雪球词池不占这里，自动扩张）。
3. **跑**：`python main.py`
4. **jieba 为必需依赖**（已在 requirements.txt）：词级挖掘——词级挖掘（1~3 个连续词 + 词性收尾过滤），字符滑窗的"跨词碎片"（如从"全流程实操资料"里挖出"程实操资"）从根上消失；不装自动回落字符窗，功能不受影响。

产出（默认都在 `runtime\`，可用环境变量整体重定，见下）：
- `hot_keywords.txt` —— 每行一个关键词，按综合分降序。**机器消费格式，保持稳定**，直接给下游脚本读
- `report_日期.md` —— 人看的日报：指标明细表、样本量警告、零在售提醒
- `xianyu.db` —— 全部历史快照（SQLite，可用任意工具查）

## 自定义产物路径

设置环境变量即可把全部产物（db/报告/热词/cookies/日志）整体挪到你指定的目录：

```
set HOTWORD_SCOUT_RUNTIME=D:\data\hotword-scout
```

- `run_daily.bat` 自动认这个变量（日志也跟着走），定时任务里想换产物盘改系统环境变量即可
- 换路径后已有的 `cookies.txt` / `xianyu.db` 记得一起搬过去，否则等于冷启动
- 不设置 = 默认仓库内 `runtime\`，行为与旧版完全一致

## 定时运行（Windows 任务计划）

```
schtasks /Create /TN "xianyu-hotword-scout" /TR "D:\你的路径\xianyu-hotword-scout\run_daily.bat" /SC DAILY /ST 08:30 /F
```

Linux 用 crontab 等价替换即可（脚本本身无 Windows 依赖，bat 只是包装）。

## 漏斗模式（funnel.py，2026-12-31）：广扫发现品类 + 深挖验证供需

普通模式每词 10 请求（2 搜索+8 详情），词池扩到 200 必撞风控。漏斗模式
`python main.py --funnel` 把请求花在刀刃上，**默认普通模式行为完全不变**：

- **广扫**：全词池（种子+trial+探针，约 200 词）只调搜索第 1 页+联想，
  2 请求/词、零详情；广扫分 = 供给规模/价格带/引流价/标题命中/新鲜度/卖家分散
  （全用已有字段，不花额外请求）。
- **深挖**：本片广扫分前 `FUNNEL_DEEP_N`（默认 30）词补第 2 页+详情采样 8，
  完整增量指标照旧。
- **分片轮采**（2027-01-01）：实际预算顶 = 漏斗顶 600 / 单轮顶 150 / 单日
  剩余取小，默认 150。203 词广扫需 406 请求超顶，故每轮只扫一片：
  广扫约 45 词（90 请求）+ 深挖约 6 词（54 请求）= 144，游标落盘
  （guard_state.funnel_cursor）轮换，约 5 轮覆盖全池；深挖只在本片内选，
  跨片排名等全池轮完再比。
- **探针词** `keywords_probe.txt`：虚拟赛道未覆盖类目（教育考证/职业技能/
  设计素材/音视频/软件插件/编程/摄影/音乐/生活/游戏虚拟/办公/语言，120 词），
  入库 state='probe'，**普通采集/补采不含探针**（`get_crawl_words` 只取
  active/trial），只在漏斗广扫时采集。广扫分持续靠前的探针词，人工确认后
  移入 `keywords.txt` 转正为种子；探针文件删词即退役。
- **联想全量**：广扫对每词调联想，新词落 `runtime/funnel_suggest_candidates.txt`
  供复核（不自动进 trial，每日准入上限仍由滚雪球管）；滚雪球当日不再重复调联想。
- **熔断纪律不变**：冷却锁/连败熔断在漏斗同样生效，广扫熔断整轮停不进深挖。
- 最新发布排序供给增量为代码预留（`LATEST_SORT_ENABLED` 默认关，sortField/
  sortValue 参数待浏览器实测确认后填入开启，切勿猜值）。
- 离线测试 `python test_funnel.py`（分流/预算/探针隔离/熔断停广扫）。

## 滚雪球自动选词（snowball.py，2026-10-13）

只维护**种子锚点词**（keywords.txt），其余交给词池自演化：自动找词 → 试爬验证 → 达标转正 → 弱势淘汰。`config.SNOWBALL_ENABLED=False` 可回到老行为（只爬种子词、全量出榜）。

```
三源候选                     四道门槛                  状态机
① 快照标题 n-gram(主力)  →   词形 2~8字去泛词/去碎片 →  trial 试爬 3 天
② 搜索联想(买家真实词)  →   平台红线黑名单            日均在售≥50 且 供需比≥1 → active
③ 自家品反馈(想要数涨)  →   同市场去重(词形+命中集)   trial 不达标 / active 连续5天弱 → retired
                             热度证据(≥10 商品命中)    雪球 active 池上限 40，满员末位让位
```

- **节奏**：每日新进 trial ≤ 5 词（词数=请求量）；联想接口只对当日榜单前 8 词各调 1 次
- **准入排序**：反馈加权的钱方向 > 更具体的市场短语（密度=想要数/命中数，宽词分数天然更高，按分会选宽弃专）> 联想补位
- **质量三闸（2026-10-14 首日实测迭代）**：① 命中横跨 ≥3 个在爬词 = 跨市场通用语（"自动发货/烂大街的"），弃；② jieba 词级 gram + 单字/数字 token 断链（治"程实操资"式跨词碎片）；③ 词性收尾过滤——市场词必名词性收尾（n/v/a/eng），"不是外面"式话术碎片不进候选；另有卖家承诺话术黑名单（拍下/秒发/后续费用…）
- **出词**：`hot_keywords.txt` 只出 active 池复合分 Top-M（默认 6，trial 不出品），种子词年份旁注照旧回填
- **副产物**：`ngram_top.txt` 当日高频修饰词（宽口径，泛词/真题正是修饰词），喂下游文案标题带搜索长尾
- **反馈闭环**：自家的 publish_log（jsonl：`item_id/title/ts`）与每日快照交叉，想要数上涨的品其标题词加权扩张——雪往钱多处滚。路径按优先级：环境变量 `HOTWORD_SCOUT_PUBLISH_LOG` > config 直配 > `RUNTIME_DIR` 兄弟目录 `publisher\publish_log.jsonl`（配合 xianyu-pipeline 布局免配置）；都没有 = 该源自动关闭
- 种子词（source=seed）不进状态机、不占池上限、永不被机器淘汰；keywords.txt 里删掉的种子才退役
- 所有旋钮集中在 `config.py` 滚雪球段；离线回归 `python test_snowball.py`（挖词/门槛/反馈/状态机/出品全链不出网）

## 指标口径（2026-12-31 增量改造）

综合分（有增量基期时）= `0.35*增量供需比 + 0.25*Δ想要/天 + 0.20*新品想要中位数 + 0.20*(1-竞争度)`，各指标当日跨关键词 min-max 归一化（增量类先 signed-log 压缩），权重在 `config.py` 可调。无基期（首期/新词）降级为存量想要中位数 + 竞争度，报告「口径」列标注。

- **增量供需比** = Δ想要/天 ÷ 新增样本数。Δ想要 = 同商品相邻两期快照想要差（两期都有采样值者）按间隔天数折算；新增样本 = 新进搜索样本的 item_id 数，**不是全站新上架**。
- **样本在售上限 60**（2 页×30，截断样本非全站供给）；消失率 = 上期样本本期不在的占比，含排名漂移，不等于下架/售出。
- **存量想要中位数**：详情抽样（默认前 8 条，2026-12-31 由 15 降，请求量 -41%）的中位数，抗头部老链接拉偏；`want_total` = 中位数×样本在售，仅作存量参考。
- **竞争度** = (卖家集中度 + 重复标题率)/2。报告另列**卖家Top占比**（头部卖家商品占比）与**新品占比**（7 天内发布占比，publish_time 可解析者中；2026-12-31 实测搜索接口未给 publish_time、历史全 NULL，该列恒「—」直到字段恢复，解析代码已容错就绪）。
- **价格带**剔除 ≤1 元引流价后算 P25/P50/P75，报告单列引流价占比。
- 滚雪球候选门槛：标题命中 ≥15 个不同商品（2026-12-31 由 10 上调，jieba 词级挖掘 + log 压缩想要分）。

## 运行纪律（2027-01-01 风控四条）

背景：595 请求/58 分钟撞 RGV587、6h 冷却后 6 词再撞。六个本地闲鱼项目
审计结论：没人靠拉长间隔防风控，防线是单次量极小+撞了停号+单号等 24h。

- **请求预算硬顶**：单轮 `REQUEST_BUDGET_PER_RUN`（默认 150）、单日
  `REQUEST_BUDGET_PER_DAY`（默认 300，跨轮落盘累计）；搜索/详情/联想/
  token 与网络重试的每一次实际 HTTP 调用都计数（传输层 guard.RequestGate）。
  达顶优雅收工（exit 0，已采照常聚合出报告，报告标注预算收工+未采词），
  `--resume` 分天续采与预算顶共存。普通模式 83 词全采需约 830 请求，
  默认顶下约 6 轮（分天）覆盖——这是有意为之，先保账号。
- **冷却 24h 落盘 + 探针恢复**：熔断后 `CAPTCHA_COOLDOWN_HOURS`（默认 24，
  6h 已实测不够）小时内拒绝再采，状态落盘 guard_state 重启不解除；
  到期首次运行只发 1 个搜索探针，成功才进采集并走恢复阶梯
  `RECOVERY_DAILY_CAPS`（首日 10 → 次日 25 → 第三日 50 请求/天，含探针，
  第四日起恢复 300/天）；探针/恢复期再熔断冷却递增 24→48→72h 封顶。
  `--force` 可越过冷却（打印警告，慎用）；`--mock`/`--score-only` 不受锁。
- **传输层统一节流**：所有请求过同一闸门，按类型分档宽抖动、
  start-to-start 计时：搜索/联想 25–40s、详情 12–20s（config 可调）。
  单轮 150 请求约 **1–1.5 小时**，定时任务请预留窗口、避开整点。
- **详情跨天缓存**：近 `DETAIL_CACHE_DAYS`（默认 3）天拉过详情的商品
  跳过详情请求用缓存 want（报告标注命中率）；老快照自动回填缓存。
  增量指标口径不变，缓存值即最近一次实测想要数。
- **错误四分法**（2027-01-01 风控第5条）：每个 mtop 响应按 `ret` 字段
  （不只看 HTTP 状态）分类，搜索/详情/联想同规——**风控**
  （`FAIL_SYS_USER_VALIDATE`/`RGV587`/`punish`/`captcha`/`x5secdata`/
  被挤爆/账号存在风险）停整轮进 24h 冷却递增、零重试；**登录失效**
  （`SESSION_EXPIRED`/`NOT_LOGIN`/`ILLEGAL_ACCESS` 保守归类/请先登录等）
  停整轮、告警提示刷新 cookie、零重试、**不进风控冷却递增**（exit 1，
  run_status=`session_expired`）；**token 过期**（`TOKEN_EXOIRED/EMPTY`）
  是唯一允许重签重试 1 次的；**业务失败**（其他 ret 非 SUCCESS）计连败
  阈值（搜索 ≥5/详情 ≥10 提前熔断）。报告/告警文件区分风控与登录失效。
- **指纹一致性**（2027-01-01 风控第7条）：UA/sec-ch-ua/TLS 指纹全链路
  同版本。旧组合 UA=Chrome159 而 curl_cffi 指纹=chrome131 版本错位；
  已装 curl_cffi 0.17.1 的 BrowserType 枚举最高只到 `chrome154`
  （亦为其 DEFAULT_CHROME），故全链路对齐 **Chrome 154**
  （`config.FINGERPRINT_CHROME_VERSION` 单点管理，一致性优先于版本号新）。
  无随机 device 标识。**验证点**：冷却到期后的 1 请求探针即验新指纹，
  成功才进恢复阶梯；探针命中风控则冷却自动递增，不要 `--force`。
- 熔断（exit 2）后**不自动重试**：`resume_loop.sh` 已退役，续跑须人工确认
  cookie/账号状态后手动 `main.py --resume`。
- **连续失败熔断**：详情连续失败 ≥10 或搜索连续失败 ≥5 词提前熔断，
  成功清零；熔断/预算收工日滚雪球跳过联想源，ngram 离线挖掘照常。
- 报告区分「零在售词（已采确认）」与「未采词（熔断/预算/失败未确认）」。
- **新采集节奏建议**：分天轮采——普通模式每天 1 轮（≤150 请求）用
  `--resume` 推进，漏斗模式每轮一片约 5 轮覆盖 203 词；恢复阶梯期内
  只跑小预算轮次。定时任务需在 cookie 有效时再注册。

## 常见问题

- **`RGV587_ERROR` / `FAIL_SYS_USER_VALIDATE`**：匿名必死，检查 `runtime\cookies.txt` 是否填了登录态；cookies 失效（隔几天会过期）重新复制一次即可，程序会自动续期 `_m_h5_tk`
- **`TOKEN_FAILED`**：cookie 串里缺 `_m_h5_tk`，说明复制的不是完整请求头
- **登录失效 / `session_expired`（exit 1）**：cookie 过期，程序已停轮零重试且不进风控冷却；刷新 `runtime\cookies.txt` 后重跑即可（探针待验状态保留）
- **想要数全 0**：老项目行为（读搜索列表的 wantNum）；本仓库已改走详情接口
- **某词连续 3 天 0 在售**：日报会标注——要么词太冷，要么被静默风控，人工开浏览器验证

## 免责声明

本项目仅供学习交流与技术研究，请勿用于商业用途。数据来自公开页面，请自觉控制采集频率（默认日级低频 + 随机延时）并遵守平台服务条款。使用本工具产生的一切后果由使用者自行承担。

## 致谢

- 签名实现：[XianYuAutoDeliveryX](https://gitee.com/llj_git/xian-yu-auto-delivery-x)
- 接口路径参考：[goofish-client](https://github.com/11273/goofish-client)、[pyxianyu](https://github.com/DoLovya/pyxianyu)、掘金闲鱼逆向系列文章
- 同类思路（单品监控、Playwright 路线）：[ai-goofish-monitor](https://github.com/usagi-org/ai-goofish-monitor)
