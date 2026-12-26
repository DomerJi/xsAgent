#!/bin/bash
# 双击增量更新知识库（只处理新增、修改、删除的文件；还没有建过索引时自动首次建立）。需要管理员账号。
cd "$(dirname "$0")"
scripts/kb_services.sh start || true
.venv/bin/python -m meagent.kb update
echo
read -r -p "按回车关闭窗口" _ || true
