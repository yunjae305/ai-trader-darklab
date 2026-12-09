#!/usr/bin/env bash
# 미장 3만원(~$21) 소수점 V1 정규장 전용 런처 (독립 장부 lab/us_30k_state.json)
# 기본값은 모의(--paper --live-data)입니다. 실주문은 반드시:
#   AI_TRADER_LIVE=1 ./scripts/run_us_30k.sh --live
# 주의: 토스 소수점 매수는 미국 정규장(23:30~06:00 KST)에만 가능합니다.
set -euo pipefail
cd "$(dirname "$0")/.."

export AI_TRADER_UNIVERSE="AAPL,MSFT,NVDA,AMZN,GOOGL,META,TSLA,AVGO,JPM,V,LLY,MA,COST,WMT,XOM,JNJ,PG,NFLX,AMD,ORCL"
export AI_TRADER_BENCHMARK="^GSPC"
export AI_TRADER_START_CASH="30000"
export AI_TRADER_MAX_BUDGET_KRW="30000"
export AI_TRADER_MAX_POSITION_PCT="0.45"
export AI_TRADER_CYCLE_SECONDS="600"
export AI_TRADER_STATE="$PWD/lab/us_30k_state.json"

MODE_FLAGS=("--paper" "--live-data")
EXTRA_ARGS=()
for arg in "$@"; do
  if [[ "$arg" == "--live" ]]; then
    MODE_FLAGS=("--live" "--live-data")
  else
    EXTRA_ARGS+=("$arg")
  fi
done

exec .venv/bin/python -u -m ai_trader.loop "${MODE_FLAGS[@]}" "${EXTRA_ARGS[@]}"
