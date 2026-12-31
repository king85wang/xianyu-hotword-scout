# -*- coding: utf-8 -*-
"""风控第5/7条离线测试（2027-01-01）：错误四分法信号/动作 + 指纹版本一致。
全程不出网：HttpFetcher 用假 session 喂预置响应，计数实际请求次数。"""
import json
import re
import tempfile
from pathlib import Path

import config
import crawler
import db
from fetcher import (BaseFetcher, CaptchaError, HttpFetcher, SessionExpiredError,
                     classify_response)


def test_classify_table():
    cases = [
        # 风控
        ("FAIL_SYS_USER_VALIDATE::哎哟喂,被挤爆啦,请稍后重试", "", 200, "captcha"),
        ("FAIL_SYS_ILLEGAL_ACCESS::RGV587_ERROR::SM", "", 200, "captcha"),
        ("", "<html>punish x5secdata captcha</html>", 403, "captcha"),
        ("", "账号存在风险，请完成验证", 200, "captcha"),
        # token（官方拼写 EXOIRED + 正确拼写 + EMPTY）
        ("FAIL_SYS_TOKEN_EXOIRED::令牌过期", "", 200, "token"),
        ("FAIL_SYS_TOKEN_EXPIRED::令牌过期", "", 200, "token"),
        ("FAIL_SYS_TOKEN_EMPTY::令牌为空", "", 200, "token"),
        # session（含保守归类 ILLEGAL_ACCESS / NOT_LOGIN）
        ("FAIL_SYS_SESSION_EXPIRED::会话过期", "", 200, "session"),
        ("FAIL_SYS_USER_NOT_LOGIN::请先登录", "", 200, "session"),
        ("FAIL_SYS_ILLEGAL_ACCESS::非法访问", "", 200, "session"),
        ("", "<html>登录已过期，请重新登录</html>", 200, "session"),
        ("", "", 401, "session"),
        # success / business
        ("SUCCESS::调用成功", "", 200, "success"),
        ("FAIL_BIZ_ITEM_NOT_FOUND::商品不存在", "", 200, "business"),
        ("FAIL_SYS_SERVICE_TIMEOUT::超时", "", 500, "business"),
        ("", "<html>502 Bad Gateway</html>", 502, "business"),
    ]
    for ret, raw, status, want in cases:
        got = classify_response(ret, raw, status)
        assert got == want, (ret, raw, status, got, want)
    print("classify table OK")


class FakeResp:
    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code
        self.text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)

    def json(self):
        if isinstance(self._body, str):
            raise ValueError("not json")
        return self._body


class FakeCookies:
    def get(self, k):
        return "tok123_999"

    def __iter__(self):
        return iter([])


class FakeSession:
    def __init__(self, queue):
        self.queue = list(queue)
        self.calls = 0
        self.cookies = FakeCookies()
        self.headers = {}

    def post(self, url, params=None, data=None, headers=None, timeout=None):
        self.calls += 1
        return self.queue.pop(0)


def make_fetcher(queue):
    f = HttpFetcher.__new__(HttpFetcher)
    f.gate = None                      # 离线不计数不限流
    f.session = FakeSession(queue)
    return f


def ret_body(ret, data=None):
    return {"ret": [ret], "data": data or {}}


def test_token_retry_once():
    # token 过期 -> 重签重试 1 次 -> 成功（EMPTY）
    f = make_fetcher([FakeResp(ret_body("FAIL_SYS_TOKEN_EXOIRED::过期")),
                      FakeResp(ret_body("SUCCESS::调用成功", {"resultList": []}))])
    r = f.search("剪辑教程", 1)
    assert r.ok and r.error == "EMPTY" and r.category == "success", r
    assert f.session.calls == 2, f.session.calls
    # token 连过期两次 -> TOKEN_FAILED，不第三次
    f = make_fetcher([FakeResp(ret_body("FAIL_SYS_TOKEN_EMPTY::空")),
                      FakeResp(ret_body("FAIL_SYS_TOKEN_EMPTY::空"))])
    r = f.search("剪辑教程", 1)
    assert not r.ok and r.error == "TOKEN_FAILED" and r.category == "token", r
    assert f.session.calls == 2, f.session.calls
    print("token retry once OK")


