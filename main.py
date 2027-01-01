# -*- coding: utf-8 -*-
"""research 选品模块入口。

用法:
  python main.py              # 正常：采集 -> 入库 -> 指标 -> 输出
  python main.py --score-only # 不采集，只重算当日指标与输出（调试/验证增速）
  python main.py --funnel     # 漏斗：全词池广扫(搜索+联想) -> 前N深挖(第2页+详情)
  python main.py --mock       # 离线回归：读 sample_search.json 走全链路（不出网，
                              #   写 runtime\\mock\\，不污染真实库）

退出码: 0 成功或预算达顶优雅收工 / 1 部分失败或登录失效(cookie过期) / 2 熔断或冷却锁拒绝 / 3 致命错误
风控四条(2027-01-01): 单轮150/单日300请求硬顶、冷却24h落盘+探针恢复阶梯
(10->25->50/天)、传输层统一节流(搜索25-40s/详情12-20s)、详情3天缓存。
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
from fetcher import CaptchaError, HttpFetcher, MockFetcher, SessionExpiredError
from guard import BudgetExceeded, RequestGate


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
            print(f"[冷却锁] 熔断冷却中（上次熔断 "
                  f"{last['finished_at'] if last else '见 guard_state'}），"
                  f"还剩约 {remain_h:.1f} 小时。到期后先探针恢复，"
                  f"确认要硬闯加 --force。")
            return 2
        if blocked and args.force:
            print(f"[冷却锁] ⚠ --force 越过冷却锁（本应再等约 {remain_h:.1f} 小时），"
                  f"账号风险自担。")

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
        gate = None
        if args.mock:
            fetcher = MockFetcher(config.SAMPLE_PATH)
        else:
            today = datetime.date.today().isoformat()
            day_cap = effective_day_cap(conn)
            gate = RequestGate(
                day_cap=day_cap,
                day_used=db.get_request_count(conn, today),
                on_request=lambda kind: db.bump_request_count(conn, today))
            fetcher = HttpFetcher(config.COOKIE_PATH, gate=gate)
            print(f"[预算] 单轮顶 {gate.run_cap} / 单日顶 {gate.day_cap}"
                  f"（今日已用 {gate.used_day}，本轮可用 {gate.remaining}）；"
                  f"节流 搜索/联想{config.THROTTLE_INTERVALS['search']}s "
                  f"详情{config.THROTTLE_INTERVALS['detail']}s")
            # 探针恢复：只发 1 个搜索请求，成功才进正常采集。
            # --force 只越过冷却等待，不越过探针与恢复阶梯（手动验证后探针亦然）。
            if keywords and probe_required(conn):
                probe_word = next(iter(keywords), "剪辑教程")
                print(f"[探针] 先发 1 个搜索探针（{probe_word}）验证账号状态…")
                try:
                    pr = fetcher.search(probe_word, 1)
                except CaptchaError as e:
                    hours, until = record_captcha(conn)
                    db.finish_run(conn, run_id, "captcha", len(keywords), 0,
                                  len(keywords), 0, f"探针熔断: {e}")
                    _write_alert(run_date, [f"探针熔断: {e}"])
                    print(f"[探针] ✗ 再熔断，冷却递增至 {hours} 小时，"
                          f"至 {until}。不硬闯，收工。")
                    return 2
                except BudgetExceeded as e:
                    db.finish_run(conn, run_id, "budget", len(keywords), 0, 0, 0, str(e))
                    print(f"[探针] 预算不足发探针（{e}），今日收工。")
                    return 0
                except SessionExpiredError as e:
                    # 登录失效不进风控冷却递增、探针待验保留：刷新 cookie 后重探
                    db.finish_run(conn, run_id, "session_expired", len(keywords), 0,
                                  len(keywords), 0, f"探针登录失效: {e}")
                    _write_alert(run_date, [f"探针登录失效: {e}"], kind="session")
                    print(f"[探针] ✗ 登录失效（cookie 已过期），请 Kun 刷新 cookie 后重跑；"
                          f"不进风控冷却、探针待验保留。")
                    return 1
                if not pr.ok:
                    db.finish_run(conn, run_id, "partial", len(keywords), 0,
                                  len(keywords), 0, f"探针失败: {pr.error}")
                    print(f"[探针] ✗ 探针未成功（{pr.error}，非风控），"
                          f"不进采集、不递增冷却，稍后再试。")
                    return 1
                db.set_guard(conn, "probe_required", None)
                db.set_guard(conn, "circuit_open_until", None)
                db.set_guard(conn, "recovery_start", today)
                gate.day_cap = effective_day_cap(conn)   # 首日阶梯上限（含探针）
                print(f"[探针] ✓ 成功，进入恢复阶梯：今日单日上限 "
                      f"{gate.day_cap}（已用 {gate.used_day}），"
                      f"阶梯 {config.RECOVERY_DAILY_CAPS}/天，之后恢复 "
                      f"{config.REQUEST_BUDGET_PER_DAY}/天。")
        try:
            if args.funnel:
                summary = funnel_mod.crawl_funnel(
                    conn, fetcher, keywords, run_date,
                    out_dir=mock_dir if args.mock else config.RUNTIME_DIR,
                    budget=gate.remaining if gate else None)
            else:
                summary = crawler.crawl_all(conn, fetcher, keywords, run_date)
        except Exception as e:                       # 未预期异常 = 致命
            db.finish_run(conn, run_id, "failed", len(keywords), 0, len(keywords), 0, repr(e))
            print(f"[致命] {e}")
            return 3
        summary.requests_used = gate.used_run if gate else 0
        summary.day_used = gate.used_day if gate else 0
        summary.day_cap = gate.day_cap if gate else 0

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
            if not args.mock:
                hours, until = record_captcha(conn)
                print(f"[冷却] 熔断状态落盘：冷却 {hours} 小时至 {until}，"
                      f"到期后先探针恢复（--force 可越过，慎用）。")
        elif getattr(summary, "session_expired", False):
            run_status, exit_code = "session_expired", 1
            _write_alert(run_date, summary.errors, kind="session")
            print("[登录失效] cookie 已过期需 Kun 刷新；不进风控冷却递增。")
        elif getattr(summary, "budget_exhausted", False):
            run_status, exit_code = "budget", 0   # 预算收工非错误，已采照常出报告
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
                              skip_suggest=bool(args.funnel or (summary and (summary.captcha or summary.budget_exhausted or summary.session_expired))),
                              skip_reason=("漏斗广扫已全量调联想，滚雪球不重复调"
                                           if args.funnel and not (summary and (summary.captcha or summary.budget_exhausted or summary.session_expired))
                                           else "熔断/预算/登录失效日联想源跳过（不硬闯不超顶）"))
            print(f"[滚雪球] 词池 种子{sb.pool.get('seed', 0)}+雪球active"
                  f"{sb.pool.get('active', 0)}/{config.ACTIVE_POOL_CAP} "
                  f"+trial{sb.pool.get('trial', 0)}；新进 trial {len(sb.admits)} 词，"
                  f"状态机动作 {len(sb.transitions)} 次"
                  + (f"；联想源降级: {sb.suggest_error}" if sb.suggest_error else ""))
        except SessionExpiredError as e:
            if summary is not None:
                summary.session_expired = True
            print(f"[滚雪球] 登录失效（cookie 已过期需 Kun 刷新）: {e}")
        except CaptchaError as e:
            if summary is not None and not summary.captcha:
                summary.captcha = True
                if not args.mock:
                    hours, until = record_captcha(conn)
                    print(f"[冷却] 滚雪球联想熔断落盘：冷却 {hours} 小时至 {until}。")
            print(f"[滚雪球] 风控熔断: {e}")
        except Exception as e:
            print(f"[滚雪球] 失败（榜单照常，明日重试）: {type(e).__name__}: {e}")

    scored, zeros, meta = metrics.compute_scores(conn, run_date)
    metrics.write_outputs(conn, scored, zeros, meta, run_date, out_dir,
                          run_status=run_status or "(score-only)",
                          kw_ok=summary.keywords_ok if summary else len(scored),
                          kw_total=summary.keywords_total if summary else len(scored) + len(zeros) + len(meta.get('uncrawled') or []),
                          items_saved=summary.items_saved if summary else 0,
                          sb=sb, guard_note=_guard_note(summary))
    print(f"[输出] 榜单 {len(scored)} 词 -> {out_dir / 'hot_keywords.txt'}")
    print(f"[输出] 日报 -> {out_dir / f'report_{run_date}.md'}")
    return exit_code


def check_cooldown(conn, now: datetime.datetime | None = None):
    """熔断冷却锁（落盘版）：guard_state.circuit_open_until 未到期 -> 拦截；
    老库无落盘状态时按最近 captcha 运行 + CAPTCHA_COOLDOWN_HOURS 推导，
    并初始化连续熔断计数=1（探针再熔断即递增 48h）。重启不解除。"""
    now = now or datetime.datetime.now()
    last = db.get_last_finished_run(conn)
    until_raw = db.get_guard(conn, "circuit_open_until")
    if until_raw:
        until = datetime.datetime.fromisoformat(until_raw)
        remain_h = (until - now).total_seconds() / 3600
        return (remain_h > 0), max(remain_h, 0.0), last
    if last is None or last["status"] != "captcha" or not last["finished_at"]:
        return False, 0.0, last
    finished = datetime.datetime.fromisoformat(last["finished_at"])
    remain_h = config.CAPTCHA_COOLDOWN_HOURS - (now - finished).total_seconds() / 3600
    if db.get_guard(conn, "consecutive_captcha") is None:
        db.set_guard(conn, "consecutive_captcha", 1)
        db.set_guard(conn, "probe_required", 1)
    return (remain_h > 0), max(remain_h, 0.0), last


def probe_required(conn) -> bool:
    """冷却到期后首次运行须探针：落盘标志，或最近运行为 captcha（老库推导）。"""
    if db.get_guard(conn, "probe_required"):
        return True
    last = db.get_last_finished_run(conn)
    return bool(last and last["status"] == "captcha")


def record_captcha(conn, now: datetime.datetime | None = None):
    """熔断落盘：连续计数+1，冷却 24->48->72h 封顶，置探针待验。
    返回 (冷却小时, 到期时间字符串)。"""
    now = now or datetime.datetime.now()
    n = int(db.get_guard(conn, "consecutive_captcha") or 0) + 1
    hours = min(config.CAPTCHA_COOLDOWN_HOURS * n, config.COOLDOWN_MAX_HOURS)
    until = now + datetime.timedelta(hours=hours)
    db.set_guard(conn, "consecutive_captcha", n)
    db.set_guard(conn, "circuit_open_until", until.strftime("%Y-%m-%d %H:%M:%S"))
    db.set_guard(conn, "probe_required", 1)
    db.set_guard(conn, "recovery_start", None)
    return hours, until.strftime("%Y-%m-%d %H:%M:%S")


def effective_day_cap(conn, today: datetime.date | None = None) -> int:
    """单日上限：恢复阶梯期内按 RECOVERY_DAILY_CAPS，期满清状态恢复正常顶。"""
    today = today or datetime.date.today()
    start_raw = db.get_guard(conn, "recovery_start")
    if not start_raw:
        return config.REQUEST_BUDGET_PER_DAY
    try:
        diff = (today - datetime.date.fromisoformat(start_raw)).days
    except ValueError:
        return config.REQUEST_BUDGET_PER_DAY
    if 0 <= diff < len(config.RECOVERY_DAILY_CAPS):
        return min(config.REQUEST_BUDGET_PER_DAY, config.RECOVERY_DAILY_CAPS[diff])
    if diff >= len(config.RECOVERY_DAILY_CAPS):
        db.set_guard(conn, "recovery_start", None)
        db.set_guard(conn, "consecutive_captcha", None)
    return config.REQUEST_BUDGET_PER_DAY


def _guard_note(summary) -> str | None:
    if summary is None:
        return None
    parts = []
    if getattr(summary, "requests_used", None):
        parts.append(f"本轮请求 {summary.requests_used}/{config.REQUEST_BUDGET_PER_RUN}"
                     f"（当日 {summary.day_used}/{summary.day_cap}）")
    hits, misses = summary.detail_cache_hits, summary.detail_cache_misses
    if hits + misses:
        parts.append(f"详情缓存命中 {hits}/{hits + misses}"
                     f"（{hits / (hits + misses):.0%}，近{config.DETAIL_CACHE_DAYS}天零请求）")
    if summary.budget_exhausted:
        parts.append("预算达顶优雅收工，未采词见下（--resume 分天续采）")
    if summary.captcha:
        parts.append(f"熔断冷却 {config.CAPTCHA_COOLDOWN_HOURS}h 起（递增封顶 "
                     f"{config.COOLDOWN_MAX_HOURS}h），到期探针恢复")
    if getattr(summary, "session_expired", False):
        parts.append("登录失效停轮：cookie 已过期需 Kun 刷新（不进风控冷却）")
    return "；".join(parts) if parts else None


def _write_alert(run_date: str, errors: list[str], kind: str = "captcha") -> None:
    """告警文件（四分法区分）：captcha=风控熔断进冷却；session=登录失效等刷新 cookie。"""
    config.ALERT_DIR.mkdir(parents=True, exist_ok=True)
    import datetime as _dt
    if kind == "session":
        title, body = "登录失效告警", ("当日采集因登录失效停轮（cookie 已过期，零重试，"
                                       "不进风控冷却递增）。已采数据照常出报告。"
                                       "人工处理：Kun 刷新 runtime\\cookies.txt 后重跑。")
    else:
        title, body = "风控告警", ("当日采集已熔断（命中滑块/风控，不重试不硬闯，"
                                   "进 24h 冷却递增、到期探针恢复）。"
                                   "已采数据照常出报告。")
    content = (f"# {title} {run_date}\n\n"
               f"时间: {_dt.datetime.now():%Y-%m-%d %H:%M:%S}\n\n"
               f"{body}\n\n"
               "## 错误明细\n" + "\n".join(f"- {e}" for e in errors) + "\n")
    (config.ALERT_DIR / f"alert_{run_date}.md").write_text(content, encoding="utf-8")
    print(f"[告警] 已写入 {config.ALERT_DIR / f'alert_{run_date}.md'}")


if __name__ == "__main__":
    sys.exit(main())
