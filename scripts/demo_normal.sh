#!/usr/bin/env bash
# 正常导出的便捷 curl 演示：用法 ./scripts/demo_normal.sh [device_id] [date]
set -euo pipefail

BASE="${API_BASE_URL:-http://localhost:8000}"
DEVICE="${1:-DEV-1001}"
DATE="${2:-2026-12-03}"
OUT="${OUT:-/tmp/inspection_export_${DEVICE}_${DATE}.csv}"
HDR="${OUT}.headers"

URL="${BASE}/api/v1/inspections/export?device_id=${DEVICE}&date=${DATE}"
echo "GET ${URL}"
curl -sS -D "${HDR}" -o "${OUT}" \
  -w 'HTTP %{http_code} | %{size_download} bytes | %{time_total}s\n' \
  "${URL}"

echo '----- 响应头（取数库 / 重试次数 / 快照） -----'
grep -iE '^(HTTP/|content-type|content-disposition|x-export-)' "${HDR}" || true

echo "----- CSV 前 6 行 -----"
head -n 6 "${OUT}"
echo "..."
echo "完整文件: ${OUT}（$(wc -l < "${OUT}") 行）"
