#!/bin/bash
# macOS：在访达里双击即可关闭服务（第一次如被拦截：右键 → 打开）。
cd "$(dirname "$0")" && scripts/stop.sh
sleep 2
