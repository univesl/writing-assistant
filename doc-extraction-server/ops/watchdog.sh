#!/usr/bin/env bash
# doc-extraction 看门狗（crontab 每 5 分钟执行一次，另配 @reboot 开机自启）。
#
# 规则（宁可少重启，不误杀正在处理的请求）：
#   - screen 会话 doc-extract 不存在            → 立即启动
#   - 会话在，但 /api/health 连续 3 次（约 15 分钟）无响应 → 重启
#   - p2p 代理会话 p2p-doc-extract 不存在，且存在 ~/tools/start-p2p-doc-extract.sh → 启动代理
# /api/health 是 async 路由，不占业务线程池，业务繁忙时也能响应，不会因忙被误判。
# 所有动作写入 ~/logs/doc-extract-watchdog.log。
set -uo pipefail

SERVICE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SCREEN_NAME="${SCREEN_NAME:-doc-extract}"
P2P_SCREEN="${P2P_SCREEN:-p2p-doc-extract}"
P2P_START="${P2P_START:-$HOME/tools/start-p2p-doc-extract.sh}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8050/api/health}"
FAIL_LIMIT="${FAIL_LIMIT:-3}"
LOG="${WATCHDOG_LOG:-$HOME/logs/doc-extract-watchdog.log}"
STATE="/tmp/doc-extract-watchdog.$(id -u).fails"
LOCK="/tmp/doc-extract-watchdog.$(id -u).lock"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >> "$LOG"; }

exec 9>"$LOCK"
flock -n 9 || exit 0  # 上一轮还没跑完

has_screen() { screen -ls 2>/dev/null | grep -qP "^\s*\d+\.$1\s"; }

start_service() {
    log "启动服务: $1"
    (cd "$SERVICE_DIR" && SCREEN_NAME="$SCREEN_NAME" ./start-screen.sh >> "$LOG" 2>&1)
    echo 0 > "$STATE"
}

if ! has_screen "$SCREEN_NAME"; then
    start_service "screen 会话 $SCREEN_NAME 不存在"
elif curl -fsS -m 10 "$HEALTH_URL" > /dev/null 2>&1; then
    [ -s "$STATE" ] && [ "$(cat "$STATE")" != "0" ] && log "健康检查恢复正常"
    echo 0 > "$STATE"
else
    fails=$(( $(cat "$STATE" 2>/dev/null || echo 0) + 1 ))
    echo "$fails" > "$STATE"
    log "健康检查失败 第 ${fails}/${FAIL_LIMIT} 次"
    if [ "$fails" -ge "$FAIL_LIMIT" ]; then
        start_service "健康检查连续 ${fails} 次失败，重启"
    fi
fi

if ! has_screen "$P2P_SCREEN" && [ -x "$P2P_START" ]; then
    log "p2p 代理会话 $P2P_SCREEN 不存在，启动"
    "$P2P_START" >> "$LOG" 2>&1
fi
exit 0
