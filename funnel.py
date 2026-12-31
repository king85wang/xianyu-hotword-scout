# -*- coding: utf-8 -*-
"""漏斗式采集（2026-12-31）：广扫发现品类 + 深挖验证供需。

普通模式每词 10 请求（2 搜索+8 详情），78 词上限 780，详情占八成，
词池扩到 200 必撞风控。漏斗把请求花在刀刃上：
- 广扫：全词池（种子+trial+探针约200词）只调搜索第1页+联想，2 请求/词，
  零详情；用已有字段算广扫分（供给/价格/引流价/标题命中/新鲜度/卖家分散）。
- 深挖：广扫分前 N 词补第2页+详情采样8，完整增量指标照旧（metrics 层不动）。
- 预算：漏斗顶/单轮顶/单日顶取小（默认实际顶 150）。203 词广扫 406 超顶
  -> 分片轮采：每轮广扫约六成预算的词（约45词）+ 深挖约6词，游标
  （guard_state.funnel_cursor）落盘轮换，多轮覆盖全池，深挖只在本片内选。
- 熔断纪律与普通模式一致：广扫熔断整轮停（不进深挖），连败阈值同样生效，
  冷却锁在 main 层拦截（漏斗不绕过）。
联想新词落 runtime/funnel_suggest_candidates.txt 供人工/滚雪球复核，
不自动进 trial（每日准入上限仍由 snowball 管）。
"""
import collections
import datetime as dt
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

import config
import db
from crawler import CrawlSummary, _nap, get_want_cached
from guard import BudgetExceeded
from fetcher import BaseFetcher, CaptchaError, SessionExpiredError


@dataclass
class FunnelSummary(CrawlSummary):
    broad_total: int = 0
    broad_ok: int = 0
    deep_words: list = field(default_factory=list)       # 实际深挖词
    broad_ranking: list = field(default_factory=list)    # [(word, broad_score)]
    suggest_candidates: list = field(default_factory=list)  # [(word, 出现次数)]
    est_requests: int = 0


def estimate_requests(broad_n: int, deep_n: int) -> int:
    """预估总请求 = 广扫词数x2（搜索1页+联想）+ 深挖词数x(1页+详情采样)。"""
    return broad_n * 2 + deep_n * (1 + config.DETAIL_SAMPLE_SIZE)


def effective_budget(budget: int | None = None) -> int:
    """漏斗实际预算顶 = 漏斗顶/单轮顶/调用方传入（单日剩余等）取小。"""
    caps = [config.FUNNEL_REQUEST_BUDGET, config.REQUEST_BUDGET_PER_RUN]
    if budget is not None:
        caps.append(budget)
    return max(0, min(caps))


