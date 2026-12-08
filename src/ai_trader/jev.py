"""JEV(TypeSafe 결정 모델) — 지금은 기록만 한다. 주문을 내지 않는다 (사용자 결정, 2026-12-08).

감시 중 1분마다 보유 종목을 '지금 팔까, 들고 갈까' 묻고, 답과 그때 가격을 research/jev.jsonl 에 남긴다.
JEV 는 주식에서 검증된 적이 없다. 1~2주 기록으로 그 확률이 실제 30분 뒤 가격을 맞히는지 본 뒤에
매도 타이밍에만 쓸지 정한다. 그 전까지 이 모듈은 장부와 주문을 건드리지 않는다.

    python -m ai_trader.jev        # 기록 채점: 매도 확률 구간별 30분 뒤 실제 등락
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

import requests

from . import config as C, data, journal

URL = "https://api.typesafe.ai/v1/systemone"
TIMEOUT = 3          # 늦은 답은 버린다 — 감시 스레드가 그동안 손절을 못 본다
SLACK_MIN = 10       # 30분 뒤 기록이 이만큼 넘게 늦으면(밤사이·매도) 채점하지 않는다


def question(symbol: str) -> dict:
    h = C.JEV_HORIZON_MIN
    return {
        "type": "choice",
        "instructions": (f"We hold {symbol} (state.holdings[\"{symbol}\"]). Sell it now at market, "
                         f"or keep holding for at least the next {h} minutes? A sale we later buy back "
                         "costs about 0.2%."),
        "criteria": {
            "sell": (f"The price is more likely to be lower {h} minutes from now, or what the position "
                     "was bought for (bought_because) has broken (wrong_if has happened)."),
            "keep": (f"The price is more likely to hold or rise over the next {h} minutes, and what the "
                     "position was bought for still holds."),
        },
    }


def shadow(snapshot: dict, feed, prices: dict[str, float]) -> list[dict]:
    """열린 시장의 보유마다 JEV 에게 묻고 기록한다. 키가 없거나 실시세가 아니면 부르지 않는다."""
    if not C.TYPESAFE_API_KEY or not hasattr(feed, "session_bars"):
        return []
    holdings = {}
    for p in snapshot["positions"]:
        sym = p["symbol"]
        if not prices.get(sym):
            continue
        bars = feed.session_bars(sym)
        holdings[sym] = {
            "market": C.market_of(sym), "last": prices[sym], "avg_price": p["avg_price"],
            "pnl_pct": p["unrealized_pct"], "intraday": data.intraday(bars),
            "closes_1m": " ".join(f"{b['close']:g}" for b in bars[-30:]),   # 과거→최신
            "bought_because": p.get("bought_because", ""), "wrong_if": p.get("wrong_if", ""),
        }
    if not holdings:
        return []
    started = time.time()
    r = requests.post(URL, json={"model": C.JEV_MODEL,
                                 "state": {"horizon_minutes": C.JEV_HORIZON_MIN, "holdings": holdings},
                                 "questions": {s: question(s) for s in holdings}},
                      headers={"Authorization": f"Bearer {C.TYPESAFE_API_KEY}"}, timeout=TIMEOUT)
    r.raise_for_status()
    body = r.json()
    ms = round((time.time() - started) * 1000)
    out = []
    for sym, ans in (body.get("answers") or {}).items():
        if sym in holdings:
            out.append(journal.jot("jev", {
                "symbol": sym, "price": prices[sym], "choice": ans.get("choice"),
                "p_sell": (ans.get("probabilities") or {}).get("sell"),
                "confidence": ans.get("confidence"), "model": body.get("model"), "latency_ms": ms,
                "input_tokens": (body.get("usage") or {}).get("input_tokens")}))
    return out


def report(rows: list[dict], horizon: int | None = None) -> dict:
    """매도 확률 구간마다, 그 답 뒤 horizon 분의 실제 등락. fell = 실제로 내린 횟수."""
    horizon = horizon or C.JEV_HORIZON_MIN
    buckets: dict[str, list[float]] = {"sell>=0.6": [], "0.4~0.6": [], "sell<0.4": []}
    by_sym: dict[str, list[tuple[datetime, dict]]] = {}
    for r in rows:
        if r.get("p_sell") is not None and r.get("price"):
            by_sym.setdefault(r["symbol"], []).append((datetime.fromisoformat(r["ts"]), r))
    for seq in by_sym.values():
        seq.sort(key=lambda x: x[0])
        for i, (t, r) in enumerate(seq):
            due = t + timedelta(minutes=horizon)
            later = next((x for u, x in seq[i + 1:] if u >= due), None)
            if later is None or datetime.fromisoformat(later["ts"]) > due + timedelta(minutes=SLACK_MIN):
                continue
            fwd = (later["price"] - r["price"]) / r["price"] * 100
            key = "sell>=0.6" if r["p_sell"] >= 0.6 else "sell<0.4" if r["p_sell"] < 0.4 else "0.4~0.6"
            buckets[key].append(fwd)
    return {k: {"n": len(v), "avg_fwd_pct": round(sum(v) / len(v), 2) if v else None,
                "fell": sum(1 for x in v if x < 0)} for k, v in buckets.items()}


def main() -> int:
    rows = journal.read("jev")
    print(f"[jev] 기록 {len(rows)}건 · {C.JEV_HORIZON_MIN}분 뒤 실제 등락 (매도 확률 구간별)")
    print(json.dumps(report(rows), ensure_ascii=False, indent=2))
    print("[jev] 매도 확률이 높을수록 avg_fwd_pct 가 낮고 fell 비율이 높아야 쓸모가 있다.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
