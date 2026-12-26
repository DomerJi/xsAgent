#!/bin/bash
# 双击重新建立知识库（重新解析全部文件；完成前旧索引照常可用）。需要管理员账号。
cd "$(dirname "$0")"
scripts/kb_services.sh start || true
.venv/bin/python -m meagent.kb rebuild
echo
read -r -p "按回车关闭窗口" _ || true
