#!/bin/bash
# 快速导出关键代码和配置，用来移植到另一台电脑（几 MB，几秒钟）。
# 不含 vendor/（Elasticsearch 和本地模型，3.6 GB）和 .venv/：新电脑上运行 start.command 和 kb_setup.command 会自动装好。
#
# 用法：scripts/export.sh [--kb] [--users]
#   默认    代码 + 配置（密钥清空）+ 工具包和接口连接 + 依赖版本 + vendor 清单
#   --kb    同时带上知识库原文件 meKnowledge/（新电脑上运行 kb_rebuild.command 重建索引）
#   --users 同时带上用户账号 data/users.sqlite（只有密码哈希，用户用原密码登录）
# 输出：dist/agent-export-日期.tar.gz
set -e
cd "$(dirname "$0")/.."
WITH_KB=0; WITH_USERS=0
for arg in "$@"; do
  case "$arg" in
    --kb) WITH_KB=1 ;;
    --users) WITH_USERS=1 ;;
    *) echo "用法：scripts/export.sh [--kb] [--users]" >&2; exit 1 ;;
  esac
done

NAME="agent-export-$(date +%Y%m%d-%H%M)"
TMP="$(mktemp -d)"; STAGE="$TMP/agent"
trap 'rm -rf "$TMP"' EXIT
mkdir -p dist "$STAGE/data"

if .venv/bin/python -m pip --version >/dev/null 2>&1; then
  .venv/bin/python -m pip freeze --exclude-editable > requirements.lock.txt
elif command -v uv >/dev/null 2>&1 && [ -x .venv/bin/python ]; then
  uv pip freeze --python .venv/bin/python > requirements.lock.txt
fi

# 代码
rsync -a meagent static skills scripts tests docs "$STAGE/" \
  --exclude '__pycache__' --exclude '*.pyc' --exclude '.DS_Store'
for f in *.command *.bat requirements*.txt README.md config.example.env pytest.ini; do
  [ -f "$f" ] && cp "$f" "$STAGE/"
done
mkdir -p "$STAGE/meKnowledge"
[ -f meKnowledge/README.md ] && cp meKnowledge/README.md "$STAGE/meKnowledge/"

# 配置：保留模型名、地址、端口等设置，名字里带 KEY/SECRET/TOKEN/PASSWORD 的值清空
if [ -f config.local.env ]; then
  sed -E 's/^([[:space:]]*(export[[:space:]]+)?[A-Za-z0-9_]*(KEY|SECRET|TOKEN|PASSWORD|PASSWD)[A-Za-z0-9_]*[[:space:]]*=).*/\1/' \
    config.local.env > "$STAGE/config.local.env"
fi

# 工具包和接口连接（接口密钥本来就只存环境变量名）
TK_DIR="${CUSTOMTOOL_DIR:-data/customtools}"
[ -d "$TK_DIR" ] && rsync -a "$TK_DIR/" "$STAGE/data/customtools/" \
  --exclude '.DS_Store' --exclude '.examples_installed'

[ "$WITH_KB" = 1 ] && rsync -a meKnowledge/ "$STAGE/meKnowledge/" --exclude '.DS_Store'
[ "$WITH_USERS" = 1 ] && [ -f data/users.sqlite ] && \
  sqlite3 data/users.sqlite ".backup '$STAGE/data/users.sqlite'"

# vendor 清单：新电脑上 kb_setup.command 按这些版本下载并校验
{
  echo "导出时间：$(date '+%Y-%m-%d %H:%M')    来源电脑：$(uname -sm)"
  echo
  echo "vendor/ 没有打包，新电脑上运行 kb_setup.command（Windows 运行 kb_setup.bat）自动下载："
  if [ -x vendor/elasticsearch/bin/elasticsearch ]; then
    echo "  Elasticsearch $(sed -n 's/^ES_VERSION="\(.*\)"/\1/p' scripts/kb_setup.sh)"
  fi
  for m in vendor/models/*.gguf; do
    [ -f "$m" ] && echo "  $(basename "$m")  $(du -h "$m" | cut -f1)"
  done
  cat <<'EOF'

新电脑上的步骤：
  1. 解压后双击 start.command（Windows 双击 start.bat）：创建运行环境、安装依赖、启动。
     没有 Python 3.10+ 时会提示自动下载到用户目录，不需要管理员权限
  2. 管理员登录后在「模型设置」里填回 API Key（其他清空的密钥在 config.local.env 里填）
  3. 要用知识库：双击 kb_setup.command，再双击 kb_rebuild.command 建索引
     （Windows 对应 kb_setup.bat、kb_rebuild.bat；忘记 root 密码用 reset_root.bat）
  4. 首次登录：没带用户账号时按提示创建管理员；带了就用原账号登录
  5. 管理员重新授权任务文件夹（文件夹路径每台电脑不同，所以不导出）
EOF
} > "$STAGE/MIGRATE.txt"

if [ -e "$STAGE/vendor" ] || [ -e "$STAGE/.venv" ] || [ -e "$STAGE/.env" ] \
   || [ -e "$STAGE/data/auth_secret" ] || [ -e "$STAGE/data/es_secret" ] \
   || grep -rqE 'sk-[A-Za-z0-9_-]{20,}' "$STAGE"; then
  echo "导出内容里发现了疑似密钥或不该带的文件，已停止。" >&2
  exit 1
fi

chmod +x "$STAGE"/scripts/*.sh "$STAGE"/*.command 2>/dev/null || true
# .bat 必须是 CRLF 换行，否则 Windows 的 cmd 找不到 goto 标签；
# .ps1 必须带 UTF-8 BOM，否则 Windows PowerShell 5.1 按 GBK 读，中文变乱码
for f in "$STAGE"/*.bat; do [ -f "$f" ] && perl -pi -e 's/\r?\n/\r\n/' "$f"; done
for f in "$STAGE"/scripts/*.ps1; do [ -f "$f" ] && perl -0pi -e 's/^(?!\xEF\xBB\xBF)/\xEF\xBB\xBF/' "$f"; done
COPYFILE_DISABLE=1 tar -czf "dist/$NAME.tar.gz" -C "$TMP" agent
echo "已导出 dist/$NAME.tar.gz（$(du -h "dist/$NAME.tar.gz" | cut -f1)）"
echo "内容：代码、配置（密钥已清空）、工具包 $(ls "$STAGE/data/customtools"/*.json 2>/dev/null | wc -l | tr -d ' ') 个$([ "$WITH_KB" = 1 ] && echo '、知识库原文件')$([ "$WITH_USERS" = 1 ] && echo '、用户账号')"
echo "新电脑上的步骤见包里的 MIGRATE.txt"
