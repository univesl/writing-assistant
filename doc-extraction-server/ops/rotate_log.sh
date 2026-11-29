#!/usr/bin/env bash
# 服务日志按月归档（crontab 每月 1 日凌晨执行）。
# 服务以 >> 追加方式写日志（O_APPEND），所以"复制后清空"是安全的，无需重启服务。
# 归档为 <日志名>-YYYYMM.log.gz（上个月），保留最近 KEEP 份。用法: rotate_log.sh [--dry-run]
set -euo pipefail

LOG="$(readlink -f "${SERVICE_LOG:-$HOME/logs/wa-doc-extract.log}")"
KEEP="${KEEP:-12}"
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

[ -s "$LOG" ] || { echo "日志为空或不存在: $LOG"; exit 0; }
base="${LOG%.log}"
archive="${base}-$(date -d 'yesterday' +%Y%m).log"
if [ -e "$archive.gz" ]; then
    archive="${archive%.log}-$(date +%H%M%S).log"
fi

if [ "$DRY" = 1 ]; then
    echo "[dry-run] $LOG ($(du -h "$LOG" | cut -f1)) -> $archive.gz，保留最近 $KEEP 份"
    ls -1t "${base}"-*.log.gz 2>/dev/null | tail -n +"$((KEEP + 1))" | sed 's/^/[dry-run] 将删除 /'
    exit 0
fi

cp -p "$LOG" "$archive"
: > "$LOG"
gzip -f "$archive"
ls -1t "${base}"-*.log.gz 2>/dev/null | tail -n +"$((KEEP + 1))" | xargs -r rm -f
echo "$(date '+%Y-%m-%d %H:%M:%S') 已归档 $archive.gz"
