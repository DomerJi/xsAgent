#!/bin/bash
# 知识库用到的 Elasticsearch：只监听本机，带密码（data/es_secret，首次启动时随机生成）。
# 用法：scripts/kb_services.sh start | stop | status   （start.sh / stop.sh 会自动调用）
# start 前会先把旧版本放在项目根目录的数据搬进 data/。
cd "$(dirname "$0")/.."
ES_HOME="vendor/elasticsearch"
DATA="data"
SECRET="$DATA/es_secret"
PIDFILE="$DATA/es.pid"
ES_URL="http://127.0.0.1:9200"

es_code() {
  curl -s -m 3 -o /dev/null -w "%{http_code}" -u "elastic:$(cat "$SECRET" 2>/dev/null)" "$ES_URL/_cluster/health" 2>/dev/null
}

es_up() {
  [ -s "$SECRET" ] || return 1
  [ "$(es_code)" = 200 ]
}

# bootstrap.password 只在 es-data 第一次初始化时生效；之后 es_secret 变了（删过 data、从备份恢复、换电脑拷来），
# ES 里的 elastic 密码不会跟着变。这里用一个临时的文件用户把 elastic 密码改成 es_secret，改完删掉临时用户。
repair_password() {
  local users="$ES_HOME/bin/elasticsearch-users" name="kb_repair_$$" pass ok=1
  pass="$(openssl rand -hex 16)"
  env -u CLASSPATH -u JAVA_HOME "$users" useradd "$name" -p "$pass" -r superuser >/dev/null 2>&1 || return 1
  # 文件用户大约 5 秒后才生效
  for _ in $(seq 1 30); do
    if [ "$(printf '{"password":"%s"}' "$(tr -d '\r\n' < "$SECRET")" | curl -s -m 5 -o /dev/null -w '%{http_code}' \
        -u "$name:$pass" -X POST -H 'Content-Type: application/json' --data-binary @- \
        "$ES_URL/_security/user/elastic/_password")" = 200 ]; then ok=0; break; fi
    sleep 1
  done
  env -u CLASSPATH -u JAVA_HOME "$users" userdel "$name" >/dev/null 2>&1
  return $ok
}

