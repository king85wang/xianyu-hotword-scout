# -*- coding: utf-8 -*-
"""采集主循环：关键词 x 页 -> 快照入库，过程计数汇总给 crawl_runs。"""
import random
import time
from dataclasses import dataclass, field

import config
import db
from fetcher import BaseFetcher, CaptchaError, SessionExpiredError
from guard import BudgetExceeded


@dataclass
class CrawlSummary:
    keywords_total: int = 0
    keywords_ok: int = 0
    keywords_failed: int = 0
    items_saved: int = 0
    errors: list = field(default_factory=list)   # 每条 "关键词: 错误"
    captcha: bool = False                        # True = 触发滑块/连续失败熔断
    session_expired: bool = False                # True = 登录失效停轮（等刷新 cookie，不进冷却）
    budget_exhausted: bool = False               # True = 请求预算达顶优雅收工（非错误）
    detail_cache_hits: int = 0                   # 详情缓存命中（零请求）
    detail_cache_misses: int = 0                 # 详情实拉次数
    detail_fail_streak: int = 0                  # 详情连续失败计数（跨词，成功清零）
    search_fail_streak: int = 0                  # 搜索连续失败计数（跨词，成功清零）
    first_raw: str | None = None                 # 第一次成功响应原文（供 sample 落盘）


def crawl_all(conn, fetcher: BaseFetcher, keywords: dict[str, int], run_date: str) -> CrawlSummary:
    """跑完全部关键词。返回汇总；命中滑块立即熔断返回（已采数据主流程照常聚合）。"""
    s = CrawlSummary(keywords_total=len(keywords))
    for word, kw_id in keywords.items():
        try:
            n = _crawl_keyword(conn, fetcher, word, kw_id, run_date, s)
        except CaptchaError as e:              # 滑块熔断：不重试不硬闯，保住已采数据当日到此为止
            s.captcha = True                   # （main 据此记 captcha 状态/退出码 2/落告警文件）
            s.errors.append(str(e))
            break
        except BudgetExceeded as e:            # 预算达顶：优雅收工，未采词报告标注未采
            s.budget_exhausted = True
            s.errors.append(f"[预算收工] {e}")
            break
        except SessionExpiredError as e:       # 登录失效：停整轮零重试，不进风控冷却
            s.session_expired = True
            s.errors.append(f"[登录失效] {e}；cookie 已过期，需 Kun 刷新后重跑")
            break
        if n is None:
            s.keywords_failed += 1
        else:
            s.keywords_ok += 1
            s.items_saved += n
        _nap(fetcher)                          # 词间限流
    return s


def _nap(fetcher: BaseFetcher) -> None:
    """旧词/页/详情间延时。2027-01-01 起节流统一在传输层闸门
    （guard.RequestGate 分档 start-to-start），此处保留空实现兼容调用点，
    避免与闸门叠加双倍等待。"""
    return None


def get_want_cached(conn, fetcher: BaseFetcher, item_id: str, run_date: str,
                    s: CrawlSummary) -> int | None:
    """详情想要数：近 DETAIL_CACHE_DAYS 天缓存命中零请求，未命中实拉并回填。

    CaptchaError/BudgetExceeded 自然上抛（熔断/预算收工由上层处理）。"""
    cached = db.get_detail_cache(conn, item_id, run_date, config.DETAIL_CACHE_DAYS)
    if cached is not None:
        s.detail_cache_hits += 1
        return cached
    s.detail_cache_misses += 1
    want = fetcher.get_want(item_id)
    if want is not None:
        db.put_detail_cache(conn, item_id, want, run_date)
    return want


