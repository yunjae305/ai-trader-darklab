#!/usr/bin/env bash
# 국장 3만원 114800 KODEX 인버스 1분봉 ORB 당일 단타 런처
# 기본값은 모의(--paper)입니다. 실주문은 반드시:
#   AI_TRADER_LIVE=1 ./scripts/run_kr_114800.sh --live
set -euo pipefail
cd "$(dirname "$0")/.."

MODE_FLAG="--paper"
EXTRA_ARGS=()
for arg in "$@"; do
  if [[ "$arg" == "--live" ]]; then
    MODE_FLAG="--live"
  else
    EXTRA_ARGS+=("$arg")
  fi
done

exec .venv/bin/python -u -m ai_trader.intraday_orb \
  --symbol 114800 \
  --budget 30000 \
  --sl -1.5 \
  --tp 3.0 \
  "$MODE_FLAG" \
  "${EXTRA_ARGS[@]}"
