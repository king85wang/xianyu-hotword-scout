# -*- coding: utf-8 -*-
"""指标层：当日快照 -> 日聚合（含增量） -> 跨关键词打分 -> 输出两个文件。

2026-12-31 增量改造口径：
- 存量想要改中位数（want_median），want_total = 中位数 x 样本在售数，仅作
  存量参考；旧均值外推被头部老链接严重拉偏（12-23 中位数21/均值315）。
- 增量指标以同词相邻两期快照为基：Δ想要/天（同商品两期都有想要数者）、
  新增样本数（新进搜索样本的 item_id，非全站新上架）、增量供需比、
  新品想要中位数、消失率。无基期时增量列为 None，综合分优雅降级。
- 样本在售上限 = MAX_PAGES_PER_KEYWORD*30（默认60），是截断样本不是全站供给。
- 价格带剔除 ≤1 元引流价后计算，剔除率单独报告。
- 竞争度 = (卖家集中度 + 重复标题率)/2，替代无意义的在售数归一化。
"""
import datetime as dt
import math
import re
import statistics
from pathlib import Path

import config
import db
import funnel as funnel_mod


def _median(vals):
    return float(statistics.median(vals)) if vals else None


# ---------- 聚合 ----------

def build_daily_stats(conn, run_date: str, words: dict | None = None) -> None:
    """当日快照聚合进 daily_keyword_stats。空结果词也记一行 0（正常业务态）。

    words=None 时只聚合普通采集集（active+trial，默认行为不变）；
    漏斗模式传全词池（含 probe），探针词才有日聚合行。
    """
    attempts = db.get_attempt_statuses(conn, run_date)
    for word, kw_id in (words or db.get_crawl_words(conn)).items():
        rows = db.get_snapshot_rows(conn, run_date, kw_id)
        all_prices = [r["price"] for r in rows if r["price"] is not None]
        prices = sorted(p for p in all_prices if p > 1)   # 剔除 ≤1 元引流价
        bait_rate = (1 - len(prices) / len(all_prices)) if all_prices else None
        nicks = {r["seller_nick"] for r in rows if r["seller_nick"]}
        item_count = len({r["item_id"] for r in rows})
        wants = [r["want_count"] for r in rows if r["want_count"] is not None]
        want_avg = (sum(wants) / len(wants)) if wants else None
        want_median = _median(wants)
        titles = [re.sub(r"\s+", "", (r["title"] or "").lower()) for r in rows]
        seller_conc = 1 - len(nicks) / item_count if item_count else 0.0
        dup_rate = 1 - len(set(titles)) / item_count if item_count else 0.0
        competition = round((seller_conc + dup_rate) / 2, 4) if item_count else None

        # ---- 增量（相邻两期同词快照）----
        prev_date = db.get_prev_snapshot_date(conn, kw_id, run_date)
        delta_per_day = new_items = inc_ratio = new_want_median = gone_rate = None
        if prev_date:
            prev_rows = db.get_snapshot_rows(conn, prev_date, kw_id)
            prev = {r["item_id"]: r["want_count"] for r in prev_rows}
            cur = {r["item_id"]: r["want_count"] for r in rows}
            days = max((dt.date.fromisoformat(run_date)
                        - dt.date.fromisoformat(prev_date)).days, 1)
            deltas = [cur[i] - prev[i] for i in cur.keys() & prev.keys()
                      if cur[i] is not None and prev[i] is not None]
            if deltas:
                delta_per_day = round(sum(deltas) / days, 3)
            new_ids = cur.keys() - prev.keys()
            new_items = len(new_ids)
            new_want_median = _median([cur[i] for i in new_ids
                                       if cur[i] is not None])
            gone_rate = round(len(prev.keys() - cur.keys()) / len(prev), 4) \
                if prev else None
            if delta_per_day is not None:
                inc_ratio = round(delta_per_day / max(new_items, 1), 4)

        stats = {
            "item_count": item_count,
            "want_total": round(want_median * item_count) if want_median else 0,
            "want_sampled_n": len(wants),
            "want_sampled_avg": want_avg,
            "want_median": want_median,
            "seller_count": len(nicks),
            "price_p25": _percentile(prices, 0.25),
            "price_p50": _percentile(prices, 0.50),
            "price_p75": _percentile(prices, 0.75),
            "price_bait_rate": round(bait_rate, 4) if bait_rate is not None else None,
            "delta_want_per_day": delta_per_day,
            "new_items": new_items,
            "inc_ratio": inc_ratio,
            "new_want_median": new_want_median,
            "gone_rate": gone_rate,
            "competition": competition,
            "prev_date": prev_date,
            # 真零在售 vs 未采：有快照或尝试记录 ok 才算采过；无记录的零行是熔断未采
            "crawl_status": attempts.get(kw_id) or ("ok" if item_count > 0
                                                   else "not_crawled"),
            # 已有字段指标（零额外请求）：供给新鲜度 + 头部卖家占比。
            # publish_time 历史全 NULL（接口未给），fresh_rate 恒 None 直到字段恢复。
            "fresh_rate": funnel_mod.fresh_rate(
                [type("R", (), {"publish_time": r["publish_time"]})() for r in rows],
                run_date),
            "seller_top_share": funnel_mod.seller_top_share(
                [type("R", (), {"seller_nick": r["seller_nick"]})() for r in rows]),
        }
        db.upsert_stats(conn, run_date, kw_id, stats)


