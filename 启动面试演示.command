#!/bin/zsh
# Open the dedicated offline workspace, preserving any interview already in progress.
set -eu
cd -- "${0:A:h}"
if [[ ! -x .venv/bin/python || ! -f frontend/dist/index.html ]]; then
  print -u2 '请先按 README.zh-CN.md 的“从源码运行与验证”安装依赖并构建前端。'
  exit 1
fi
print '正在连接 IncidentDesk 本地演示，首次加载本机检索模型可能需要一些时间…'
port=8791
if .venv/bin/python scripts/interview_demo.py status --port 8791 >/dev/null 2>&1 &&
   ! curl --noproxy '*' -fsS --max-time 3 http://127.0.0.1:8791/api/skills >/dev/null 2>&1; then
  print '检测到旧版演示，会保留原有任务并在 8792 打开新版。'
  port=8792
fi
.venv/bin/python scripts/interview_demo.py start --port "$port" >/dev/null
print '演示已就绪。可关闭本窗口，在网页右上角选择“复位演示”即可重新开始。'
print "http://127.0.0.1:$port"
open "http://127.0.0.1:$port"
