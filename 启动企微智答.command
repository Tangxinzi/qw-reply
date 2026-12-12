#!/bin/zsh
set -eu
cd "${0:A:h}"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
export QW_DATA="${QW_DATA:-$HOME/Library/Application Support/QWReply}"
export QW_PORT="${QW_PORT:-8765}"
export QW_BIND=127.0.0.1
umask 077
console="http://127.0.0.1:$QW_PORT"
if curl -fsS --max-time 2 -H 'X-QW-Console: 1' "$console/api/status" 2>/dev/null | grep -q '"synced"'; then
  echo "本地服务正在运行，管理页面 $console"
  if [[ -z "${QW_NO_BROWSER:-}" ]]; then
    open "$console"
  fi
  exit 0
fi
if ! command -v uv >/dev/null; then
  echo '需要 uv。请参阅《使用与部署.md》安装后重新打开。'
  exit 1
fi
echo "正在启动企微智答。首次启动需准备 Python 运行环境。"
echo "保持此窗口打开，按 Control+C 停止。"
if [[ -z "${QW_NO_BROWSER:-}" ]]; then
  (
    for n in {1..120}; do
      if curl -fsS --max-time 2 -H 'X-QW-Console: 1' "$console/api/status" 2>/dev/null | grep -q '"synced"'; then
        open "$console"
        exit 0
      fi
      sleep 1
    done
  ) &
fi
exec uv run --no-project --python 3.12 --with-requirements requirements.txt python -B app.py
