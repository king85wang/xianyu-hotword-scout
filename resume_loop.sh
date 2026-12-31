#!/bin/bash
# 12-23 分块续跑驱动 v2：curl_cffi TLS 指纹修复后，熔断(exit 2)冷却 15 分钟续跑
cd /d/SourceCode/xianyu-hotword-scout || exit 9
for i in $(seq 1 10); do
  echo "=== attempt $i start $(date +%H:%M:%S) ==="
  python main.py --resume
  code=$?
  echo "=== attempt $i exit=$code $(date +%H:%M:%S) ==="
  if [ "$code" -eq 0 ]; then echo "WRAPPER-DONE"; break; fi
  if [ "$code" -eq 3 ]; then echo "WRAPPER-FATAL"; break; fi
  echo "cooldown 900s before next attempt..."
  sleep 900
done
echo "=== wrapper end $(date +%H:%M:%S) ==="