our_es_running() {
  [ -s "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null
}

migrate() {
  [ -x .venv/bin/python ] && .venv/bin/python -m meagent.migrate
}

start_es() {
  if [ ! -x "$ES_HOME/bin/elasticsearch" ]; then
    echo "（没有安装 Elasticsearch，知识库暂不可用；运行 kb_setup.command 安装）"
    return 0
  fi
  (umask 077; mkdir -p "$DATA")
  if [ ! -s "$SECRET" ]; then
    (umask 077; openssl rand -hex 16 > "$SECRET")
  fi
  chmod 600 "$SECRET"
  unset CLASSPATH JAVA_HOME
  case "$(es_code)" in
    200) echo "Elasticsearch 已在运行"; return 0 ;;
    000) ;;
    401)
      if our_es_running; then
        echo "Elasticsearch 的密码和 data/es_secret 不一致，正在按 data/es_secret 重设..."
        if repair_password; then echo "Elasticsearch 已在运行（密码已重设）"; return 0; fi
        echo "重设 Elasticsearch 密码失败，请运行 stop.command 后再运行 start.command" >&2
        return 1
      fi
      echo "端口 9200 被其他程序占用，知识库无法启动 Elasticsearch" >&2; return 1 ;;
    *) echo "端口 9200 被其他程序占用，知识库无法启动 Elasticsearch" >&2; return 1 ;;
  esac
  KS="$ES_HOME/bin/elasticsearch-keystore"
  [ -f "$ES_HOME/config/elasticsearch.keystore" ] || "$KS" create >/dev/null
  # 每次都覆盖写入，保证新建 es-data 时用的是当前 es_secret
  "$KS" add -x -f bootstrap.password < "$SECRET" >/dev/null
  mkdir -p "$DATA/es-data" "$DATA/logs/es"
  echo "正在启动 Elasticsearch（第一次大约需要 30 秒）..."
  # Elasticsearch 自带 JDK；系统里的 CLASSPATH / JAVA_HOME 会让它启动检查失败
  env -u CLASSPATH -u JAVA_HOME ES_JAVA_OPTS="${ES_JAVA_OPTS:--Xms1g -Xmx1g}" \
    "$ES_HOME/bin/elasticsearch" -d -p "$PWD/$PIDFILE" \
    -Ecluster.name=agent-kb -Ediscovery.type=single-node \
    -Enetwork.host=127.0.0.1 -Ehttp.port=9200 \
    -Epath.data="$PWD/$DATA/es-data" -Epath.logs="$PWD/$DATA/logs/es" \
    -Expack.security.enabled=true -Expack.security.http.ssl.enabled=false \
    -Expack.security.transport.ssl.enabled=false -Expack.ml.enabled=false \
    -Ecluster.routing.allocation.disk.threshold_enabled=false \
    > "$DATA/logs/es-start.log" 2>&1 || { echo "Elasticsearch 启动失败，详见 $DATA/logs/es-start.log" >&2; return 1; }
  for _ in $(seq 1 90); do
    case "$(es_code)" in
      200) echo "Elasticsearch 已启动"; return 0 ;;
      401)
        echo "Elasticsearch 的密码和 data/es_secret 不一致，正在按 data/es_secret 重设..."
        if repair_password; then echo "Elasticsearch 已启动（密码已重设）"; return 0; fi
        echo "重设 Elasticsearch 密码失败，详见 $DATA/logs/es/agent-kb.log" >&2
        return 1 ;;
    esac
    sleep 1
  done
  echo "Elasticsearch 90 秒内没有就绪，详见 $DATA/logs/es/agent-kb.log" >&2
  return 1
}

stop_es() {
  # .es.pid 是旧版本放在项目根目录的位置
  for f in "$PIDFILE" .es.pid; do
    [ -s "$f" ] || continue
    PID="$(cat "$f")"
    if kill "$PID" 2>/dev/null; then
      for _ in $(seq 1 20); do kill -0 "$PID" 2>/dev/null || break; sleep 1; done
      kill -9 "$PID" 2>/dev/null
      echo "已停止 Elasticsearch"
    fi
    rm -f "$f"
  done
}

# 和 Windows 一致：config.local.env 里改用 Ollama 运行本地模型时，启动时确认它在运行
start_ollama_if_needed() {
  grep -qE '^[[:space:]]*(LOCAL_LLM|EMBED)_BACKEND[[:space:]]*=[[:space:]]*ollama[[:space:]]*$' config.local.env 2>/dev/null || return 0
  ollama_up() { [ "$(curl -s -m 3 --noproxy '*' -o /dev/null -w '%{http_code}' http://127.0.0.1:11434/api/tags)" = 200 ]; }
  if ollama_up; then echo "Ollama 已在运行"; return 0; fi
  if [ -d /Applications/Ollama.app ]; then
    open -g -a Ollama
  elif command -v ollama >/dev/null 2>&1; then
    nohup ollama serve >/dev/null 2>&1 &
  else
    echo "（没有找到 Ollama，知识库和本地模型暂不可用；请从 https://ollama.com/download 安装）"
    return 0
  fi
  for _ in $(seq 1 20); do
    if ollama_up; then echo "Ollama 已启动"; return 0; fi
    sleep 1
  done
  echo "Ollama 20 秒内没有启动，请手动打开 Ollama" >&2
}

case "${1:-status}" in
  start) migrate; start_ollama_if_needed; start_es ;;
  stop) stop_es ;;
  status) if es_up; then echo "Elasticsearch 运行中"; else echo "Elasticsearch 未运行"; fi ;;
  *) echo "用法：$0 start|stop|status"; exit 2 ;;
esac
