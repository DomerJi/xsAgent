#!/bin/bash
# 关闭服务：只停止从本项目文件夹启动的 uvicorn meagent.api:app，不影响其他程序。
# 用法：scripts/stop.sh（macOS 也可以双击 stop.command）
cd "$(dirname "$0")/.."
HERE="$(pwd -P)"
scripts/kb_services.sh stop

PIDS=()
while read -r pid cmd; do
  # "uvicorn api:app" 是整理目录之前的启动方式
  case "$cmd" in *"uvicorn meagent.api:app"*|*"uvicorn api:app"*) ;; *) continue ;; esac
  cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')"
  [ "$cwd" = "$HERE" ] && PIDS+=("$pid")
done < <(ps -axo pid=,command=)

if [ ${#PIDS[@]} -eq 0 ]; then
  echo "服务没有在运行。"
  exit 0
fi

echo "正在关闭服务（进程 ${PIDS[*]}）…"
kill "${PIDS[@]}" 2>/dev/null
for _ in $(seq 1 20); do
  sleep 0.25
  alive=()
  for p in "${PIDS[@]}"; do kill -0 "$p" 2>/dev/null && alive+=("$p"); done
  [ ${#alive[@]} -eq 0 ] && { echo "服务已关闭。"; exit 0; }
done
echo "进程没有及时退出，强制结束…"
kill -9 "${alive[@]}" 2>/dev/null
echo "服务已关闭。"