def test_session_zero_retry_all_apis():
    for call in (lambda f: f.search("词", 1),
                 lambda f: f.get_want("123"),
                 lambda f: f.suggest("词")):
        f = make_fetcher([FakeResp(ret_body("FAIL_SYS_SESSION_EXPIRED::会话过期"))])
        try:
            call(f)
            raise AssertionError("session 未抛 SessionExpiredError")
        except SessionExpiredError:
            pass
        assert f.session.calls == 1, f.session.calls   # 零重试
    print("session zero-retry OK")


def test_captcha_and_business():
    f = make_fetcher([FakeResp(ret_body("FAIL_SYS_USER_VALIDATE::RGV587_ERROR::SM"))])
    try:
        f.suggest("词")
        raise AssertionError("captcha 未抛")
    except CaptchaError:
        pass
    assert f.session.calls == 1
    # 业务失败：search 返回 category=business（crawler 计连败），详情/联想降级
    f = make_fetcher([FakeResp(ret_body("FAIL_BIZ_X::业务错"))])
    r = f.search("词", 1)
    assert not r.ok and r.category == "business", r
    f = make_fetcher([FakeResp(ret_body("FAIL_BIZ_X::业务错"))])
    assert f.get_want("1") is None and f.session.calls == 1
    f = make_fetcher([FakeResp("<html>punish</html>", 403)])
    try:
        f.search("词", 1)
        raise AssertionError("非JSON风控未抛")
    except CaptchaError:
        pass
    print("captcha/business OK")


class SessionFetcher(BaseFetcher):
    rate_limited = False

    def search(self, keyword, page, sort_field="", sort_value=""):
        raise SessionExpiredError("登录失效: FAIL_SYS_SESSION_EXPIRED")

    def get_want(self, item_id):
        raise SessionExpiredError("登录失效")


def test_session_stop_round_no_cooldown():
    conn = db.get_conn(Path(tempfile.mkdtemp()) / "t.db")
    db.init_db(conn)
    db.sync_keywords(conn, ["词A", "词B"])
    s = crawler.crawl_all(conn, SessionFetcher(), db.get_crawl_words(conn),
                          "2027-01-01")
    assert s.session_expired and not s.captcha, s
    assert any("cookie" in e for e in s.errors), s.errors
    # 不进风控冷却：guard_state 无 circuit/probe 标记
    assert db.get_guard(conn, "circuit_open_until") is None
    assert db.get_guard(conn, "consecutive_captcha") is None
    print("session stop-round no-cooldown OK")


def test_fingerprint_consistency():
    v = config.FINGERPRINT_CHROME_VERSION
    ua_v = int(re.search(r"Chrome/(\d+)\.", config.HTTP_HEADERS["User-Agent"]).group(1))
    sec_vs = [int(x) for x in re.findall(r'v="(\d+)"', config.HTTP_HEADERS["Sec-Ch-Ua"])
              if x != "8"]                     # Not/A)Brand 固定 8
    assert ua_v == v, (ua_v, v)
    assert sec_vs and all(x == v for x in sec_vs), sec_vs
    assert config.IMPERSONATE == f"chrome{v}", config.IMPERSONATE
    try:
        from curl_cffi.requests import BrowserType
        assert config.IMPERSONATE in [b.value for b in BrowserType], \
            "impersonate 目标不在 curl_cffi 枚举内"
    except ImportError:
        pass                                   # 未装库回退 requests，不强断言
    print(f"fingerprint consistency OK (chrome{v})")


if __name__ == "__main__":
    test_classify_table()
    test_token_retry_once()
    test_session_zero_retry_all_apis()
    test_captcha_and_business()
    test_session_stop_round_no_cooldown()
    test_fingerprint_consistency()
    print("ALL CLASSIFY/FINGERPRINT TESTS OK")
