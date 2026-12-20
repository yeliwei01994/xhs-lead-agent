#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"

if [[ ! -f "config.json" ]]; then
  cp config.example.json config.json
  echo "已生成 config.json，请先填入 deepseek.api_key 或设置环境变量 DEEPSEEK_API_KEY 后再启动真实任务。"
fi

# 首次运行或 Swift 源文件更新时编译
if [[ "$(uname -s)" == "Darwin" ]]; then
  mkdir -p scripts/bin
  if [[ -f "scripts/mac_ocr.swift" && ( ! -x "scripts/bin/mac_ocr" || "scripts/mac_ocr.swift" -nt "scripts/bin/mac_ocr" ) ]]; then
    echo "正在编译 macOS 原生文字识别组件 (Apple Vision OCR)..."
    swiftc -O scripts/mac_ocr.swift -o scripts/bin/mac_ocr
  fi
  if [[ -f "scripts/mac_input.swift" && ( ! -x "scripts/bin/mac_input" || "scripts/mac_input.swift" -nt "scripts/bin/mac_input" ) ]]; then
    echo "正在编译 macOS 原生操作组件 (CoreGraphics)..."
    swiftc -O scripts/mac_input.swift -o scripts/bin/mac_input
  fi
fi

if python3 -c "import socket, sys; s=socket.socket(); rc=s.connect_ex(('127.0.0.1', 8765)); s.close(); sys.exit(0 if rc == 0 else 1)" 2>/dev/null; then
  echo "端口 8765 已被其他实例占用，请先关闭旧总控台窗口后重试。"
  exit 1
fi

python3 -m xhs_agent.dashboard --config config.json --host 127.0.0.1 --port 8765 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT INT TERM

for _ in 1 2 3 4 5 6 7 8 9 10; do
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "总控台启动失败（可能端口 8765 已被其他实例占用），请先关闭旧窗口后重试。"
    wait "$SERVER_PID" || true
    exit 1
  fi
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/config', timeout=1)" >/dev/null 2>&1; then
    open "http://127.0.0.1:8765"
    break
  fi
  sleep 0.3
done

wait "$SERVER_PID"
