#!/bin/bash
# 一键启动：检查 Python → 建虚拟环境 → 装依赖 → 启动服务并打开浏览器（API Key 在页面上由管理员设置）。
# 用法：scripts/start.sh（macOS 也可以双击 start.command）
set -e
cd "$(dirname "$0")/.."

open_url() {
  if [ -n "$NO_BROWSER" ]; then echo "打开：$1"
  elif command -v open >/dev/null 2>&1; then open "$1"
  elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$1" >/dev/null 2>&1
  else echo "请在浏览器打开：$1"; fi
}

new_enough() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1; }

UV="$(command -v uv || true)"
[ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ] && UV="$HOME/.local/bin/uv"
[ -x .venv/bin/python ] && ! new_enough .venv/bin/python && rm -rf .venv

# 1-2. Python 3.10+ 和项目自己的虚拟环境（依赖只装在 .venv 里，不影响系统）
if [ ! -x .venv/bin/python ]; then
  PY=""
  for c in python3.15 python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
    if command -v "$c" >/dev/null 2>&1 && new_enough "$c"; then PY="$(command -v "$c")"; break; fi
  done
  if [ -z "$PY" ] && [ -z "$UV" ]; then
    echo "没有找到 Python 3.10 或更新的版本（macOS 自带的是 3.9，太旧）。"
    read -r -p "是否自动安装 uv，并用它下载 Python 3.12 到你的用户目录（不需要管理员密码）？[Y/n] " ANS || ANS=""
    case "$ANS" in
      [nN]*) echo "请从 https://www.python.org/downloads/ 安装 Python 3.12 后重新运行。"
             open_url "https://www.python.org/downloads/"; exit 1 ;;
    esac
    curl -LsSf https://astral.sh/uv/install.sh | sh
    UV="$HOME/.local/bin/uv"
  fi
  echo "▶ 第一次运行：创建虚拟环境…"
  if [ -n "$PY" ]; then "$PY" -m venv .venv; else "$UV" venv -q --python 3.12 .venv; fi
fi

pip_install() {
  if [ -n "$UV" ]; then "$UV" pip install -q --python .venv/bin/python -r "$1"
  else
    .venv/bin/python -m pip --version >/dev/null 2>&1 || .venv/bin/python -m ensurepip -q
    .venv/bin/python -m pip install -q -r "$1"
  fi
}

# 3. 依赖：清单有变化才重新安装
REQ=requirements.txt
[ -f requirements.lock.txt ] && REQ=requirements.lock.txt
STAMP=.venv/.installed.sha
NEW=$(cat "$REQ" | shasum | cut -d' ' -f1)
if [ "$(cat "$STAMP" 2>/dev/null)" != "$NEW" ]; then
  echo "▶ 安装依赖（第一次需要几分钟）…"
  if ! pip_install "$REQ"; then
    [ "$REQ" = requirements.txt ] && exit 1
    echo "锁定版本安装失败，改用 requirements.txt…"
    pip_install requirements.txt
  fi
  echo "$NEW" > "$STAMP"
fi

# 4. 配置：没有就从模板复制。API Key 和模型地址由管理员登录后在「模型设置」里填写
if [ ! -f config.local.env ]; then
  cp config.example.env config.local.env
  chmod 600 config.local.env
fi
if grep -qE '^OPENAI_API_KEY=[[:space:]]*(sk-your-key-here)?[[:space:]]*$' config.local.env; then
  echo "还没有配置大模型：用管理员登录后，在弹出的「模型设置」里填写（之前先用离线模拟模型）。"
fi

# 5. 端口：已经在运行就直接打开；被别的程序占用就换一个
PORT="${PORT:-$(grep -E '^PORT=' config.local.env | tail -1 | cut -d= -f2 | tr -d '[:space:]')}"
PORT="${PORT:-8000}"
is_ours() { curl -s -m 2 "http://127.0.0.1:$1/workspace" 2>/dev/null | grep -q '"grants"'; }
if is_ours "$PORT"; then
  echo "服务已经在运行：http://127.0.0.1:$PORT/"
  open_url "http://127.0.0.1:$PORT/"
  exit 0
fi
while lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; do
  echo "端口 $PORT 被其他程序占用，改用 $((PORT + 1))"
  PORT=$((PORT + 1))
done
export PORT

# 6. 启动，就绪后自动打开浏览器
( for _ in $(seq 1 60); do
    sleep 0.5
    if is_ours "$PORT"; then open_url "http://127.0.0.1:$PORT/"; break; fi
  done ) &
scripts/kb_services.sh start || echo "（知识库暂不可用，其他功能不受影响）"
echo "▶ 启动服务：http://127.0.0.1:$PORT/   （关闭这个窗口或按 Ctrl+C 即停止）"
echo "  手机连同一个 WiFi 后，点页面右上角「连接」扫码打开。"
exec .venv/bin/uvicorn meagent.api:app --host 0.0.0.0 --port "$PORT"
