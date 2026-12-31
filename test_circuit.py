# -*- coding: utf-8 -*-
"""风控熔断补强离线测试（2026-12-31）：冷却锁 / 连续失败熔断 / 熔断跳联想 /
未采词与真零在售区分。全程不出网，临时库。"""
import datetime as dt
import tempfile
from pathlib import Path
from types import SimpleNamespace

import config
import crawler
import db
import main as main_mod
import metrics
import snowball
from fetcher import BaseFetcher, FetchResult

TODAY = dt.date.today().isoformat()


def fresh_conn():
    tmp = Path(tempfile.mkdtemp()) / "t.db"
    conn = db.get_conn(tmp)
    db.init_db(conn)
    return conn


def add_run(conn, status, finished_at):
    conn.execute(
        "INSERT INTO crawl_runs(run_date, started_at, finished_at, status) "
        "VALUES(?,?,?,?)", (TODAY, finished_at, finished_at, status))
    conn.commit()


def test_cooldown():
    conn = fresh_conn()
    assert main_mod.check_cooldown(conn)[0] is False          # 无记录不锁
    now = dt.datetime.now()
    add_run(conn, "captcha", (now - dt.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
    blocked, remain, _ = main_mod.check_cooldown(conn, now=now)
    assert blocked and 22.9 < remain < 23.1, (blocked, remain)  # 24h 冷却，1h 前熔断剩约 23h
    conn2 = fresh_conn()
    add_run(conn2, "captcha", (now - dt.timedelta(hours=7)).strftime("%Y-%m-%d %H:%M:%S"))
    assert main_mod.check_cooldown(conn2, now=now)[0] is True   # 7h 仍在 24h 冷却内
    conn2b = fresh_conn()
    add_run(conn2b, "captcha", (now - dt.timedelta(hours=25)).strftime("%Y-%m-%d %H:%M:%S"))
    assert main_mod.check_cooldown(conn2b, now=now)[0] is False  # 超 24h 解锁
    assert main_mod.probe_required(conn2b) is True               # 解锁后须探针
    conn3 = fresh_conn()
    add_run(conn3, "success", now.strftime("%Y-%m-%d %H:%M:%S"))
    assert main_mod.check_cooldown(conn3, now=now)[0] is False  # 非熔断不锁
    print("cooldown OK")


class FakeFetcher(BaseFetcher):
    rate_limited = False

    def __init__(self, search_ok=True, want=None, n_items=3):
        self.search_ok, self.want, self.n_items = search_ok, want, n_items
        self.search_calls = self.want_calls = self.suggest_calls = 0

    def search(self, keyword, page):
        self.search_calls += 1
        if not self.search_ok:
            return FetchResult(False, error="API_FAIL")
        if page > 1:
            return FetchResult(True, items=[], error="EMPTY")
        items = [SimpleNamespace(item_id=f"{keyword}-{i}", title=f"{keyword} 教程",
                                 price=9.9, want_count=0, seller_nick="s",
                                 area="", publish_time="", pic_url="")
                 for i in range(self.n_items)]
        return FetchResult(True, items=items)

    def get_want(self, item_id):
        self.want_calls += 1
        return self.want

    def suggest(self, keyword):
        self.suggest_calls += 1
        return ["联想词"]


def seed_words(conn, words):
    db.sync_keywords(conn, words)
    return db.get_crawl_words(conn)


def test_search_streak():
    conn = fresh_conn()
    kws = seed_words(conn, [f"词{i}" for i in range(8)])
    f = FakeFetcher(search_ok=False)
    s = crawler.crawl_all(conn, f, kws, TODAY)
    assert s.captcha, s
    assert f.search_calls == config.SEARCH_FAIL_STREAK_LIMIT, f.search_calls
    assert any("搜索接口连续失败" in e for e in s.errors), s.errors
    print("search streak OK")


def test_detail_streak():
    conn = fresh_conn()
    kws = seed_words(conn, [f"词{i}" for i in range(4)])
    f = FakeFetcher(search_ok=True, want=None, n_items=30)
    s = crawler.crawl_all(conn, f, kws, TODAY)
    assert s.captcha, s
    assert f.want_calls == config.DETAIL_FAIL_STREAK_LIMIT, f.want_calls
    assert any("详情接口连续失败" in e for e in s.errors), s.errors
    # 熔断词数据已保住（attempt=partial，快照在库）
    attempts = db.get_attempt_statuses(conn, TODAY)
    assert "partial" in attempts.values(), attempts
    print("detail streak OK")


def test_streak_reset():
    conn = fresh_conn()
    kws = seed_words(conn, ["甲", "乙"])
    f = FakeFetcher(search_ok=True, want=5, n_items=3)
    s = crawler.crawl_all(conn, f, kws, TODAY)
    assert not s.captcha and s.keywords_ok == 2, s
    assert s.detail_fail_streak == 0 and s.search_fail_streak == 0
    print("streak reset OK")


def test_skip_suggest():
    conn = fresh_conn()
    seed_words(conn, ["剪辑教程"])
    f = FakeFetcher()
    sb = snowball.run(conn, f, TODAY, out_dir=Path(tempfile.mkdtemp()),
                      skip_suggest=True)
    assert f.suggest_calls == 0, f.suggest_calls
    assert "熔断日联想源跳过" in sb.suggest_error, sb.suggest_error
    print("skip suggest OK")


def test_uncrawled_vs_zero():
    conn = fresh_conn()
    kws = seed_words(conn, ["真零词", "未采词", "有货词"])
    # 真零词：采过且空结果；有货词：有快照；未采词：无尝试无快照
    db.mark_attempt(conn, TODAY, kws["真零词"], "ok")
    item = SimpleNamespace(item_id="x1", title="有货词 教程", price=9.9,
                           want_count=7, seller_nick="s", area="",
                           publish_time="", pic_url="")
    db.replace_snapshots(conn, TODAY, kws["有货词"], [item])
    db.mark_attempt(conn, TODAY, kws["有货词"], "ok")
    metrics.build_daily_stats(conn, TODAY)
    scored, zeros, meta = metrics.compute_scores(conn, TODAY)
    assert [r["keyword"] for r in zeros] == ["真零词"], zeros
    assert [r["keyword"] for r in meta["uncrawled"]] == ["未采词"], meta["uncrawled"]
    out = Path(tempfile.mkdtemp())
    metrics.write_outputs(conn, scored, zeros, meta, TODAY, out,
                          run_status="captcha", kw_ok=2, kw_total=3)
    report = (out / f"report_{TODAY}.md").read_text(encoding="utf-8")
    assert "零在售词**（已采确认）" in report and "- 真零词: 0 在售" in report
    assert "未采词**（1 个" in report and "- 未采词: 未采" in report
    print("uncrawled vs zero OK")


if __name__ == "__main__":
    test_cooldown()
    test_search_streak()
    test_detail_streak()
    test_streak_reset()
    test_skip_suggest()
    test_uncrawled_vs_zero()
    print("ALL CIRCUIT TESTS OK")
