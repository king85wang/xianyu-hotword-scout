# -*- coding: utf-8 -*-
"""抓取器。BaseFetcher 抽象 + HttpFetcher（纯 HTTP 直调 mtop 搜索接口）实现。

将来直调路线失效（连续滑块/结构大改）时，新增一个 PlaywrightFetcher
（浏览器打开搜索页、拦截 mtop 响应）替换即可——解析/入库/指标层不动。

命令行单独测试: python fetcher.py 考研资料
"""
import abc
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

try:
    from curl_cffi import requests as cf_requests
    _HAVE_CF = True        # TLS/JA3 指纹模拟（版本见 config.FINGERPRINT_CHROME_VERSION）
except ImportError:
    _HAVE_CF = False

import config
import goofish_sign
from guard import BudgetExceeded, RequestGate  # noqa: F401  (BudgetExceeded 供上层捕获)
import parser as parser_mod

# ---------- 错误四分法（2027-01-01 风控第5条，源：Ydisks 四分法+六项目信号表） ----------
# 每个 mtop 响应按 ret 字段（不只看 HTTP 状态）统一分类，搜索/详情/联想同规：
#   captcha  风控：停整轮、进 24h 冷却递增、零重试
#   session  登录失效：停整轮、提示 Kun 刷新 cookie、零重试、不进风控冷却递增
#   token    _m_h5_tk 过期：唯一允许重签重试 1 次（Set-Cookie 新值）
#   business 其他 ret 非 SUCCESS：计连败阈值（搜索>=5/详情>=10 提前熔断）
# 分类顺序 风控 > token > session > success > business：punish 类信号即使
# 伴随登录字样也按风控处理（先保账号）；token 信号明确且可自愈，优先于 session。
# 官方错误码里 EXPIRED 拼成了 EXOIRED，两种都匹配。
_TOKEN_ERRORS = ("FAIL_SYS_TOKEN_EXOIRED", "FAIL_SYS_TOKEN_EXPIRED",
                 "FAIL_SYS_TOKEN_EMPTY")
_CAPTCHA_SIGNALS = ("FAIL_SYS_USER_VALIDATE", "RGV587", "PUNISH", "CAPTCHA",
                    "X5SECDATA", "DENY_H5", "被挤爆", "账号存在风险",
                    "请完成验证", "滑块验证")
# Session 信号：拿不准的（ILLEGAL_ACCESS/NOT_LOGIN 类）保守归 session——
# 停轮等人工刷新 cookie 的代价远小于拿死 cookie 烧预算+加重标记。
_SESSION_SIGNALS = ("FAIL_SYS_SESSION_EXPIRED", "SESSION_EXPIRED",
                    "FAIL_SYS_LOGIN_EXPIRED", "LOGIN_EXPIRED",
                    "FAIL_SYS_USER_NOT_LOGIN", "NOT_LOGIN",
                    "FAIL_SYS_ILLEGAL_ACCESS", "ILLEGAL_ACCESS",
                    "请先登录", "登录已过期", "登录过期", "未登录",
                    "登录状态已失效", "会话已过期")


def classify_response(ret: str, raw: str = "", status_code: int | None = None) -> str:
    """mtop 响应四分法 -> captcha/session/token/business/success。

    ret 为 body["ret"] 拼接串；raw 为响应原文（非 JSON 的风控/登录页靠它识别）；
    status_code 仅作辅助（401 且无明确 ret -> session），不单独定风控。"""
    hay = f"{ret}\n{raw}".upper()
    if any(sig.upper() in hay for sig in _CAPTCHA_SIGNALS):
        return "captcha"
    if any(sig in ret for sig in _TOKEN_ERRORS):
        return "token"
    if any(sig.upper() in hay for sig in _SESSION_SIGNALS):
        return "session"
    if ret.startswith("SUCCESS"):
        return "success"
    if status_code == 401:
        return "session"
    return "business"


class CaptchaError(Exception):
    """命中滑块/风控。抓取器抛出，主流程据此熔断当日采集（不重试不硬闯）。"""


class SessionExpiredError(Exception):
    """登录失效（cookie 过期）。停整轮等 Kun 刷新 cookie；零重试，
    不进风控冷却递增（与 CaptchaError 分开记状态/告警）。"""


