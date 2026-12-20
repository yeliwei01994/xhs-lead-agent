#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"

if [[ ! -f "config.json" ]]; then
  cp config.example.json config.json
  echo "已生成 config.json，请先填入 deepseek.api_key 或设置环境变量 DEEPSEEK_API_KEY 后再运行。"
  exit 0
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

MODE="${1:-mac}"
echo "启动本地线索看板: http://127.0.0.1:8765"
python3 -m xhs_agent.dashboard --config config.json >/dev/null 2>&1 &
DASHBOARD_PID=$!
trap 'kill "$DASHBOARD_PID" 2>/dev/null || true' EXIT

echo "开始执行小红书获客任务 (模式: $MODE)..."
python3 -m xhs_agent.runner --config config.json --mode "$MODE"
echo "本次任务结束。按 Ctrl+C 关闭本地线索看板，或在浏览器查看 http://127.0.0.1:8765"
wait "$DASHBOARD_PID"
