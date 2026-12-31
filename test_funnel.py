# -*- coding: utf-8 -*-
"""漏斗模式离线测试（2026-12-31）：广扫/深挖分流、预算、探针隔离、熔断停广扫。
全程不出网，临时库。"""
import datetime as dt
import tempfile
from pathlib import Path
from types import SimpleNamespace

import config
import db
import funnel
import metrics
from fetcher import BaseFetcher, CaptchaError, FetchResult
from parser import ItemRecord

TODAY = dt.date.today().isoformat()


def fresh_conn():
    conn = db.get_conn(Path(tempfile.mkdtemp()) / "t.db")
    db.init_db(conn)
    return conn


def make_items(word, n, price=9.0, seller_prefix="s"):
    return [ItemRecord(item_id=f"{word}-{i}", title=f"{word} 资料合集 {i}",
                       price=price, want_count=0, area=None,
                       seller_nick=f"{seller_prefix}{i % 5}",
                       publish_time=None, pic_url=None) for i in range(n)]


class FakeFetcher(BaseFetcher):
    rate_limited = False

    def __init__(self, captcha_at=None):
        self.captcha_at = captcha_at      # 第几次 search 抛熔断
        self.search_calls = []            # [(word,page)]
        self.want_calls = 0
        self.suggest_calls = 0

    def search(self, keyword, page, sort_field="", sort_value=""):
        self.search_calls.append((keyword, page))
        if self.captcha_at and len(self.search_calls) >= self.captcha_at:
            raise CaptchaError("fake captcha")
        return FetchResult(True, items=make_items(keyword, 30))

    def get_want(self, item_id):
        self.want_calls += 1
        return 100

    def suggest(self, keyword):
        self.suggest_calls += 1
        return [f"{keyword}合集", "全新品类词"]


def seed_pool(conn, n_seed=3, n_probe=4):
    db.sync_keywords(conn, [f"种子{i}" for i in range(n_seed)])
    db.sync_probe_keywords(conn, [f"探针{i}" for i in range(n_probe)])


def test_probe_isolation():
    conn = fresh_conn()
    seed_pool(conn)
    normal = db.get_crawl_words(conn)
    assert len(normal) == 3 and not any(w.startswith("探针") for w in normal), normal
    funnel_words = db.get_funnel_words(conn)
    assert len(funnel_words) == 7, funnel_words
    # 探针词与种子重名不降级
    db.sync_probe_keywords(conn, ["种子0", "探针9"])
    row = conn.execute("SELECT state,source FROM keywords WHERE keyword='种子0'").fetchone()
    assert (row["state"], row["source"]) == ("active", "seed"), tuple(row)
    # 探针文件删词退役
    db.sync_probe_keywords(conn, ["探针9"])
    assert "探针0" not in db.get_funnel_words(conn)
    print("probe isolation OK")


def test_budget():
    # 2027-01-01：实际顶 = 漏斗600/单轮150 取小 = 150，分片轮采
    assert funnel.effective_budget() == 150
    assert funnel.effective_budget(50) == 50       # 单日剩余更小取小
    shard, deep, est = funnel.plan_funnel(203)
    assert (shard, deep) == (45, 6) and est == 144, (shard, deep, est)
    assert funnel.plan_funnel(83)[:2] == (45, 6)   # 83 词两轮覆盖
    assert funnel.plan_funnel(7)[:2] == (7, 7)     # 小词池全扫全深挖
    assert funnel.plan_funnel(203, budget=10)[2] <= 10  # 恢复阶梯小预算不超顶
    # 游标轮换：从上轮最后词之后开始
    words = {f"词{i}": i for i in range(5)}
    assert list(funnel.rotate_from_cursor(words, "词2")) == ["词3", "词4", "词0", "词1", "词2"]
    assert list(funnel.rotate_from_cursor(words, None)) == list(words)
    print("budget OK")


def test_funnel_flow():
    conn = fresh_conn()
    seed_pool(conn, n_seed=3, n_probe=4)          # 7 词
    words = db.get_funnel_words(conn)
    f = FakeFetcher()
    s = funnel.crawl_funnel(conn, f, words, TODAY, out_dir=Path(tempfile.mkdtemp()))
    assert not s.captcha
    assert s.broad_ok == 7
    # 广扫：每词搜索1页+联想；深挖 min(30,7)=7 词补第2页+8详情
    page1 = [c for c in f.search_calls if c[1] == 1]
    page2 = [c for c in f.search_calls if c[1] == 2]
    assert len(page1) == 7 and len(page2) == 7, f.search_calls
    assert f.suggest_calls == 7
    assert f.want_calls == 7 * config.DETAIL_SAMPLE_SIZE
    assert len(s.deep_words) == 7
    # 联想候选：全新品类词进候选，词池已有词不进
    cand_words = [w for w, _ in s.suggest_candidates]
    assert "全新品类词" in cand_words
    # 快照：深挖词 want 已采样，广扫-only 概念验证（本例全深挖，查采样数）
    metrics.build_daily_stats(conn, TODAY, words=words)
    rows = db.get_stats_rows(conn, TODAY)
    assert len(rows) == 7
    assert all(r["want_sampled_n"] == config.DETAIL_SAMPLE_SIZE for r in rows)
    print("funnel flow OK")


def test_broad_captcha_stops():
    conn = fresh_conn()
    seed_pool(conn, n_seed=3, n_probe=4)
    words = db.get_funnel_words(conn)
    f = FakeFetcher(captcha_at=3)                 # 广扫第3词熔断
    s = funnel.crawl_funnel(conn, f, words, TODAY)
    assert s.captcha and s.deep_words == []
    assert f.want_calls == 0                      # 零详情，不进深挖
    assert all(p == 1 for _, p in f.search_calls)  # 无第2页请求
    print("broad captcha OK")


def test_fresh_and_seller():
    recs = [SimpleNamespace(publish_time="2026-12-30", seller_nick="a"),
            SimpleNamespace(publish_time="3天前", seller_nick="a"),
            SimpleNamespace(publish_time="2026-01-01", seller_nick="b"),
            SimpleNamespace(publish_time=None, seller_nick="c")]
    assert funnel.fresh_rate(recs, "2026-12-31") == round(2 / 3, 4)
    assert funnel.seller_top_share(recs) == 0.5
    assert funnel.fresh_rate([SimpleNamespace(publish_time=None)], TODAY) is None
    assert funnel.parse_publish_age_days("刚刚", TODAY) == 0.0
    assert funnel.parse_publish_age_days("garbage", TODAY) is None
    print("fresh/seller OK")


if __name__ == "__main__":
    test_probe_isolation()
    test_budget()
    test_funnel_flow()
    test_broad_captcha_stops()
    test_fresh_and_seller()
    print("ALL FUNNEL TESTS OK")
