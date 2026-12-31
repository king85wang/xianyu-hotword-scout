# -*- coding: utf-8 -*-
"""research 选品模块入口。

用法:
  python main.py              # 正常：采集 -> 入库 -> 指标 -> 输出
  python main.py --score-only # 不采集，只重算当日指标与输出（调试/验证增速）
  python main.py --funnel     # 漏斗：全词池广扫(搜索+联想) -> 前N深挖(第2页+详情)
  python main.py --mock       # 离线回归：读 sample_search.json 走全链路（不出网，
                              #   写 runtime\\mock\\，不污染真实库）

退出码: 0 全部成功 / 1 部分失败 / 2 熔断(滑块或连续失败，已落告警)或冷却锁拒绝 / 3 致命错误
"""
import argparse
import datetime
import sys

import config
import crawler
import funnel as funnel_mod
import db
import metrics
import snowball
from fetcher import HttpFetcher, MockFetcher


def main() -> int:
    ap = argparse.ArgumentParser(description="闲鱼选品采集器")
    ap.add_argument("--mock", action="store_true", help="离线回归模式")
    ap.add_argument("--score-only", action="store_true", help="跳过采集只算分")
    ap.add_argument("--resume", action="store_true",
                    help="跳过当日已有快照的词（熔断冷却后循环续跑用）")
    ap.add_argument("--force", action="store_true",
                    help="越过熔断冷却锁强行采集（账号刚被风控盯上，慎用）")
    ap.add_argument("--funnel", action="store_true",
                    help="漏斗模式：广扫全词池(含探针)后深挖前N；默认普通模式不变")
    ap.add_argument("--date", metavar="YYYY-MM-DD", default=None,
                    help="指定采集日期（跨零点补采前一天剩余词用，配合 --resume）")
    args = ap.parse_args()

    run_date = args.date or datetime.date.today().isoformat()
    mock_dir = config.RUNTIME_DIR / "mock"
    db_path = mock_dir / "mock.db" if args.mock else config.DB_PATH

    conn = db.get_conn(db_path)
    db.init_db(conn)

    summary, run_status, exit_code = None, "", 0

    if not args.score_only and not args.mock:
        blocked, remain_h, last = check_cooldown(conn)
        if blocked and not args.force:
            print(f"[冷却锁] 上次运行 {last['finished_at']} 熔断（captcha），"
                  f"冷却 {config.CAPTCHA_COOLDOWN_HOURS} 小时内拒绝采集，"
                  f"还剩约 {remain_h:.1f} 小时。确认要硬闯加 --force。")
            return 2
        if blocked and args.force:
            print(f"[冷却锁] ⚠ --force 越过冷却锁（上次熔断 {last['finished_at']}，"
                  f"本应再等约 {remain_h:.1f} 小时），账号风险自担。")

    if not args.score_only:
        # 种子锚点词同步（txt 删掉的种子退役）；采集集合 = active + trial（滚雪球词池）
        words = db.load_keywords_from_file(config.KEYWORDS_FILE)
        db.sync_keywords(conn, words)
        if args.funnel:
            # 探针词只在漏斗模式同步/采集（state=probe），普通模式词集不变
            probe_words = db.load_keywords_from_file(config.PROBE_KEYWORDS_FILE)
            db.sync_probe_keywords(conn, probe_words)
            keywords = db.get_funnel_words(conn)
        else:
            keywords = db.get_crawl_words(conn)
        if args.resume:
            done = {r["keyword_id"] for r in conn.execute(
                "SELECT DISTINCT keyword_id FROM item_snapshots WHERE crawl_date=?",
                (run_date,))}
            keywords = {w: kid for w, kid in keywords.items() if kid not in done}
            print(f"[续跑] 剩 {len(keywords)} 词待爬（其余当日已有快照）")
            if not keywords:
                print("[续跑] 全部词当日已采集，跳过采集直接输出")

        run_id = db.start_run(conn, run_date)
        fetcher = MockFetcher(config.SAMPLE_PATH) if args.mock else HttpFetcher(config.COOKIE_PATH)
        try:
            if args.funnel:
                summary = funnel_mod.crawl_funnel(
                    conn, fetcher, keywords, run_date,
                    out_dir=mock_dir if args.mock else config.RUNTIME_DIR)
            else:
                summary = crawler.crawl_all(conn, fetcher, keywords, run_date)
        except Exception as e:                       # 未预期异常 = 致命
            db.finish_run(conn, run_id, "failed", len(keywords), 0, len(keywords), 0, repr(e))
            print(f"[致命] {e}")
            return 3

        # 首次真实成功响应存样本（协议变更后的 --mock 回归基准）
        if not args.mock and summary.first_raw and not config.SAMPLE_PATH.exists():
            config.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
            config.SAMPLE_PATH.write_text(summary.first_raw, encoding="utf-8")
            print(f"[样本] 已保存首次成功响应 -> {config.SAMPLE_PATH}")

        if isinstance(fetcher, HttpFetcher):
            fetcher.save_cookies(config.COOKIE_PATH)   # _m_h5_tk 等自动续期

        if summary.captcha:
            run_status, exit_code = "captcha", 2
            _write_alert(run_date, summary.errors)
        elif summary.keywords_failed:
            run_status, exit_code = "partial", 1
        else:
            run_status, exit_code = "success", 0

        db.finish_run(conn, run_id, run_status, summary.keywords_total, summary.keywords_ok,
                      summary.keywords_failed, summary.items_saved,
                      "\n".join(summary.errors))
        for e in summary.errors:
            print(f"[错误] {e}")
        print(f"[采集] {run_status}: {summary.keywords_ok}/{summary.keywords_total} 词, "
              f"{summary.items_saved} 条快照")

    # 指标与输出——采集熔断/部分失败也照常出报告（半量好过没有）
    out_dir = mock_dir if args.mock else config.RUNTIME_DIR
    metrics.build_daily_stats(
        conn, run_date,
        words=db.get_funnel_words(conn) if args.funnel and not args.score_only else None)

    # 滚雪球（采集+聚合后：状态机用当日真实数据，挖词用当日快照；失败降级不毁榜单）
    sb = None
    if config.SNOWBALL_ENABLED and not args.score_only:
        try:
            # 漏斗广扫已全量调联想，滚雪球不再重复调（省请求）；熔断同样跳过
            sb = snowball.run(conn, fetcher, run_date, out_dir=out_dir if args.mock else None,
                              skip_suggest=bool(args.funnel or (summary and summary.captcha)),
                              skip_reason=("漏斗广扫已全量调联想，滚雪球不重复调"
                                           if args.funnel and not (summary and summary.captcha)
                                           else "熔断日联想源跳过（不硬闯）"))
            print(f"[滚雪球] 词池 种子{sb.pool.get('seed', 0)}+雪球active"
                  f"{sb.pool.get('active', 0)}/{config.ACTIVE_POOL_CAP} "
                  f"+trial{sb.pool.get('trial', 0)}；新进 trial {len(sb.admits)} 词，"
                  f"状态机动作 {len(sb.transitions)} 次"
                  + (f"；联想源降级: {sb.suggest_error}" if sb.suggest_error else ""))
        except Exception as e:
            print(f"[滚雪球] 失败（榜单照常，明日重试）: {type(e).__name__}: {e}")

    scored, zeros, meta = metrics.compute_scores(conn, run_date)
    metrics.write_outputs(conn, scored, zeros, meta, run_date, out_dir,
                          run_status=run_status or "(score-only)",
                          kw_ok=summary.keywords_ok if summary else len(scored),
                          kw_total=summary.keywords_total if summary else len(scored) + len(zeros) + len(meta.get('uncrawled') or []),
                          items_saved=summary.items_saved if summary else 0,
                          sb=sb)
    print(f"[输出] 榜单 {len(scored)} 词 -> {out_dir / 'hot_keywords.txt'}")
    print(f"[输出] 日报 -> {out_dir / f'report_{run_date}.md'}")
    return exit_code


