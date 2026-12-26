#!/bin/bash
# 双击导出代码和配置（不含 vendor 和运行环境），用来移植到另一台电脑
cd "$(dirname "$0")"
scripts/export.sh "$@"
echo; read -n 1 -s -r -p "按任意键关闭"
