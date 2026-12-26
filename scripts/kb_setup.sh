#!/bin/bash
# 安装知识库组件（只需要一次，大约 3.6 GB）：
#   - Elasticsearch 8.19（Intel / Apple 芯片的 Mac 各自下载对应版本），校验 sha512
#   - BGE-M3 向量模型、Gemma 3 4B 本地问答模型（GGUF，从 ModelScope 下载），校验 sha256
#   - llama-cpp-python（本机编译，用来在本地计算向量和本地回答）
set -e
cd "$(dirname "$0")/.."
ES_VERSION="8.19.21"
MODEL_FILE="bge-m3-Q8_0.gguf"
PY=".venv/bin/python"
[ -x "$PY" ] || { echo "请先运行 start.command 创建运行环境"; exit 1; }
mkdir -p vendor/models

if [ ! -x vendor/elasticsearch/bin/elasticsearch ]; then
  case "$(uname -m)" in
    arm64) ARCH="aarch64" ;;
    *) ARCH="x86_64" ;;
  esac
  URL="https://artifacts.elastic.co/downloads/elasticsearch/elasticsearch-$ES_VERSION-darwin-$ARCH.tar.gz"
  echo "下载 Elasticsearch $ES_VERSION（约 440 MB）..."
  curl -fL --retry 3 -o vendor/es.tar.gz "$URL"
  curl -fsSL -o vendor/es.sha512 "$URL.sha512"
  (cd vendor && echo "$(cut -d' ' -f1 es.sha512)  es.tar.gz" | shasum -a 512 -c -)
  tar xzf vendor/es.tar.gz -C vendor
  rm -rf vendor/elasticsearch vendor/es.tar.gz vendor/es.sha512
  mv "vendor/elasticsearch-$ES_VERSION" vendor/elasticsearch
  xattr -dr com.apple.quarantine vendor/elasticsearch 2>/dev/null || true
fi
echo "Elasticsearch：已安装"

# 用法：fetch_model <ModelScope 仓库> <文件名> <说明>
fetch_model() {
  local repo="$1" file="$2" label="$3"
  [ -f "vendor/models/$file" ] && { echo "$label：已下载"; return; }
  echo "下载 $label..."
  curl -fL --retry 3 -o "vendor/models/$file.part" "https://www.modelscope.cn/models/$repo/resolve/master/$file"
  local expect got
  expect="$(curl -fsSL "https://www.modelscope.cn/api/v1/models/$repo/repo/files?Recursive=true" \
    | "$PY" -c "import json,sys;print(next(f['Sha256'] for f in json.load(sys.stdin)['Data']['Files'] if f['Name']=='$file'))")"
  got="$(shasum -a 256 "vendor/models/$file.part" | cut -d' ' -f1)"
  if [ "$expect" != "$got" ]; then
    rm -f "vendor/models/$file.part"
    echo "$file 校验失败，请重新运行" >&2
    exit 1
  fi
  mv "vendor/models/$file.part" "vendor/models/$file"
  echo "$label：已下载"
}

fetch_model gpustack/bge-m3-GGUF "$MODEL_FILE" "BGE-M3 向量模型（约 630 MB）"
fetch_model unsloth/gemma-3-4b-it-GGUF gemma-3-4b-it-Q4_K_M.gguf "本地问答模型 Gemma 3 4B（约 2.5 GB，云端模型拒答时兜底）"

if ! "$PY" -c "import llama_cpp" 2>/dev/null; then
  echo "编译 llama-cpp-python（需要 Xcode 命令行工具和 cmake，大约 5～15 分钟）..."
  if command -v uv >/dev/null 2>&1; then
    CMAKE_ARGS="-DGGML_METAL=OFF" uv pip install --python "$PY" llama-cpp-python
  else
    CMAKE_ARGS="-DGGML_METAL=OFF" "$PY" -m pip install llama-cpp-python
  fi
fi
echo "llama-cpp-python：已安装"

scripts/kb_services.sh start
echo
echo "知识库组件已就绪。把文件放进 meKnowledge 后，用管理员账号在网页里点“更新知识库”，或运行 kb_update.command。"
