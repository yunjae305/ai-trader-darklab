"""114800 KODEX 인버스 전용 1분봉 ORB(시초가 돌파) 당일 단타 엔진.

설계 원칙 (실분봉 백테스트 O1/O9 검증 기반):
- 현물 ETF(114800, 매도 거래세 0%, 호가단위 1원)만 다룬다. 선물·곱버스(2X)는 다루지 않는다.
- 일봉 20일선 필터: 현재가가 전일 기준 20일 이동평균 위(코스피 약세·조정 국면)일 때만 진입한다.
  코스피 강세장에서는 자동으로 현금을 유지해 인버스 음의 복리 손실을 막는다.
- 장중 시그널(09:25~13:30 KST, 하루 최대 1회):
  09:00~09:20 시초가 레인지 고점(OR High) 돌파 + VWAP 상회 + EMA5 >= EMA15
- 청산 가드레일(5초 감시):
  손절 -1.5% / 익절 +3.0% / 15:15 KST 강제 전량 청산 (오버나잇 금지)
- 안전장치:
  실주문은 반드시 `--live` 플래그와 `.env`의 `AI_TRADER_LIVE=1`이 동시에 켜져 있을 때만 나간다.
  --budget(기본 30,000원) 상한을 절대 넘기지 않는다.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import broker as bk, config as C, data, journal

ETF_FEE_RATE = 0.00015  # 국내 ETF 위탁수수료 근사 (매도 증권거래세 0%)
DEFAULT_SYMBOL = "114800"
DEFAULT_BUDGET = 30_000.0


@dataclass
class OrbConfig:
    symbol: str = DEFAULT_SYMBOL
    budget_krw: float = DEFAULT_BUDGET
    sl_pct: float = -1.5
    tp_pct: float = 3.0
    or_end_hhmm: int = 920
    entry_start_hhmm: int = 925
    last_entry_hhmm: int = 1330
    eod_exit_hhmm: int = 1515
    max_entries_per_day: int = 1
    daily_gate: bool = True         # 현재가 > 전일 기준 20일선일 때만 진입
    poll_seconds: int = 5           # 보유 중 손절·익절·15:15 청산 감시 주기
    scan_seconds: int = 60          # 미보유 시 1분봉 ORB 스캔 주기
    alloc_fraction: float = 0.96    # 수수료·1틱 여유


@dataclass
class OrbState:
    symbol: str = DEFAULT_SYMBOL
    day: str = ""
    cash: float = DEFAULT_BUDGET
    qty: int = 0
    avg: float = 0.0
    entries_today: int = 0
    realized_today: float = 0.0
    realized_total: float = 0.0
    halted: bool = False

    @classmethod
    def path_for(cls, symbol: str) -> Path:
        return C.LAB / f"orb_{symbol}_state.json"

    @classmethod
    def load(cls, symbol: str, budget_krw: float, path: Path | None = None) -> "OrbState":
        p = path or cls.path_for(symbol)
        if not p.exists():
            return cls(symbol=symbol, day=datetime.now(data.KST).strftime("%Y-%m-%d"),
                       cash=float(budget_krw))
        raw = json.loads(p.read_text(encoding="utf-8"))
        return cls(
            symbol=str(raw.get("symbol") or symbol),
            day=str(raw.get("day") or ""),
            cash=float(raw.get("cash", budget_krw)),
            qty=int(raw.get("qty", 0)),
            avg=float(raw.get("avg", 0.0)),
            entries_today=int(raw.get("entries_today", 0)),
            realized_today=float(raw.get("realized_today", 0.0)),
            realized_total=float(raw.get("realized_total", 0.0)),
            halted=bool(raw.get("halted", False)),
        )

    def save(self, path: Path | None = None) -> None:
        p = path or self.path_for(self.symbol)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(vars(self), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)

    def roll_day(self, today: str) -> bool:
        if today == self.day:
            return False
        self.day = today
        self.entries_today = 0
        self.realized_today = 0.0
        self.halted = False
        return True

    def pnl_pct(self, price: float) -> float:
        if self.qty <= 0 or self.avg <= 0 or price <= 0:
            return 0.0
        return (price - self.avg) / self.avg * 100.0


def fetch_today_1m(feed: data.TossFeed, symbol: str, today: str | None = None) -> list[dict]:
    """토스 OpenAPI에서 당일(KST) 1분봉 전체를 시간순으로 수집한다."""
    today = today or datetime.now(data.KST).strftime("%Y-%m-%d")
    bars: dict[str, dict] = {}
    before = None
    for _ in range(4):  # 하루 최대 390봉 → 200봉 × 2~3페이지면 충분
        params = {"symbol": symbol, "interval": "1m", "adjusted": "true", "count": 200}
        if before:
            params["before"] = before
        body = feed._get("/api/v1/candles", **params)
        node = body.get("result", body)
        node = node if isinstance(node, dict) else {}
        rows = node.get("candles") or []
        if not rows:
            break
        reached_prev_day = False
        for row in rows:
            ts = str(row.get("timestamp") or row.get("date") or "")
            close = row.get("close", row.get("closePrice"))
            if not ts or close is None:
                continue
            day = ts[:10]
            if day < today:
                reached_prev_day = True
                continue
            if day != today:
                continue
            hhmm = int(ts[11:13]) * 100 + int(ts[14:16])
            bars[ts] = {
                "ts": ts[:19], "day": day, "hhmm": hhmm,
                "open": float(row.get("open", row.get("openPrice", close))),
                "high": float(row.get("high", row.get("highPrice", close))),
                "low": float(row.get("low", row.get("lowPrice", close))),
                "close": float(close),
                "volume": float(row.get("volume", 0) or 0),
            }
        before = node.get("nextBefore")
        if reached_prev_day or not before:
            break
    return sorted(bars.values(), key=lambda x: x["ts"])


def daily_ma20(feed: data.TossFeed, symbol: str, today: str | None = None) -> float | None:
    """전일까지 완성된 최근 20거래일 종가 평균(미래 정보·당일 미완성봉 제외)."""
    today = today or datetime.now(data.KST).strftime("%Y-%m-%d")
    rows = feed.candles(symbol, 30)
    completed = [float(b["close"]) for b in rows
                 if str(b.get("date") or "")[:10] < today and float(b.get("close") or 0) > 0]
    if len(completed) < 20:
        return None
    return round(sum(completed[-20:]) / 20.0, 2)


def compute_indicators(bars_1m: list[dict], or_end_hhmm: int = 920) -> dict:
    """당일 1분봉에서 ORB 고가/저가, VWAP, EMA5, EMA15를 계산한다."""
    if not bars_1m:
        return {"ready": False, "reason": "당일 1분봉 없음"}
    cum_pv, cum_v = 0.0, 0.0
    or_hi, or_lo, has_or = 0.0, float("inf"), False
    ema5 = ema15 = None
    for b in bars_1m:
        tp = (b["high"] + b["low"] + b["close"]) / 3.0
        v = max(float(b["volume"]), 1.0)
        cum_pv += tp * v
        cum_v += v
        if b["hhmm"] <= or_end_hhmm:
            or_hi = max(or_hi, b["high"])
            or_lo = min(or_lo, b["low"])
            has_or = True
        c = b["close"]
        ema5 = c if ema5 is None else (c * (2 / 6) + ema5 * (4 / 6))
        ema15 = c if ema15 is None else (c * (2 / 16) + ema15 * (14 / 16))
    last = bars_1m[-1]
    return {
        "ready": has_or and len(bars_1m) >= 5,
        "bars": len(bars_1m),
        "last_ts": last["ts"],
        "hhmm": last["hhmm"],
        "close": last["close"],
        "vwap": round(cum_pv / cum_v, 2) if cum_v > 0 else last["close"],
        "or_hi": or_hi if has_or else None,
        "or_lo": or_lo if has_or else None,
        "ema5": round(ema5, 2) if ema5 is not None else None,
        "ema15": round(ema15, 2) if ema15 is not None else None,
    }


def decide_action(state: OrbState, ind: dict, live_price: float,
                  dma20: float | None, cfg: OrbConfig, now_hhmm: int) -> dict:
    """순수 결정론적 ORB 진입/청산 판단."""
    px = float(live_price or ind.get("close") or 0.0)
    if px <= 0:
        return {"action": "HOLD", "reason": "시세 없음"}

    # 1) 보유 중: 청산 규칙이 최우선 (15:15 강제청산 / 손절 / 익절)
    if state.qty > 0:
        pnl = state.pnl_pct(px)
        if now_hhmm >= cfg.eod_exit_hhmm:
            return {"action": "SELL", "kind": "eod_flat", "qty": state.qty, "price": px,
                    "pnl_pct": round(pnl, 2),
                    "reason": f"장마감 전 전량 청산 ({now_hhmm:04d} ≥ {cfg.eod_exit_hhmm:04d}, 손익 {pnl:+.2f}%)"}
        if pnl <= -abs(cfg.sl_pct):
            return {"action": "SELL", "kind": "stop_loss", "qty": state.qty, "price": px,
                    "pnl_pct": round(pnl, 2),
                    "reason": f"단타 손절 {cfg.sl_pct:+.1f}% 도달 (현재 {pnl:+.2f}%)"}
        if pnl >= abs(cfg.tp_pct):
            return {"action": "SELL", "kind": "take_profit", "qty": state.qty, "price": px,
                    "pnl_pct": round(pnl, 2),
                    "reason": f"단타 익절 +{abs(cfg.tp_pct):.1f}% 도달 (현재 {pnl:+.2f}%)"}
        return {"action": "HOLD", "pnl_pct": round(pnl, 2),
                "reason": f"보유 감시 중 ({state.qty}주 · 평단 {state.avg:,.0f}원 · 현재 {px:,.0f}원 · {pnl:+.2f}%)"}

    # 2) 미보유: 진입 시간·횟수·킬스위치·일봉 20일선·ORB 조건 검사
    if state.halted:
        return {"action": "HOLD", "reason": "당일 손실 한도로 진입 중단"}
    if state.entries_today >= cfg.max_entries_per_day:
        return {"action": "HOLD", "reason": f"당일 최대 진입 횟수({cfg.max_entries_per_day}회) 완료"}
    if now_hhmm < cfg.entry_start_hhmm:
        return {"action": "HOLD", "reason": f"시초가 레인지 형성 중 ({now_hhmm:04d} < {cfg.entry_start_hhmm:04d})"}
    if now_hhmm > cfg.last_entry_hhmm:
        return {"action": "HOLD", "reason": f"신규 진입 마감 ({now_hhmm:04d} > {cfg.last_entry_hhmm:04d})"}
    if not ind.get("ready"):
        return {"action": "HOLD", "reason": ind.get("reason") or "1분봉 준비 미완료"}
    if cfg.daily_gate:
        if dma20 is None:
            return {"action": "HOLD", "reason": "일봉 20일선 데이터 부족 — 진입 보류"}
        if px <= dma20:
            return {"action": "HOLD",
                    "reason": f"코스피 강세 구간 (현재가 {px:,.0f}원 ≤ 20일선 {dma20:,.1f}원) — 인버스 관망"}

    or_hi, vwap, ema5, ema15 = ind["or_hi"], ind["vwap"], ind["ema5"], ind["ema15"]
    if px > or_hi and px > vwap and ema5 >= ema15:
        return {
            "action": "BUY", "kind": "orb_breakout", "price": px,
            "reason": (f"ORB 돌파: 현재가 {px:,.0f} > OR고가 {or_hi:,.0f} · VWAP {vwap:,.1f}↑ · "
                       f"EMA5({ema5:,.1f})≥EMA15({ema15:,.1f}) · 20일선({dma20})↑"),
        }
    return {
        "action": "HOLD",
        "reason": f"대기: 현재가 {px:,.0f} / OR고가 {or_hi:,.0f} / VWAP {vwap:,.1f} / EMA5 {ema5:,.1f} vs EMA15 {ema15:,.1f}",
    }


def orderbook_top(feed: data.TossFeed, symbol: str) -> tuple[float, float]:
    """최우선 매수호가(bid1)와 매도호가(ask1)를 읽는다. 실패하면 (0, 0)."""
    try:
        body = feed._get("/api/v1/orderbook", symbol=symbol)
        node = body.get("result", body) if isinstance(body, dict) else {}
        bids = node.get("bids") or []
        asks = node.get("asks") or []
        bid1 = float(bids[0]["price"]) if bids else 0.0
        ask1 = float(asks[0]["price"]) if asks else 0.0
        return bid1, ask1
    except Exception:
        return 0.0, 0.0


def execute_order(state: OrbState, decision: dict, cfg: OrbConfig, *,
                  live: bool, feed: data.TossFeed | None = None,
                  venue: bk.TossKrVenue | None = None,
                  state_path: Path | None = None) -> dict:
    """모의 또는 실계좌(이중 잠금)로 주문을 집행하고 장부를 갱신한다."""
    action = decision["action"]
    if action not in ("BUY", "SELL"):
        return {"status": "NOOP", **decision}

    # 실주문 이중 잠금: --live 플래그와 AI_TRADER_LIVE=1 둘 다 켜져야만 나간다.
    real_send = bool(live and C.LIVE_TRADING)
    if live and not C.LIVE_TRADING:
        return {"status": "BLOCKED", "reason": "AI_TRADER_LIVE != 1 (실주문 차단 상태)", **decision}

    px = float(decision["price"])
    bid1, ask1 = orderbook_top(feed, cfg.symbol) if feed is not None else (0.0, 0.0)

    if action == "BUY":
        # 즉시 체결 가능성을 높이기 위해 매도1호가(없으면 +1원) 지정가 사용
        limit_px = ask1 if ask1 > 0 else (math.ceil(px) + 1)
        budget = min(state.cash, cfg.budget_krw) * cfg.alloc_fraction
        if real_send and venue is not None:
            acct_cash = venue.cash()
            budget = min(budget, acct_cash * cfg.alloc_fraction)
        qty = int(budget // (limit_px * (1 + ETF_FEE_RATE)))
        if qty <= 0:
            return {"status": "REJECTED", "reason": f"주문 가능 수량 0주 (예산 {budget:,.0f}원, 가격 {limit_px:,.0f}원)", **decision}
        if real_send:
            assert venue is not None
            sent = venue.send(cfg.symbol, "BUY", qty, limit_px)
            conf = venue.confirm(sent, cfg.symbol, qty, limit_px)
            filled_qty = int(conf.get("filled_qty") or 0)
            fill_px = float(conf.get("fill_price") or limit_px)
            status = conf.get("state") or "UNKNOWN"
            ord_no = sent.get("ord_no")
        else:
            filled_qty, fill_px, status, ord_no = qty, limit_px, "FILLED", None

        if filled_qty > 0:
            cost = filled_qty * fill_px * (1 + ETF_FEE_RATE)
            state.cash = max(0.0, state.cash - cost)
            state.qty += filled_qty
            state.avg = fill_px
            state.entries_today += 1
            state.save(state_path)
        rec = {
            "symbol": cfg.symbol, "action": "BUY", "mode": "live" if real_send else "paper",
            "strategy": "intraday_orb", "kind": decision.get("kind"),
            "quantity": qty, "filled_qty": filled_qty, "price": fill_px,
            "amount": round(filled_qty * fill_px * (1 + ETF_FEE_RATE)),
            "status": status, "order_no": ord_no, "reason": decision.get("reason", ""),
        }
        journal.jot("orb_decisions", rec)
        return rec

    # SELL: 매수1호가(없으면 -1원) 지정가 전량 청산
    limit_px = bid1 if bid1 > 0 else max(1.0, math.floor(px) - 1)
    qty = int(state.qty)
    if qty <= 0:
        return {"status": "REJECTED", "reason": "보유 수량 없음", **decision}
    if real_send:
        assert venue is not None
        sent = venue.send(cfg.symbol, "SELL", qty, limit_px)
        conf = venue.confirm(sent, cfg.symbol, qty, limit_px)
        filled_qty = int(conf.get("filled_qty") or 0)
        fill_px = float(conf.get("fill_price") or limit_px)
        status = conf.get("state") or "UNKNOWN"
        ord_no = sent.get("ord_no")
    else:
        filled_qty, fill_px, status, ord_no = qty, limit_px, "FILLED", None

    realized = 0.0
    if filled_qty > 0:
        proceeds = filled_qty * fill_px * (1 - ETF_FEE_RATE)
        cost_basis = filled_qty * state.avg * (1 + ETF_FEE_RATE)
        realized = proceeds - cost_basis
        state.cash += proceeds
        state.qty = max(0, state.qty - filled_qty)
        if state.qty == 0:
            state.avg = 0.0
        state.realized_today += realized
        state.realized_total += realized
        if cfg.budget_krw > 0 and (state.realized_today / cfg.budget_krw * 100.0) <= -3.0:
            state.halted = True
        state.save(state_path)
    rec = {
        "symbol": cfg.symbol, "action": "SELL", "mode": "live" if real_send else "paper",
        "strategy": "intraday_orb", "kind": decision.get("kind"),
        "quantity": qty, "filled_qty": filled_qty, "price": fill_px,
        "amount": round(filled_qty * fill_px * (1 - ETF_FEE_RATE)),
        "realized_pnl": round(realized), "status": status, "order_no": ord_no,
        "reason": decision.get("reason", ""),
    }
    journal.jot("orb_decisions", rec)
    return rec


def run_step(state: OrbState, feed: data.TossFeed, cfg: OrbConfig, *,
             live: bool = False, venue: bk.TossKrVenue | None = None,
             state_path: Path | None = None) -> dict:
    """1회 관측 → 판단 → 집행 → 기록."""
    now = datetime.now(data.KST)
    today = now.strftime("%Y-%m-%d")
    now_hhmm = now.hour * 100 + now.minute
    state.roll_day(today)

    live_px = feed.price(cfg.symbol)
    bars_1m = fetch_today_1m(feed, cfg.symbol, today=today)
    ind = compute_indicators(bars_1m, or_end_hhmm=cfg.or_end_hhmm)
    dma20 = daily_ma20(feed, cfg.symbol, today=today)
    decision = decide_action(state, ind, live_px, dma20, cfg, now_hhmm)
    exec_res = execute_order(state, decision, cfg, live=live, feed=feed,
                             venue=venue, state_path=state_path)
    equity = round(state.cash + state.qty * (live_px or state.avg))
    out = {
        "symbol": cfg.symbol, "mode": "live" if (live and C.LIVE_TRADING) else "paper",
        "hhmm": now_hhmm, "price": live_px, "dma20": dma20,
        "indicators": ind, "decision": decision, "execution": exec_res,
        "cash": round(state.cash), "qty": state.qty, "avg": state.avg,
        "equity": equity, "entries_today": state.entries_today,
        "realized_today": round(state.realized_today), "halted": state.halted,
    }
    journal.jot("orb_cycles", {
        "symbol": cfg.symbol, "mode": out["mode"], "price": live_px, "dma20": dma20,
        "or_hi": ind.get("or_hi"), "vwap": ind.get("vwap"),
        "action": decision["action"], "reason": decision.get("reason", ""),
        "status": exec_res.get("status"), "qty": state.qty, "equity": equity,
    })
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ai_trader.intraday_orb",
                                 description="114800 KODEX 인버스 1분봉 ORB 당일 단타 엔진")
    ap.add_argument("--symbol", default=os.getenv("AI_TRADER_ORB_SYMBOL", DEFAULT_SYMBOL))
    ap.add_argument("--budget", type=float, default=float(os.getenv("AI_TRADER_ORB_BUDGET", str(DEFAULT_BUDGET))))
    ap.add_argument("--sl", type=float, default=float(os.getenv("AI_TRADER_ORB_SL_PCT", "-1.5")))
    ap.add_argument("--tp", type=float, default=float(os.getenv("AI_TRADER_ORB_TP_PCT", "3.0")))
    ap.add_argument("--live", action="store_true", help="실계좌 주문 (AI_TRADER_LIVE=1 동시 필요)")
    ap.add_argument("--paper", action="store_true", help="모의 단타 (기본값)")
    ap.add_argument("--once", action="store_true", help="1회만 스캔 후 종료")
    ap.add_argument("--no-daily-gate", action="store_true", help="일봉 20일선 필터 끄기 (비권장)")
    args = ap.parse_args(argv)

    live = bool(args.live and not args.paper)
    if live and not C.LIVE_TRADING:
        print("[orb] 차단 — --live 실행에는 .env 또는 환경변수 AI_TRADER_LIVE=1 이 필요합니다.")
        return 1

    cfg = OrbConfig(
        symbol=args.symbol, budget_krw=args.budget,
        sl_pct=-abs(args.sl), tp_pct=abs(args.tp),
        daily_gate=not args.no_daily_gate,
    )
    feed = data.TossFeed()
    venue = bk.TossKrVenue() if live else None
    state = OrbState.load(cfg.symbol, cfg.budget_krw)
    print(f"[orb] symbol={cfg.symbol} mode={'LIVE' if live else 'PAPER'} "
          f"budget={cfg.budget_krw:,.0f}원 SL={cfg.sl_pct:+.1f}% TP=+{cfg.tp_pct:.1f}% "
          f"EOD={cfg.eod_exit_hhmm} daily_gate={cfg.daily_gate}", flush=True)

    while True:
        if not args.once and not feed.is_open("KR"):
            print(f"[orb] {datetime.now(data.KST):%H:%M:%S} KRX 장 마감 — 60초 대기", flush=True)
            time.sleep(60)
            continue
        try:
            res = run_step(state, feed, cfg, live=live, venue=venue)
            d = res["decision"]
            print(f"[orb] {datetime.now(data.KST):%H:%M:%S} {cfg.symbol} "
                  f"{res['price']:,.0f}원 (20MA {res['dma20']}) | "
                  f"{d['action']} ({res['execution'].get('status')}) | "
                  f"보유 {res['qty']}주 · 자산 {res['equity']:,}원 | {d['reason']}", flush=True)
        except Exception as exc:
            journal.jot("incidents", {"kind": "orb_error", "detail": f"{type(exc).__name__}: {str(exc)[:200]}"})
            print(f"[orb] 오류 — {type(exc).__name__}: {exc}", flush=True)
        if args.once:
            return 0
        time.sleep(cfg.poll_seconds if state.qty > 0 else cfg.scan_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
