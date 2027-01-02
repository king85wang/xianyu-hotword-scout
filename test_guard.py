# -*- coding: utf-8 -*-
"""风控四条离线测试（2027-01-01）：预算硬顶优雅收工 / 冷却24h落盘递增 /
探针恢复阶梯 / 传输层节流分档（假时钟）/ 详情缓存命中零请求。全程不出网。"""
import datetime as dt
import tempfile
from pathlib import Path
from types import SimpleNamespace

import config
import crawler
import db
import funnel
import main as main_mod
from fetcher import BaseFetcher, CaptchaError, FetchResult
from guard import BudgetExceeded, RequestGate

TODAY = dt.date.today().isoformat()


def fresh_conn():
    conn = db.get_conn(Path(tempfile.mkdtemp()) / "t.db")
    db.init_db(conn)
    return conn


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def clock(self):
        return self.t

    def sleep(self, sec):
        self.sleeps.append(sec)
        self.t += sec


class FixedRng:
    """uniform 返回区间中点，节流断言确定化。"""
    def uniform(self, lo, hi):
        return (lo + hi) / 2


def test_throttle_tiers():
    fc = FakeClock()
    gate = RequestGate(run_cap=100, day_cap=100, clock=fc.clock,
                       sleep=fc.sleep, rng=FixedRng())
    gate.acquire("search")          # 首个不等待
    assert fc.sleeps == []
    fc.t += 5                       # 请求耗时 5s，start-to-start 应补 67.5-5（搜索档60-75中点）
    gate.acquire("search")
    assert abs(fc.sleeps[-1] - 62.5) < 1e-9, fc.sleeps
    gate.acquire("detail")          # 详情同档 67.5s
    assert abs(fc.sleeps[-1] - 67.5) < 1e-9, fc.sleeps
    gate.acquire("suggest")         # 联想同搜索档 67.5s
    assert abs(fc.sleeps[-1] - 67.5) < 1e-9, fc.sleeps
    assert gate.by_kind == {"search": 2, "detail": 1, "suggest": 1}
    print("throttle tiers OK")


def test_budget_caps():
    gate = RequestGate(run_cap=3, day_cap=100, throttle=False)
    for _ in range(3):
        gate.acquire("search")
    try:
        gate.acquire("search")
        raise AssertionError("单轮顶未拦截")
    except BudgetExceeded:
        pass
    gate2 = RequestGate(run_cap=100, day_cap=10, day_used=9, throttle=False)
    gate2.acquire("detail")
    assert gate2.used_day == 10 and gate2.remaining == 0
    try:
        gate2.acquire("detail")
        raise AssertionError("单日顶未拦截")
    except BudgetExceeded:
        pass
    print("budget caps OK")


class CountingFetcher(BaseFetcher):
    rate_limited = False

    def __init__(self, gate=None, n_items=3):
        self.gate = gate
        self.n_items = n_items
        self.search_calls = self.want_calls = self.suggest_calls = 0

    def search(self, keyword, page, sort_field="", sort_value=""):
        self._acquire("search")
        self.search_calls += 1
        if page > 1:
            return FetchResult(True, items=[], error="EMPTY")
        items = [SimpleNamespace(item_id=f"{keyword}-{i}", title=f"{keyword} 教程",
                                 price=9.9, want_count=0, seller_nick="s",
                                 area="", publish_time="", pic_url="")
                 for i in range(self.n_items)]
        return FetchResult(True, items=items)

    def get_want(self, item_id):
        self._acquire("detail")
        self.want_calls += 1
        return 42

    def suggest(self, keyword):
        self._acquire("suggest")
        self.suggest_calls += 1
        return ["联想词"]


def test_budget_graceful_stop():
    conn = fresh_conn()
    db.sync_keywords(conn, [f"词{i}" for i in range(10)])
    kws = db.get_crawl_words(conn)
    gate = RequestGate(run_cap=12, day_cap=100, throttle=False)
    f = CountingFetcher(gate=gate)
    s = crawler.crawl_all(conn, f, kws, TODAY)
    assert s.budget_exhausted and not s.captcha, s
    assert gate.used_run == 12, gate.used_run          # 一请求不超顶
    assert s.keywords_ok >= 1                          # 已采保住
    assert any("预算收工" in e for e in s.errors)
    # 未采词无 attempt（报告标未采，不误标零在售）
    attempts = db.get_attempt_statuses(conn, TODAY)
    assert len(attempts) < 10
    print("budget graceful stop OK")