def check_cooldown(conn, now: datetime.datetime | None = None):
    """熔断冷却锁：最近一次已结束运行是 captcha 且距今 < CAPTCHA_COOLDOWN_HOURS
    -> (True, 剩余小时, 该运行行)；否则 (False, 0.0, 该运行行或 None)。"""
    last = db.get_last_finished_run(conn)
    if last is None or last["status"] != "captcha" or not last["finished_at"]:
        return False, 0.0, last
    now = now or datetime.datetime.now()
    finished = datetime.datetime.fromisoformat(last["finished_at"])
    remain_h = config.CAPTCHA_COOLDOWN_HOURS - (now - finished).total_seconds() / 3600
    return (remain_h > 0), max(remain_h, 0.0), last


def _write_alert(run_date: str, errors: list[str]) -> None:
    """滑块熔断告警文件（现阶段无人值守的替代通知，将来接告警模块）。"""
    config.ALERT_DIR.mkdir(parents=True, exist_ok=True)
    import datetime as _dt
    content = (f"# 风控告警 {run_date}\n\n"
               f"时间: {_dt.datetime.now():%Y-%m-%d %H:%M:%S}\n\n"
               "当日采集已熔断（命中滑块/风控，不重试不硬闯）。\n"
               "已采数据照常出报告。人工处理：过一段时间再跑，或检查 cookies 是否失效。\n\n"
               "## 错误明细\n" + "\n".join(f"- {e}" for e in errors) + "\n")
    (config.ALERT_DIR / f"alert_{run_date}.md").write_text(content, encoding="utf-8")
    print(f"[告警] 已写入 {config.ALERT_DIR / f'alert_{run_date}.md'}")


if __name__ == "__main__":
    sys.exit(main())
