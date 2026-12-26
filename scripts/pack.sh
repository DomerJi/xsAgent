#!/bin/bash
# 打包成可以拷到另一台电脑的 zip：不含密钥、对话记录、授权清单和虚拟环境。
# 用法：scripts/pack.sh   → dist/agent-日期.zip
set -e
cd "$(dirname "$0")/.."
NAME="agent-$(date +%Y%m%d-%H%M)"
STAGE="$(mktemp -d)/agent"
mkdir -p dist "$STAGE"

# 锁定当前能跑通的依赖版本，新电脑装出来的版本和这台一致
if .venv/bin/python -m pip --version >/dev/null 2>&1; then
  .venv/bin/python -m pip freeze --exclude-editable > requirements.lock.txt
elif command -v uv >/dev/null 2>&1; then
  uv pip freeze --python .venv/bin/python > requirements.lock.txt
else
  echo "（没有 pip/uv，跳过版本锁定，新电脑按 requirements.txt 安装）"
fi

# data/ 是运行时数据；后面几项是整理目录之前留在项目根目录的同类文件
rsync -a ./ "$STAGE/" \
  --exclude '.venv' --exclude '__pycache__' --exclude '*.pyc' --exclude '.DS_Store' \
  --exclude 'dist' --exclude 'outputs' --exclude '/data' \
  --exclude 'config.local.env' --exclude '.env' --exclude 'demo_workspace/*/' \
  --include 'meKnowledge/README.md' --exclude 'meKnowledge/*' --exclude 'vendor' \
  --exclude '.vector_store' --exclude '.checkpoints.sqlite*' --exclude '.workspace_grants.json' \
  --exclude '.users.sqlite*' --exclude '.auth_secret' --exclude '.es-data' --exclude '/logs' \
  --exclude '.kb.sqlite*' --exclude '.es_secret' --exclude '*.pid'

if [ -f "$STAGE/config.local.env" ] || [ -f "$STAGE/.env" ] || [ -e "$STAGE/data" ] \
   || [ -f "$STAGE/.users.sqlite" ] || [ -f "$STAGE/.auth_secret" ] || [ -f "$STAGE/.es_secret" ] \
   || [ -d "$STAGE/vendor" ] || grep -rqE 'sk-[A-Za-z0-9]{20,}' "$STAGE"; then
  echo "包里发现了疑似密钥或运行时数据，已停止打包。" >&2
  exit 1
fi

chmod +x "$STAGE"/scripts/*.sh "$STAGE"/*.command
# .bat 必须是 CRLF 换行，否则 Windows 的 cmd 找不到 goto 标签；
# .ps1 必须带 UTF-8 BOM，否则 Windows PowerShell 5.1 按 GBK 读，中文变乱码
for f in "$STAGE"/*.bat; do [ -f "$f" ] && perl -pi -e 's/\r?\n/\r\n/' "$f"; done
for f in "$STAGE"/scripts/*.ps1; do [ -f "$f" ] && perl -0pi -e 's/^(?!\xEF\xBB\xBF)/\xEF\xBB\xBF/' "$f"; done
(cd "$(dirname "$STAGE")" && zip -qry "$OLDPWD/dist/$NAME.zip" agent)
rm -rf "$(dirname "$STAGE")"
echo "已生成 dist/$NAME.zip（$(du -h "dist/$NAME.zip" | cut -f1)）"
