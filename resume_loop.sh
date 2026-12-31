#!/bin/bash
# 已退役（2026-12-31）：原脚本在熔断(exit 2)后每 15 分钟自动重试、最多 10 次，
# 属主动撞风控，与 main 的熔断设计相悖，账号风险高。
# 续跑改手动：冷却足够久、人工确认 cookie/账号状态后，手动执行
#   .venv\Scripts\python.exe main.py --resume   (Windows)
# 本脚本保留仅作历史记录，不再执行任何采集。
echo "resume_loop.sh 已退役：不再自动重试。请人工确认后手动运行 main.py --resume"
exit 0