@dataclass
class FetchResult:
    ok: bool                          # True = 请求成功（EMPTY 也算成功，只是没结果）
    items: list = field(default_factory=list)   # ItemRecord 列表
    error: str | None = None          # EMPTY / NETWORK / TOKEN_FAILED / PARSE / API_xxx
    category: str | None = None       # 四分法：captcha/session/token/business/success
    raw: str | None = None            # 最近一次响应原文（成功时保留全文供 sample 落盘）


class BaseFetcher(abc.ABC):
    # 请求间限流开关：真实抓取必须限流（风控红线），离线 Mock 置 False 免空等。
    # 2027-01-01 起节流+预算统一在传输层闸门 guard.RequestGate（fetcher 层），
    # crawler/funnel/snowball 不再各自 sleep。
    rate_limited: bool = True
    gate: RequestGate | None = None   # 统一闸门；None=不计数不限流（离线 Mock）

    def _acquire(self, kind: str) -> None:
        if self.gate is not None:
            self.gate.acquire(kind)   # 预算达顶抛 BudgetExceeded

    @abc.abstractmethod
    def search(self, keyword: str, page: int,
               sort_field: str = "", sort_value: str = "") -> FetchResult: ...

    @abc.abstractmethod
    def get_want(self, item_id: str) -> int | None:
        """单个商品想要数（走详情接口）。失败返回 None；风控抛 CaptchaError。"""

    def suggest(self, keyword: str) -> list[str]:
        """搜索联想词（买家下拉真实搜索词，滚雪球源②）。默认不支持=空。"""
        return []


