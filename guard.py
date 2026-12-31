# -*- coding: utf-8 -*-
"""传输层统一闸门（2027-01-01 风控四条）：请求预算硬顶 + 分档节流。

所有 mtop 请求（搜索/详情/联想，含 token 重试与网络重试的每一次实际
HTTP 调用）都必须先过 RequestGate.acquire(kind)：
- 预算：单轮 used_run 与单日 used_day_total 双计数，任一达顶抛
  BudgetExceeded，上层优雅收工（已采数据照常聚合），不是报错。
- 节流：按请求类型分档随机间隔、start-to-start 计时（上次请求发出
  时刻 + 本次间隔），宽抖动打破匀速机器节拍。
clock/sleep/rng 可注入，离线测试用假时钟不真睡。
"""
import random
import time

import config


class BudgetExceeded(Exception):
    """请求预算达顶：优雅收工信号（非错误）。"""


class RequestGate:
    def __init__(self, run_cap=None, day_cap=None, day_used=0,
                 on_request=None, clock=None, sleep=None, rng=None,
                 throttle=True):
        self.run_cap = config.REQUEST_BUDGET_PER_RUN if run_cap is None else run_cap
        self.day_cap = config.REQUEST_BUDGET_PER_DAY if day_cap is None else day_cap
        self.day_used_start = day_used          # 本轮开始前当日已用（跨轮累计）
        self.used_run = 0
        self.on_request = on_request            # 每发一请求回调（落盘单日计数）
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        self.rng = rng or random
        self.throttle = throttle
        self._last_start = None
        self.by_kind = {}

    @property
    def used_day(self) -> int:
        return self.day_used_start + self.used_run

    @property
    def remaining(self) -> int:
        return max(0, min(self.run_cap - self.used_run,
                          self.day_cap - self.used_day))

    def _interval(self, kind: str) -> float:
        lo, hi = config.THROTTLE_INTERVALS.get(
            kind, config.THROTTLE_INTERVALS["search"])
        return self.rng.uniform(lo, hi)

    def acquire(self, kind: str) -> None:
        """发请求前调用：预算检查 -> 节流等待 -> 计数。达顶抛 BudgetExceeded。"""
        if self.used_run >= self.run_cap:
            raise BudgetExceeded(
                f"单轮请求预算达顶（{self.used_run}/{self.run_cap}），优雅收工")
        if self.used_day >= self.day_cap:
            raise BudgetExceeded(
                f"单日请求预算达顶（{self.used_day}/{self.day_cap}），优雅收工")
        if self.throttle and self._last_start is not None:
            wait = self._last_start + self._interval(kind) - self.clock()
            if wait > 0:
                self.sleep(wait)
        self._last_start = self.clock()
        self.used_run += 1
        self.by_kind[kind] = self.by_kind.get(kind, 0) + 1
        if self.on_request:
            self.on_request(kind)
