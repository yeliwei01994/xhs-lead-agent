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

python3 -m xhs_agent.dashboard --config config.json --host 0.0.0.0 --port 8765 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null || true' EXIT INT TERM

for _ in 1 2 3 4 5 6 7 8 9 10; do
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "总控台启动失败（可能端口 8765 已被其他实例占用），请先关闭旧窗口后重试。"
    wait "$SERVER_PID" || true
    exit 1
  fi
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/config', timeout=1)" >/dev/null 2>&1; then
    LAN_IP="$(python3 -c 'from xhs_agent.dashboard import detect_lan_ips; ips = detect_lan_ips(); print(ips[0] if ips else "")' 2>/dev/null || true)"
    echo "===================================================="
    echo "本机访问：http://127.0.0.1:8765"
    if [[ -n "$LAN_IP" ]]; then
      echo "Windows 同局域网访问：http://${LAN_IP}:8765"
    fi
    echo "提示：在 Windows 浏览器打开上面的局域网地址即可看数据和控制；"
    echo "      Mac 端可关闭总控台标签页，让浏览器全屏刷小红书/抖音。"
    echo "===================================================="
    open "http://127.0.0.1:8765"
    break
  fi
  sleep 0.3
done

wait "$SERVER_PID"
