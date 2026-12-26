#!/bin/bash
# 双击安装知识库组件（Elasticsearch、BGE-M3 模型、llama-cpp-python）
cd "$(dirname "$0")"
scripts/kb_setup.sh
echo
read -r -p "按回车关闭窗口" _ || true
