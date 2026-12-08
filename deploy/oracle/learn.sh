#!/usr/bin/env bash
# 매주 한 번 (darklab-learn.timer): 실제 일봉을 새로 받고, 그 위에서 policy.md 를 고쳐 써 본다.
# 좋아지면 남기고 나빠지면 되돌린다 — 판정은 research/experiments.jsonl 에 남는다.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$REPO/.venv/bin/python"
cd "$REPO"

echo "=== $(date '+%F %T') 학습 시작 ==="
# 재생은 API 키로만 LLM 을 부른다(CLI 는 호출이 무거워서). 키가 없으면 정책을 안 읽은 퀀트
# 재생이 되고, autoresearch 는 그걸 NOT_EVALUATED 로 버린다. 돌려 봐야 시간만 쓴다.
if ! "$PY" -c 'from ai_trader import config as C; raise SystemExit(0 if C.ANTHROPIC_API_KEY else 1)'; then
    echo "ANTHROPIC_API_KEY 가 없어 건너뛴다"
    exit 0
fi
"$PY" -m ai_trader.download --market kr,us --timeframes 1d
"$PY" -m ai_trader.benchmark
"$PY" -m ai_trader.autoresearch --iters 3
echo "=== $(date '+%F %T') 학습 끝 ==="