def test_cooldown_persist_escalate():
    conn = fresh_conn()
    now = dt.datetime(2027, 1, 1, 0, 27, 0)
    hours, until = main_mod.record_captcha(conn, now=now)
    assert hours == 24 and until == "2027-01-02 00:27:00", (hours, until)
    blocked, remain, _ = main_mod.check_cooldown(
        conn, now=now + dt.timedelta(hours=23))
    assert blocked and 0.9 < remain < 1.1
    assert main_mod.check_cooldown(conn, now=now + dt.timedelta(hours=25))[0] is False
    assert main_mod.probe_required(conn) is True
    # 探针再熔断 -> 48h；再熔断 -> 72h 封顶
    hours, _ = main_mod.record_captcha(conn, now=now + dt.timedelta(hours=25))
    assert hours == 48, hours
    hours, _ = main_mod.record_captcha(conn, now=now + dt.timedelta(hours=80))
    assert hours == 72, hours
    hours, _ = main_mod.record_captcha(conn, now=now + dt.timedelta(hours=200))
    assert hours == 72, hours                          # 封顶不涨
    print("cooldown persist/escalate OK")


def test_recovery_ladder():
    conn = fresh_conn()
    assert main_mod.effective_day_cap(conn) == config.REQUEST_BUDGET_PER_DAY
    today = dt.date(2027, 1, 2)
    db.set_guard(conn, "recovery_start", today.isoformat())
    assert main_mod.effective_day_cap(conn, today) == 10
    assert main_mod.effective_day_cap(conn, today + dt.timedelta(days=1)) == 25
    assert main_mod.effective_day_cap(conn, today + dt.timedelta(days=2)) == 50
    assert main_mod.effective_day_cap(conn, today + dt.timedelta(days=3)) == 300
    assert db.get_guard(conn, "recovery_start") is None  # 期满清状态
    print("recovery ladder OK")


def test_detail_cache():
    conn = fresh_conn()
    db.sync_keywords(conn, ["甲词"])
    kws = db.get_crawl_words(conn)
    f = CountingFetcher(n_items=3)
    s1 = crawler.crawl_all(conn, f, kws, TODAY)
    assert f.want_calls == 3 and s1.detail_cache_misses == 3
    # 次日同商品：缓存命中零详情请求，want 用缓存值
    f2 = CountingFetcher(n_items=3)
    tomorrow = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    s2 = crawler.crawl_all(conn, f2, kws, tomorrow)
    assert f2.want_calls == 0 and s2.detail_cache_hits == 3, (f2.want_calls, s2)
    rows = db.get_snapshot_rows(conn, tomorrow, kws["甲词"])
    assert all(r["want_count"] == 42 for r in rows)
    # 超缓存期（第4天，近3天窗口外）重新实拉
    f3 = CountingFetcher(n_items=3)
    day4 = (dt.date.today() + dt.timedelta(days=4)).isoformat()
    crawler.crawl_all(conn, f3, kws, day4)
    assert f3.want_calls == 3, f3.want_calls
    # 老快照回填：新库只有快照无缓存，init_db 后命中
    conn2 = fresh_conn()
    db.sync_keywords(conn2, ["乙词"])
    kw2 = db.get_crawl_words(conn2)
    item = SimpleNamespace(item_id="old1", title="乙词 教程", price=9.9,
                           want_count=77, seller_nick="s", area="",
                           publish_time="", pic_url="")
    db.replace_snapshots(conn2, TODAY, kw2["乙词"], [item])
    db.init_db(conn2)                                   # 触发回填
    assert db.get_detail_cache(conn2, "old1", TODAY, 3) == 77
    print("detail cache OK")


def test_funnel_shard_cursor():
    conn = fresh_conn()
    db.sync_keywords(conn, [f"种子{i}" for i in range(3)])
    db.sync_probe_keywords(conn, [f"探针{i}" for i in range(20)])
    words = db.get_funnel_words(conn)                   # 23 词
    gate = RequestGate(run_cap=20, day_cap=100, throttle=False)
    f = CountingFetcher(gate=gate, n_items=30)
    s = funnel.crawl_funnel(conn, f, words, TODAY, budget=20)
    assert gate.used_run <= 20, gate.used_run           # 分片不超顶
    assert s.broad_total < len(words)                   # 只扫一片
    cursor = db.get_guard(conn, "funnel_cursor")
    assert cursor is not None
    # 下一轮从游标后继续（词序轮换）
    ordered = funnel.rotate_from_cursor(words, cursor)
    assert next(iter(ordered)) != next(iter(words))
    print("funnel shard/cursor OK")


if __name__ == "__main__":
    test_throttle_tiers()
    test_budget_caps()
    test_budget_graceful_stop()
    test_cooldown_persist_escalate()
    test_recovery_ladder()
    test_detail_cache()
    test_funnel_shard_cursor()
    print("ALL GUARD TESTS OK")
