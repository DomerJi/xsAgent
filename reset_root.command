#!/bin/bash
# 双击重设超级管理员（root）密码——忘记密码时使用，只能在这台电脑上运行。
cd "$(dirname "$0")"
.venv/bin/python -m meagent.migrate
.venv/bin/python -m meagent.auth.reset_root
echo
read -r -p "按回车关闭窗口" _ || true