class HttpFetcher(BaseFetcher):
    def __init__(self, cookie_path: Path, gate: RequestGate | None = None):
        # 未传闸门也建默认闸门（单轮/单日顶+分档节流），单独跑 fetcher.py 不裸奔；
        # main 传 DB 落盘版闸门（单日跨轮累计+恢复阶梯上限）。
        self.gate = gate if gate is not None else RequestGate()
        if _HAVE_CF:
            self.session = cf_requests.Session(impersonate=config.IMPERSONATE)
        else:
            self.session = requests.Session()
        self.session.headers.update(config.HTTP_HEADERS)
        if cookie_path.exists():
            raw = cookie_path.read_text(encoding="utf-8").strip()
            for k, v in goofish_sign.trans_cookies(raw).items():
                self.session.cookies.set(k, v, domain=".goofish.com")

    def search(self, keyword: str, page: int,
               sort_field: str = "", sort_value: str = "") -> FetchResult:
        data = dict(config.SEARCH_DATA_TEMPLATE)
        data["keyword"] = keyword
        data["pageNumber"] = page
        if sort_field or sort_value:   # 最新排序预留（config 开关默认关，参数待实测）
            data["sortField"] = sort_field
            data["sortValue"] = sort_value
        data_str = json.dumps(data, ensure_ascii=False, separators=(",", ":"))

        token_attempts = config.TOKEN_RETRY + 1
        for attempt in range(token_attempts):
            resp, err = self._mtop_request("mtop.taobao.idlemtopsearch.pc.search",
                                           config.SEARCH_API_URL, data_str,
                                           "a21ybx.search.0.0", kind="search")
            if err == "NETWORK":
                return FetchResult(False, error="NETWORK")
            raw = resp.text
            try:
                body = resp.json()
            except ValueError:
                cat = classify_response("", raw, getattr(resp, "status_code", None))
                if cat == "captcha":
                    raise CaptchaError(f"{keyword} 第{page}页 命中风控（非JSON响应）")
                if cat == "session":
                    raise SessionExpiredError(f"{keyword} 第{page}页 登录失效（非JSON响应）")
                return FetchResult(False, error="PARSE", raw=raw[:2000], category="business")
            ret = ";".join(body.get("ret") or [])
            cat = classify_response(ret, raw, getattr(resp, "status_code", None))
            if cat == "token":
                if attempt + 1 < token_attempts:
                    continue   # session 已收下 Set-Cookie 新 _m_h5_tk；重试过闸门节流
                return FetchResult(False, error="TOKEN_FAILED", raw=raw[:2000], category="token")
            if cat == "captcha":
                raise CaptchaError(f"{keyword} 第{page}页 命中风控: {ret[:80]}")
            if cat == "session":
                raise SessionExpiredError(f"{keyword} 第{page}页 登录失效: {ret[:80]}")
            if cat == "business":
                return FetchResult(False, error=f"API_{ret[:50]}", raw=raw[:2000],
                                   category="business")

            parsed = parser_mod.parse_search_response(body)
            if parsed.total > 0 and len(parsed.items) * 2 < parsed.total:
                # 超半数条目解析不出 → 疑似响应结构变更，别把残缺数据当真
                return FetchResult(False, error="PARSE", raw=raw[:2000], category="business")
            if not parsed.items:
                return FetchResult(True, items=[], error="EMPTY", raw=raw, category="success")
            return FetchResult(True, items=parsed.items, raw=raw, category="success")

        return FetchResult(False, error="TOKEN_FAILED")

    def get_want(self, item_id: str) -> int | None:
        """调详情接口拿单个商品想要数（data.itemDO.wantCnt）。

        失败（网络/结构/接口错误）返回 None，不抛——想要数是抽样补数，
        单条失败不该毁掉整轮采集；风控例外（CaptchaError 上抛触发熔断）。
        """
        data = dict(config.DETAIL_DATA_TEMPLATE)
        data["itemId"] = item_id
        data_str = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        token_attempts = config.TOKEN_RETRY + 1
        for attempt in range(token_attempts):
            resp, err = self._mtop_request("mtop.taobao.idle.pc.detail",
                                           config.DETAIL_API_URL, data_str,
                                           "a21ybx.item.detail.0.0", kind="detail")
            if err == "NETWORK":
                return None
            raw = resp.text
            try:
                body = resp.json()
            except ValueError:
                cat = classify_response("", raw, getattr(resp, "status_code", None))
                if cat == "captcha":
                    raise CaptchaError(f"详情 {item_id} 命中风控（非JSON响应）")
                if cat == "session":
                    raise SessionExpiredError(f"详情 {item_id} 登录失效（非JSON响应）")
                return None
            ret = ";".join(body.get("ret") or [])
            cat = classify_response(ret, raw, getattr(resp, "status_code", None))
            if cat == "token":
                if attempt + 1 < token_attempts:
                    continue   # token 重试同样过闸门（计数+节流）
                return None
            if cat == "captcha":
                raise CaptchaError(f"详情 {item_id} 命中风控: {ret[:60]}")
            if cat == "session":
                raise SessionExpiredError(f"详情 {item_id} 登录失效: {ret[:60]}")
            if cat == "business":
                return None        # 计详情连败阈值（crawler 侧）
            try:
                return int(body["data"]["itemDO"]["wantCnt"])
            except (KeyError, TypeError, ValueError):
                return None
        return None

    def suggest(self, keyword: str) -> list[str]:
        """搜索联想接口（滚雪球源②）：data.items[].suggest = 买家下拉真实搜索词。

        调用形状取自 goofish.com PC 端 p_layout.js（2026-10 实测 SUCCESS）。
        失败返回 []（联想是候选来源之一，挂了不该毁采集）；风控抛 CaptchaError。
        """
        data = dict(config.SUGGEST_DATA_TEMPLATE)
        data["inputWords"] = keyword
        data_str = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        token_attempts = config.TOKEN_RETRY + 1
        for attempt in range(token_attempts):
            resp, err = self._mtop_request("mtop.taobao.idlemtopsearch.pc.search.suggest",
                                           config.SUGGEST_API_URL, data_str,
                                           "a21ybx.search.0.0", kind="suggest")
            if err == "NETWORK":
                return []
            raw = resp.text
            try:
                body = resp.json()
            except ValueError:
                cat = classify_response("", raw, getattr(resp, "status_code", None))
                if cat == "captcha":
                    raise CaptchaError(f"联想 {keyword} 命中风控（非JSON响应）")
                if cat == "session":
                    raise SessionExpiredError(f"联想 {keyword} 登录失效（非JSON响应）")
                return []
            ret = ";".join(body.get("ret") or [])
            cat = classify_response(ret, raw, getattr(resp, "status_code", None))
            if cat == "token":
                if attempt + 1 < token_attempts:
                    continue   # token 重试同样过闸门（计数+节流）
                return []
            if cat == "captcha":
                raise CaptchaError(f"联想 {keyword} 命中风控: {ret[:60]}")
            if cat == "session":
                raise SessionExpiredError(f"联想 {keyword} 登录失效: {ret[:60]}")
            if cat == "business":
                return []
            try:
                items = body["data"]["items"]
            except (KeyError, TypeError):
                return []
            return [it["suggest"] for it in items
                    if isinstance(it, dict) and it.get("suggest")]
        return []

    def _mtop_request(self, api: str, url: str, data_str: str, spm_cnt: str,
                      kind: str = "search"):
        """发一次签名 mtop 请求（搜索/详情/联想共用）。网络错误重试 NETWORK_RETRY 次。

        每一次实际 HTTP 调用（含 token 重试、网络重试）先过统一闸门：
        预算计数 + 分档节流。预算达顶抛 BudgetExceeded（优雅收工信号）。"""
        for i in range(config.NETWORK_RETRY + 1):
            self._acquire(kind)
            t = str(int(time.time() * 1000))
            sign = goofish_sign.generate_sign(t, self._token(), data_str)
            params = {
                "jsv": "2.7.2", "appKey": config.APP_KEY, "t": t, "sign": sign,
                "v": url.rstrip("/").split("/")[-1], "type": "originaljson",
                "accountSite": "xianyu", "dataType": "json", "timeout": "20000",
                "api": api, "sessionOption": "AutoLoginOnly", "spm_cnt": spm_cnt,
            }
            try:
                resp = self.session.post(url, params=params,
                                         data={"data": data_str},
                                         headers=config.HTTP_HEADERS,
                                         timeout=config.REQUEST_TIMEOUT)
                return resp, None
            except Exception:   # requests.RequestException 与 curl_cffi.RequestsError 一起兜住
                if i >= config.NETWORK_RETRY:
                    return None, "NETWORK"
                # 重试间隔由闸门分档节流保证（远大于旧 NETWORK_RETRY_WAIT）
        return None, "NETWORK"

    def _token(self) -> str:
        """从 session cookie 里取 _m_h5_tk 下划线前段（匿名首跑为空串，属正常）"""
        try:
            tk = self.session.cookies.get("_m_h5_tk") or ""
        except Exception:
            tk = ""
        if not tk:
            for c in self.session.cookies:
                if getattr(c, "name", "") == "_m_h5_tk":
                    tk = c.value
                    break
        return tk.split("_")[0]

    def save_cookies(self, cookie_path: Path) -> None:
        """把 session 里最新的 cookies 写回文件（匿名时是 _m_h5_tk 系列，同样值得续用）"""
        cookie_path.parent.mkdir(parents=True, exist_ok=True)
        parts = []
        for c in self.session.cookies:
            if hasattr(c, "name"):                      # requests.Cookie
                parts.append(f"{c.name}={c.value}")
            else:                                       # curl_cffi 迭代产出 cookie 名
                parts.append(f"{c}={self.session.cookies.get(c)}")
        cookie_path.write_text("; ".join(parts), encoding="utf-8")


