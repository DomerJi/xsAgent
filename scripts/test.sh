#!/bin/bash
# 跑全部测试：每个测试文件单独一个进程（各自在导入时设置临时的账号库、知识库目录，放一起会互相覆盖）。
# 用法：scripts/test.sh            全部
#       scripts/test.sh kb auth    只跑 tests/test_kb.py、tests/test_auth.py
# 依赖：.venv/bin/python -m pip install -r requirements-dev.txt
cd "$(dirname "$0")/.."
PY=.venv/bin/python
"$PY" -c "import pytest" 2>/dev/null || { echo "没有安装 pytest：$PY -m pip install -r requirements-dev.txt" >&2; exit 2; }

if [ $# -gt 0 ]; then
  FILES=(); for n in "$@"; do FILES+=("tests/test_$n.py"); done
else
  FILES=(tests/test_*.py)
fi

FAILED=()
for f in "${FILES[@]}"; do
  printf '%-32s ' "$f"
  if out="$("$PY" -m pytest "$f" 2>&1)"; then
    echo "$out" | grep -E "[0-9]+ (passed|skipped)" | tail -1
  else
    echo "失败"
    echo "$out" | tail -30
    FAILED+=("$f")
  fi
done

echo
if [ ${#FAILED[@]} -eq 0 ]; then
  echo "全部通过（${#FILES[@]} 个文件）"
else
  echo "失败：${FAILED[*]}"
  exit 1
fi