def plan_funnel(broad_n: int, budget: int | None = None) -> tuple[int, int, int]:
    """分片计划 -> (本轮广扫词数, 深挖词数, 预估请求)。

    全池广扫装得下（broad_n*2 <= 预算六成）就全扫、余量深挖；装不下时
    广扫占六成预算、深挖占四成（150 顶：广扫45词90请求+深挖6词54=144），
    靠游标轮换多轮覆盖全池。详情缓存命中时实际请求低于预估。"""
    budget = effective_budget(budget)
    per_deep = 1 + config.DETAIL_SAMPLE_SIZE
    broad_cap_words = max(1, int(budget * 0.6) // 2) if budget else 0
    shard_n = min(broad_n, broad_cap_words)
    deep_n = max(0, min(config.FUNNEL_DEEP_N, shard_n,
                        (budget - shard_n * 2) // per_deep))
    return shard_n, deep_n, estimate_requests(shard_n, deep_n)


def plan_deep_n(broad_n: int) -> int:
    """兼容旧接口：分片计划的深挖数。"""
    return plan_funnel(broad_n)[1]


def rotate_from_cursor(keywords: dict[str, int], cursor: str | None) -> dict[str, int]:
    """按游标（上轮最后广扫词）轮换词序：下一片从游标后一词开始，绕回开头。"""
    items = list(keywords.items())
    if not cursor:
        return dict(items)
    idx = [w for w, _ in items]
    if cursor not in idx:
        return dict(items)
    i = idx.index(cursor) + 1
    return dict(items[i:] + items[:i])


def parse_publish_age_days(raw, run_date: str) -> float | None:
    """publish_time -> 距 run_date 天数，解析不了返回 None（容错优先）。

    支持：epoch 秒/毫秒、ISO 日期时间、'YYYY-MM-DD'、'N分钟/小时/天前'、'刚刚'。
    注：2026-12-31 实测历史快照 publish_time 全 NULL（搜索接口未给此字段），
    新鲜度指标在字段恢复前恒为 None，代码先行、数据后到。
    """
    if raw is None or raw == "":
        return None
    base = dt.datetime.fromisoformat(run_date)
    if isinstance(raw, (int, float)) or (isinstance(raw, str) and raw.isdigit()):
        v = float(raw)
        if v > 1e12:
            v /= 1000
        try:
            return max((base - dt.datetime.fromtimestamp(v)).total_seconds() / 86400, 0.0)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(raw).strip()
    if s in ("刚刚", "刚才"):
        return 0.0
    m = re.match(r"(\d+(?:\.\d+)?)\s*(分钟|小时|天)前", s)
    if m:
        n = float(m.group(1))
        return {"分钟": n / 1440, "小时": n / 24, "天": n}[m.group(2)]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return max((base - dt.datetime.strptime(s, fmt)).total_seconds() / 86400, 0.0)
        except ValueError:
            continue
    return None


def fresh_rate(records, run_date: str) -> float | None:
    """7 天内发布占比（publish_time 可解析者中）；无可解析返回 None。"""
    ages = [a for a in (parse_publish_age_days(getattr(r, "publish_time", None), run_date)
                        for r in records) if a is not None]
    if not ages:
        return None
    return round(sum(1 for a in ages if a <= 7) / len(ages), 4)


def seller_top_share(records) -> float | None:
    """头部卖家商品占比；无卖家信息返回 None。"""
    nicks = [r.seller_nick for r in records if getattr(r, "seller_nick", None)]
    if not nicks or not records:
        return None
    return round(collections.Counter(nicks).most_common(1)[0][1] / len(records), 4)


def broad_score(word: str, records, run_date: str) -> float:
    """广扫分 0~1：供给规模/价格带/引流价/标题命中/新鲜度/卖家分散。

    无详情数据时的品类热度代理：供给满格（30条）说明有市场，价格中位高
    说明能卖上价，引流价占比低说明不是纯低价内卷，标题含词率高说明
    搜索意图匹配，新品占比高说明赛道在进人，卖家分散说明非头部垄断。
    """
    if not records:
        return 0.0
    n = len(records)
    supply = min(n, 30) / 30
    prices = sorted(r.price for r in records if r.price is not None and r.price > 1)
    price_med = prices[len(prices) // 2] if prices else 0
    price_s = min(math.log1p(price_med) / math.log1p(50), 1.0)
    all_prices = [r.price for r in records if r.price is not None]
    bait = 1 - len(prices) / len(all_prices) if all_prices else 0.5
    hit = sum(1 for r in records if word.lower() in (r.title or "").lower()) / n
    fresh = fresh_rate(records, run_date)
    fresh_s = fresh if fresh is not None else 0.5      # 字段缺失记中性，不奖不罚
    nicks = {r.seller_nick for r in records if r.seller_nick}
    diversity = len(nicks) / n if nicks else 0.5
    return round(0.25 * supply + 0.20 * price_s + 0.15 * (1 - bait)
                 + 0.15 * hit + 0.15 * fresh_s + 0.10 * diversity, 4)


def crawl_funnel(conn, fetcher: BaseFetcher, keywords: dict[str, int],
                 run_date: str, out_dir: Path | None = None,
                 budget: int | None = None) -> FunnelSummary:
    """漏斗采集（分片轮采）。广扫熔断整轮停；预算达顶优雅收工；
    深挖熔断/预算保住已深挖数据。游标落盘：下轮从本片之后继续。"""
    budget = effective_budget(budget)
    shard_n, deep_n, est = plan_funnel(len(keywords), budget)
    ordered = rotate_from_cursor(keywords, db.get_guard(conn, "funnel_cursor"))
    shard = dict(list(ordered.items())[:shard_n])
    s = FunnelSummary(keywords_total=len(keywords), broad_total=len(shard))
    s.est_requests = est
    print(f"[漏斗] 词池 {len(keywords)} 词，本轮分片广扫 {shard_n} 词 x2 + "
          f"深挖 {deep_n} 词 x{1 + config.DETAIL_SAMPLE_SIZE}，预估 {est} 请求"
          f"（实际预算顶 {budget} = 漏斗顶{config.FUNNEL_REQUEST_BUDGET}/"
          f"单轮顶{config.REQUEST_BUDGET_PER_RUN}/单日剩余 取小；"
          f"全池覆盖约需 {-(-len(keywords) // max(shard_n, 1))} 轮）")

    # ---------- 广扫（本片） ----------
    broad_records: dict[str, list] = {}
    suggest_counter: collections.Counter = collections.Counter()
    suggest_src: dict[str, set] = collections.defaultdict(set)
    last_done = None
    for word, kw_id in shard.items():
        try:
            records = _broad_one(conn, fetcher, word, kw_id, run_date, s)
            last_done = word
            try:
                for w in fetcher.suggest(word):
                    suggest_counter[w] += 1
                    suggest_src[w].add(word)
            except (CaptchaError, SessionExpiredError, BudgetExceeded):
                raise
            except Exception:
                pass                                    # 联想失败不毁广扫
        except CaptchaError as e:
            s.captcha = True
            s.errors.append(str(e))
            if last_done:
                db.set_guard(conn, "funnel_cursor", last_done)
            s.keywords_ok = s.broad_ok
            s.items_saved = sum(len(v) for v in broad_records.values())
            _finish_suggest(s, suggest_counter, suggest_src, keywords, out_dir)
            return s                                    # 广扫熔断：不进深挖
        except BudgetExceeded as e:
            s.budget_exhausted = True
            s.errors.append(f"[预算收工] {e}")
            if last_done:
                db.set_guard(conn, "funnel_cursor", last_done)
            s.keywords_ok = s.broad_ok
            s.items_saved = sum(len(v) for v in broad_records.values())
            _finish_suggest(s, suggest_counter, suggest_src, keywords, out_dir)
            return s                                    # 预算收工：不进深挖
        except SessionExpiredError as e:
            s.session_expired = True
            s.errors.append(f"[登录失效] {e}；cookie 已过期，需 Kun 刷新后重跑")
            if last_done:
                db.set_guard(conn, "funnel_cursor", last_done)
            s.keywords_ok = s.broad_ok
            s.items_saved = sum(len(v) for v in broad_records.values())
            _finish_suggest(s, suggest_counter, suggest_src, keywords, out_dir)
            return s                                    # 登录失效：不进深挖、不进冷却
        if records is None:
            s.keywords_failed += 1
        else:
            s.broad_ok += 1
            broad_records[word] = records
    if last_done:
        db.set_guard(conn, "funnel_cursor", last_done)
    s.keywords_ok = s.broad_ok
    s.items_saved = sum(len(v) for v in broad_records.values())
    _finish_suggest(s, suggest_counter, suggest_src, keywords, out_dir)

    ranking = sorted(((w, broad_score(w, recs, run_date))
                      for w, recs in broad_records.items() if recs),
                     key=lambda x: x[1], reverse=True)
    s.broad_ranking = ranking
    print("[漏斗] 本片广扫前10: " + "、".join(f"{w}({sc:.2f})" for w, sc in ranking[:10]))

    # ---------- 深挖（本片内选） ----------
    for word, _score in ranking[:deep_n]:
        kw_id = keywords[word]
        try:
            added = _deep_one(conn, fetcher, word, kw_id, run_date, s,
                              broad_records[word])
        except CaptchaError as e:
            s.captcha = True
            s.errors.append(str(e))
            break
        except BudgetExceeded as e:
            s.budget_exhausted = True
            s.errors.append(f"[预算收工] {e}")
            break
        except SessionExpiredError as e:
            s.session_expired = True
            s.errors.append(f"[登录失效] {e}；cookie 已过期，需 Kun 刷新后重跑")
            break
        s.deep_words.append(word)
        s.items_saved += added
    print(f"[漏斗] 深挖完成 {len(s.deep_words)}/{deep_n} 词")
    return s


def _broad_one(conn, fetcher, word, kw_id, run_date, s) -> list | None:
    """广扫一词：搜索第1页，want 全置 None（零详情），快照入库。失败返回 None。"""
    sort_kw = {}
    if config.LATEST_SORT_ENABLED:
        sort_kw = {"sort_field": config.LATEST_SORT_FIELD,
                   "sort_value": config.LATEST_SORT_VALUE}
    r = fetcher.search(word, 1, **sort_kw)
    if s.first_raw is None and r.raw:
        s.first_raw = r.raw
    if r.error == "EMPTY":
        s.search_fail_streak = 0
        db.replace_snapshots(conn, run_date, kw_id, [])
        db.mark_attempt(conn, run_date, kw_id, "ok")
        return []
    if not r.ok:
        s.errors.append(f"{word}: {r.error}")
        s.search_fail_streak += 1
        db.mark_attempt(conn, run_date, kw_id, "failed")
        if s.search_fail_streak >= config.SEARCH_FAIL_STREAK_LIMIT:
            raise CaptchaError(f"搜索接口连续失败 {s.search_fail_streak} 次"
                               f"（阈值 {config.SEARCH_FAIL_STREAK_LIMIT}），提前熔断")
        return None
    s.search_fail_streak = 0
    seen, records = set(), []
    for it in r.items:
        if it.item_id not in seen:
            seen.add(it.item_id)
            it.want_count = None        # 广扫零详情：搜索列表 want 是假值，置空防污染
            records.append(it)
    db.replace_snapshots(conn, run_date, kw_id, records)
    db.mark_attempt(conn, run_date, kw_id, "ok")
    return records


def _deep_one(conn, fetcher, word, kw_id, run_date, s, records) -> int:
    """深挖一词：补第2页合并 + 详情采样。返回新增入库条数（第2页新品）。

    熔断时先把已合并/已采样数据入库再抛，不丢整词。
    """
    seen = {r.item_id for r in records}
    added = 0
    pending_fuse = None
    try:
        r = fetcher.search(word, 2)
    except (BudgetExceeded, SessionExpiredError):
        db.replace_snapshots(conn, run_date, kw_id, records)
        db.mark_attempt(conn, run_date, kw_id, "partial")
        raise
    if r.ok and r.error != "EMPTY":
        s.search_fail_streak = 0
        for it in r.items:
            if it.item_id not in seen:
                seen.add(it.item_id)
                it.want_count = None
                records.append(it)
                added += 1
    elif not r.ok:
        s.errors.append(f"{word} 第2页: {r.error}")
        s.search_fail_streak += 1
        if s.search_fail_streak >= config.SEARCH_FAIL_STREAK_LIMIT:
            pending_fuse = (f"搜索接口连续失败 {s.search_fail_streak} 次"
                            f"（阈值 {config.SEARCH_FAIL_STREAK_LIMIT}），提前熔断")
    _nap(fetcher)
    if pending_fuse is None:
        for i, rec in enumerate(records[:config.DETAIL_SAMPLE_SIZE]):
            try:
                rec.want_count = get_want_cached(conn, fetcher, rec.item_id,
                                                 run_date, s)
            except (CaptchaError, SessionExpiredError, BudgetExceeded):
                db.replace_snapshots(conn, run_date, kw_id, records)
                db.mark_attempt(conn, run_date, kw_id, "partial")
                raise
            if rec.want_count is None:
                s.detail_fail_streak += 1
                if s.detail_fail_streak >= config.DETAIL_FAIL_STREAK_LIMIT:
                    pending_fuse = (f"详情接口连续失败 {s.detail_fail_streak} 次"
                                    f"（阈值 {config.DETAIL_FAIL_STREAK_LIMIT}），提前熔断")
                    break
            else:
                s.detail_fail_streak = 0
            if i + 1 < min(len(records), config.DETAIL_SAMPLE_SIZE):
                _nap(fetcher)
    db.replace_snapshots(conn, run_date, kw_id, records)
    db.mark_attempt(conn, run_date, kw_id, "partial" if pending_fuse else "ok")
    if pending_fuse is not None:
        raise CaptchaError(pending_fuse)
    return added


def _finish_suggest(s, counter, src, keywords, out_dir) -> None:
    """联想候选收尾：剔除词池已有/黑名单/泛词，落文件供复核（不自动进 trial）。"""
    pool = set(keywords)
    cands = [(w, c) for w, c in counter.most_common()
             if w not in pool and len(w) >= config.CAND_MIN_CHARS
             and not any(b in w.lower() for b in config.BLACKLIST)]
    s.suggest_candidates = cands
    if out_dir is not None and cands:
        out_dir.mkdir(parents=True, exist_ok=True)
        lines = [f"# 漏斗联想候选 {dt.date.today().isoformat()}（出现次数/来源词）"]
        lines += [f"{w}\t{c}\t{'、'.join(sorted(src[w])[:5])}" for w, c in cands]
        (out_dir / "funnel_suggest_candidates.txt").write_text(
            "\n".join(lines) + "\n", encoding="utf-8")
    if cands:
        print(f"[漏斗] 联想候选 {len(cands)} 个，前10: "
              + "、".join(w for w, _ in cands[:10]))