def _signed_log(v):
    return math.copysign(math.log1p(abs(v)), v) if v is not None else None


# ---------- 打分 ----------

def compute_scores(conn, run_date: str) -> tuple[list[dict], list[dict], dict]:
    """跨关键词打分。有增量数据：增量供需0.35/Δ规模0.25/新品速度0.2/竞争0.2；
    无增量（首期/新词）：存量想要中位数 + 竞争度，按可用权重再归一化。"""
    stat_rows = [dict(r) for r in db.get_stats_rows(conn, run_date)]
    scored = [r for r in stat_rows if r["item_count"] > 0 and r.get("state") != "retired"]  # 退役词历史行不进榜
    zeros = [r for r in stat_rows if r["item_count"] == 0
             and r.get("state") != "retired" and r.get("crawl_status") == "ok"]
    uncrawled = [r for r in stat_rows if r["item_count"] == 0
                 and r.get("state") != "retired" and r.get("crawl_status") != "ok"]
    for r in scored:   # 老库行可能缺新列值，统一兜底
        for k in ("want_median", "price_bait_rate", "delta_want_per_day",
                  "new_items", "inc_ratio", "new_want_median", "gone_rate",
                  "competition", "prev_date", "fresh_rate", "seller_top_share"):
            r.setdefault(k, None)
        r["D"] = r["inc_ratio"] if r["inc_ratio"] is not None else \
            (r["want_median"] or 0)   # 兼容旧字段名：优先增量供需比

    inc_norm = _norm_map([(r["keyword_id"], _signed_log(r["inc_ratio"]))
                          for r in scored if r["inc_ratio"] is not None])
    dv_norm = _norm_map([(r["keyword_id"], _signed_log(r["delta_want_per_day"]))
                         for r in scored if r["delta_want_per_day"] is not None])
    nw_norm = _norm_map([(r["keyword_id"], math.log1p(r["new_want_median"]))
                         for r in scored if r["new_want_median"] is not None])
    stock_norm = _norm_map([(r["keyword_id"], math.log1p(r["want_median"] or 0))
                            for r in scored])
    c_norm = _norm_map([(r["keyword_id"], r["competition"] or 0) for r in scored])

    for r in scored:
        kid = r["keyword_id"]
        if kid in inc_norm:
            parts = [(config.WEIGHT_INC_RATIO, inc_norm[kid]),
                     (config.WEIGHT_DELTA_VOLUME, dv_norm.get(kid, 0.5)),
                     (config.WEIGHT_NEW_WANT, nw_norm.get(kid, 0.5)),
                     (config.WEIGHT_COMPETITION, 1 - c_norm.get(kid, 0.5))]
            r["score_basis"] = "增量"
        else:
            parts = [(config.WEIGHT_INC_RATIO + config.WEIGHT_DELTA_VOLUME
                      + config.WEIGHT_NEW_WANT, stock_norm.get(kid, 0.5)),
                     (config.WEIGHT_COMPETITION, 1 - c_norm.get(kid, 0.5))]
            r["score_basis"] = "存量降级"
        w_sum = sum(w for w, _ in parts)
        r["score"] = round(sum(w * v for w, v in parts) / w_sum, 4)
        r["small_sample"] = r["item_count"] < config.MIN_SAMPLE_SIZE
        r["growth"], r["base_days_ago"] = None, None   # 旧增速口径已退役

    scored.sort(key=lambda r: r["score"], reverse=True)
    meta = {"periods": db.get_collected_days(conn),
            "inc_ready": any(r["inc_ratio"] is not None for r in scored),
            "growth_ready": any(r["inc_ratio"] is not None for r in scored),
            "warmup_day": db.get_collected_days(conn),
            "uncrawled": uncrawled}
    return scored, zeros, meta


