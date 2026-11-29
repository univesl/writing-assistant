#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [ -f .env ]; then
    set -a
    . ./.env
    set +a
fi

PYTHON_BIN="${PYTHON_BIN:-python3}"
PORT="${PORT:-8050}"
LOG_FILE="${LOG_FILE:-./doc-extract.log}"

# --no-access-log: 访问日志由应用的 [访问] 行记录（含耗时与 rid）；uvicorn 自带的那行经 p2p 代理后 IP 恒为 127.0.0.1，重复且无信息量
exec "$PYTHON_BIN" -m uvicorn app.extractor_main:app --host "${HOST:-0.0.0.0}" --port "$PORT" --no-access-log >> "$LOG_FILE" 2>&1