class MockFetcher(BaseFetcher):
    """离线回归：读 sample_search.json 走解析全链路，不出网。page>=2 返回 EMPTY。"""
    rate_limited = False   # 离线回归不空等限流延时（否则 45 词要空等十几分钟）

    def __init__(self, sample_path: Path):
        self._body = json.loads(sample_path.read_text(encoding="utf-8"))

    def search(self, keyword: str, page: int,
               sort_field: str = "", sort_value: str = "") -> FetchResult:
        self._acquire("search")
        if page > 1:
            return FetchResult(True, items=[], error="EMPTY")
        parsed = parser_mod.parse_search_response(self._body)
        return FetchResult(True, items=parsed.items)

    def get_want(self, item_id: str) -> int | None:
        self._acquire("detail")
        return 100   # 固定值：回归只验证链路，不验证数值

    def suggest(self, keyword: str) -> list[str]:
        self._acquire("suggest")
        return ["剪辑教程合集", "剪辑素材包"]   # 固定联想词：离线走通源②链路


if __name__ == "__main__":
    # 单词单页连通性测试：python fetcher.py 考研资料
    kw = sys.argv[1] if len(sys.argv) > 1 else "考研资料"
    f = HttpFetcher(config.COOKIE_PATH)
    r = f.search(kw, 1)
    print(f"ok={r.ok} error={r.error} items={len(r.items)}")
    for it in r.items[:5]:
        print(f"  {it.title[:30]!r} price={it.price} want={it.want_count} nick={it.seller_nick}")