# ---------- 输出 ----------

def write_outputs(conn, scored: list[dict], zeros: list[dict], meta: dict,
                  run_date: str, out_dir: Path,
                  run_status: str = "", kw_ok: int = 0, kw_total: int = 0,
                  items_saved: int = 0, sb=None, guard_note: str | None = None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1) 机器消费：active 词复合分 Top-M（滚雪球出词侧改造：trial 不出品，转正才进榜；
    #    全量透传的老行为保留给 SNOWBALL_ENABLED=False）。种子词带年份旁注的回填
    prefs = db.load_year_prefs(config.KEYWORDS_FILE)
    hot_rows = ([r for r in scored if r.get("state") == "active"][:config.TOP_M_OUTPUT]
                if config.SNOWBALL_ENABLED else scored)
    hot_ids = {id(r) for r in hot_rows}
    hot_path = out_dir / "hot_keywords.txt"
    hot_lines = [
        r["keyword"] + (f"@{prefs[r['keyword']]}" if r["keyword"] in prefs else "")
        for r in hot_rows
    ]
    hot_path.write_text("\n".join(hot_lines) + ("\n" if hot_lines else ""),
                        encoding="utf-8")

    # 2) 人读日报
    lines = [f"# 闲鱼选品日报 {run_date}", ""]
    if run_status:
        lines.append(f"运行: {run_status} | 关键词 {kw_ok}/{kw_total} 成功 | 快照 {items_saved} 条")
    lines.append(f"已积累 {meta.get('periods', 0)} 期采集数据；"
                 + ("增量指标已启用（基期见各行备注）" if meta.get("inc_ready")
                    else "尚无增量基期，综合分按存量降级口径"))
    if guard_note:
        lines.append(f"风控/预算：{guard_note}")
    lines.append("口径：样本在售上限 "
                 f"{config.MAX_PAGES_PER_KEYWORD * 30}（截断样本，非全站供给）；"
                 "新增样本=新进搜索样本的商品，非全站新上架；"
                 f"价格带已剔除 ≤1 元引流价；存量想要为详情抽样前 {config.DETAIL_SAMPLE_SIZE} 条中位数"
                 f"（近 {config.DETAIL_CACHE_DAYS} 天详情缓存命中者用缓存值，命中率见上）。")
    lines.append("")

    if scored:
        lines += ["| 排名 | 关键词 | 状态 | 综合分 | 口径 | 增量供需 | Δ想要/天 | 新增样本 | 新品想要中位 | 消失率 | 存量想要中位 | 样本在售 | 价格P25/P50/P75 | 引流价占比 | 新品占比 | 卖家Top | 备注 |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        def fmt(v, nd=1):
            return "—" if v is None else f"{v:.{nd}f}"
        for i, r in enumerate(scored, 1):
            notes = []
            if r["small_sample"]:
                notes.append("样本少")
            if r["item_count"] > 0 and r["want_sampled_n"] == 0:
                notes.append("想要数采样失败")
            if r.get("prev_date"):
                notes.append(f"基期{r['prev_date']}")
            if config.SNOWBALL_ENABLED and r.get("state") == "active" \
                    and r.get("source") != "seed" and id(r) not in hot_ids:
                notes.append("Top-M 外")
            price = "-/-/-" if r["price_p50"] is None else \
                f"{r['price_p25']:.0f}/{r['price_p50']:.0f}/{r['price_p75']:.0f}"
            bait = "—" if r.get("price_bait_rate") is None else f"{r['price_bait_rate']:.0%}"
            fresh = "—" if r.get("fresh_rate") is None else f"{r['fresh_rate']:.0%}"
            top_share = "—" if r.get("seller_top_share") is None else f"{r['seller_top_share']:.0%}"
            gone = "—" if r.get("gone_rate") is None else f"{r['gone_rate']:.0%}"
            lines.append(
                f"| {i} | {r['keyword']} | {_state_tag(r, run_date)} | {r['score']:.2f} "
                f"| {r.get('score_basis','')} | {fmt(r.get('inc_ratio'),2)} "
                f"| {fmt(r.get('delta_want_per_day'),1)} | {r.get('new_items') if r.get('new_items') is not None else '—'} "
                f"| {fmt(r.get('new_want_median'),0)} | {gone} "
                f"| {fmt(r.get('want_median'),0)} | {r['item_count']} "
                f"| {price} | {bait} | {fresh} | {top_share} | {' '.join(notes)} |")
    else:
        lines.append("（当日无有效在售数据）")
    lines.append("")

    if sb is not None:
        lines += _snowball_section(sb)
        lines.append("")

    if zeros:
        notes = []
        for r in zeros:
            consecutive = _consecutive_zero_days(conn, r["keyword_id"])
            note = f"{r['keyword']}: 0 在售" + (f"，已连续 {consecutive} 天"
                    f"（≥{config.ZERO_RESULT_ALERT_DAYS} 天请人工浏览器复核：疑似词冷或被静默风控）"
                    if consecutive >= config.ZERO_RESULT_ALERT_DAYS else "")
            notes.append(note)
        lines += ["**零在售词**（已采确认）", *[f"- {n}" for n in notes], ""]

    uncrawled = meta.get("uncrawled") or []
    if uncrawled:
        label = {"not_crawled": "未采", "failed": "采集失败", "partial": "部分采集"}
        lines += [f"**未采词**（{len(uncrawled)} 个，熔断/失败未确认在售，不计零在售）",
                  *[f"- {r['keyword']}: {label.get(r.get('crawl_status'), r.get('crawl_status'))}"
                    for r in uncrawled], ""]

    (out_dir / f"report_{run_date}.md").write_text("\n".join(lines), encoding="utf-8")


def _state_tag(row: dict, run_date: str) -> str:
    """榜单状态列：锚点 / trial第N天 / active / retired。"""
    if row.get("state") == "probe":
        return "探针"
    if row.get("source") == "seed":
        return "锚点"
    state = row.get("state") or "active"
    if state == "trial" and row.get("state_since"):
        try:
            n = (dt.date.fromisoformat(run_date)
                 - dt.date.fromisoformat(row["state_since"])).days + 1
        except ValueError:
            n = 1
        return f"trial第{n}天"
    return state


def _snowball_section(sb) -> list[str]:
    """滚雪球段：词池概况 / 新进 trial / 状态机动作 / 门槛淘汰 / 反馈与联想源。"""
    pool = sb.pool or {}
    out = ["## 滚雪球词池",
           f"种子 {pool.get('seed', 0)} · 雪球 active {pool.get('active', 0)}/"
           f"{config.ACTIVE_POOL_CAP} · trial {pool.get('trial', 0)} · "
           f"今日新进 {len(sb.admits)}/{config.MAX_NEW_WORDS_PER_DAY}"
           f" · 修饰词表 {sb.ngram_top_n} 条（ngram_top.txt）"]
    if sb.admits:
        out.append("- 新进 trial: " + "、".join(
            f"{a['word']}({a['source']},分{a['score']:g}"
            + (f",{a['hits']}命中" if a['hits'] else "") + ")" for a in sb.admits))
    for t in sb.transitions:
        out.append(f"- 状态机: {t['word']} {t['from']}→{t['to']}（{t['why']}）")
    if sb.rejects:
        out.append("- 门槛淘汰: " + "、".join(f"{k} {v}" for k, v in
                                               sorted(sb.rejects.items(), key=lambda x: -x[1])))
    for w in (sb.feedback or {}).get("winners", []):
        out.append(f"- 反馈赢家: {w['item_id']} 想要 {w['want_prev']}→{w['want_now']}"
                   f"（标题词加权扩张）")
    if (sb.feedback or {}).get("boosted"):
        out.append(f"- 反馈加权候选 {sb.feedback['boosted']} 个（钱方向优先准入）")
    if sb.suggest_error:
        out.append(f"- ⚠ 联想源降级: {sb.suggest_error}（n-gram 独撑）")
    return out


def _consecutive_zero_days(conn, keyword_id: int) -> int:
    """最近连续 0 在售天数（含今天）。最近 N 天按日期倒序，数开头的连续 0。"""
    consecutive = 0
    for row in db.get_recent_stats(conn, keyword_id):
        if row["item_count"] == 0 and row["crawl_status"] == "ok":
            consecutive += 1
        else:
            break
    return consecutive


def _percentile(sorted_values: list[float], p: float) -> float | None:
    """已排序序列的第 p 分位数（索引切位法）。空序列返回 None。"""
    if not sorted_values:
        return None
    idx = int(p * (len(sorted_values) - 1) + 0.5)
    return sorted_values[idx]


def _norm_map(pairs: list[tuple]) -> dict:
    """[(key, value)] -> {key: 0~1}，min-max 归一化；组内全等记 0.5。"""
    vals = [v for _, v in pairs if v is not None]
    if not vals:
        return {}
    lo, hi = min(vals), max(vals)
    if hi == lo:
        return {k: 0.5 for k, v in pairs if v is not None}
    return {k: (v - lo) / (hi - lo) for k, v in pairs if v is not None}