def _crawl_keyword(conn, fetcher: BaseFetcher, word: str, kw_id: int,
                   run_date: str, s: CrawlSummary) -> int | None:
    """抓一个关键词的全部页。返回入库条数；整词失败返回 None（错误已记录进 s.errors）。

    CaptchaError 不在此捕获——让它冒到 crawl_all 触发当日熔断。
    """
    seen, records = set(), []
    pending_fuse = None                             # 连续失败熔断信息（保住本词数据后再抛）
    search_failed = False
    try:
        return _crawl_keyword_inner(conn, fetcher, word, kw_id, run_date, s,
                                    seen, records)
    except (BudgetExceeded, SessionExpiredError):
        # 预算达顶/登录失效在词中途：保住已采记录（未采样 want 置 None 防假值）再上抛
        for rec in records:
            if rec.want_count == 0:
                rec.want_count = None
        if records:
            db.replace_snapshots(conn, run_date, kw_id, records)
            db.mark_attempt(conn, run_date, kw_id, "partial")
            s.keywords_ok += 1
            s.items_saved += len(records)
        raise


def _crawl_keyword_inner(conn, fetcher, word, kw_id, run_date, s,
                         seen, records) -> int | None:
    pending_fuse = None
    search_failed = False
    for page in range(1, config.MAX_PAGES_PER_KEYWORD + 1):
        r = fetcher.search(word, page)
        if s.first_raw is None and r.raw:
            s.first_raw = r.raw
        if r.error == "EMPTY":
            s.search_fail_streak = 0
            break                                   # 翻到底，正常结束
        if not r.ok:
            search_failed = True
            s.errors.append(f"{word}: {r.error}")
            s.search_fail_streak += 1
            if s.search_fail_streak >= config.SEARCH_FAIL_STREAK_LIMIT:
                pending_fuse = (f"搜索接口连续失败 {s.search_fail_streak} 次"
                                f"（阈值 {config.SEARCH_FAIL_STREAK_LIMIT}），提前熔断")
            break                                   # 部分页成功也保住，整词失败下面判 records
        s.search_fail_streak = 0
        for it in r.items:
            if it.item_id not in seen:              # 页间去重
                seen.add(it.item_id)
                records.append(it)
        if page < config.MAX_PAGES_PER_KEYWORD:
            _nap(fetcher)                        # 页间限流

    # 抽样调详情接口补想要数（2026 搜索列表已不带 want，见 config.DETAIL_SAMPLE_SIZE）。
    # 赋值不设防：成功=真实值，失败=None——搜索列表残留的 wantNum 恒 0 是假值，
    # 绝不能留在均值里（混入会把 want_total 系统性压低约 N_sample/N_total 倍）。
    if pending_fuse is None:                        # 搜索已熔断就不再敲详情接口
        for i, rec in enumerate(records[:config.DETAIL_SAMPLE_SIZE]):
            rec.want_count = get_want_cached(conn, fetcher, rec.item_id, run_date, s)
            if rec.want_count is None:
                s.detail_fail_streak += 1
                if s.detail_fail_streak >= config.DETAIL_FAIL_STREAK_LIMIT:
                    pending_fuse = (f"详情接口连续失败 {s.detail_fail_streak} 次"
                                    f"（阈值 {config.DETAIL_FAIL_STREAK_LIMIT}），提前熔断")
                    break
            else:
                s.detail_fail_streak = 0
            if i + 1 < min(len(records), config.DETAIL_SAMPLE_SIZE):
                _nap(fetcher)                                # 详情间限流
    for rec in records[config.DETAIL_SAMPLE_SIZE:]:      # 详情未覆盖的记录同样置 None：
        rec.want_count = None                            # want_total 只由真实采样均值 x 在售数构成
    if pending_fuse is not None:                    # 熔断词未采详情的采样位也置 None 防假值
        for rec in records:
            if not hasattr(rec, "want_count"):
                rec.want_count = None

    if not records and search_failed:
        db.mark_attempt(conn, run_date, kw_id, "failed")
        if pending_fuse is not None:
            raise CaptchaError(pending_fuse)
        return None                                 # 一页都没成
    n = db.replace_snapshots(conn, run_date, kw_id, records)
    db.mark_attempt(conn, run_date, kw_id,
                    "partial" if (pending_fuse or search_failed) else "ok")
    if pending_fuse is not None:
        raise CaptchaError(pending_fuse)            # 数据已保住，再熔断收工
    return n
