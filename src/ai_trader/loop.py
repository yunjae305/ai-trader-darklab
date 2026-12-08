"""다크랩 러너. 사람이 보지 않아도 돌고, 하나가 실패해도 서지 않는다."""
from __future__ import annotations

import argparse
import time
import traceback

from . import brain, broker as bk, config as C, correlation, data, jev, journal


def recent_history(feed, limit: int = 12, symbols: list[str] | None = None) -> list[dict]:
    """과거 판단 + 그 뒤 실제로 가격이 어떻게 됐는지. 이것이 학습 신호다."""
    out = []
    for rec in journal.read("decisions", limit=limit * 3):
        # LLM 이 내지 않은 기록(스텁·퀀트 대역·손절 가드레일)을 '과거 내 판단'으로 먹이지 않는다
        if not brain.is_ai(rec.get("brain")):
            continue
        sym = rec.get("symbol")
        if symbols is not None and sym not in symbols:
            continue
        then = rec.get("price") or 0
        now = feed.price(sym) if sym else 0
        out.append({
            "ts": rec.get("ts"), "symbol": sym, "action": rec.get("action"),
            "sleeve": rec.get("sleeve"), "quantity": rec.get("quantity"),
            "reason": rec.get("reason"),
            "price_then": then, "price_now": round(now, 1),
            "move_since_pct": round((now - then) / then * 100, 2) if then else None,
            "executed": rec.get("status"),
            # 거부 사유를 빼면 LLM 은 '왜 안 됐나'를 추측으로 메운다. 실제로
            # 계좌 오류(RC5006)를 수량 문제로 오인해 네 사이클을 태웠다.
            "rejected_reason": rec.get("reason_rejected"),
        })
    return out[-limit:]


def held_correlation(broker, feed, symbols: list[str] | None = None) -> dict:
    """보유 종목끼리 같이 움직이는가. 종목 수가 아니라 덩어리 수가 실제 분산이다.

    막지 않는다 — brain 에게 보여주기만 한다. 무엇을 살지는 brain 이 정한다.
    """
    held = [s for s in broker.positions if symbols is None or s in symbols]
    if len(held) < 2:
        return {"symbols": len(held), "note": "보유 2종목 미만 — 상관관계 없음"}
    try:
        series = {s: [b["close"] for b in feed.candles(s, 60)] for s in held}
        return correlation.diversification({s: c for s, c in series.items() if len(c) >= 31})
    except Exception as exc:  # 상관관계가 없다고 랩을 세우지 않는다
        return {"unavailable": f"{type(exc).__name__}: {exc}"}


def did_fill(rec: dict) -> bool:
    """이 기록이 실제로 장부를 움직였나. 상태 문자열이 아니라 체결 수량으로 센다.

    상태는 FILLED / PARTIALLY_FILLED / ASSUMED 로 갈리는데 셋 다 장부가 움직인
    것이다. `status == "FILLED"` 로만 세면 부분체결이 '체결 0건'으로 보인다.
    """
    return float(rec.get("filled_qty") or 0) > 0


def _filled(fill: dict, symbol: str) -> dict:
    """체결 기록. **요청한 것이 아니라 실제로 체결된 것**을 적는다.

    brain 이 10주를 요청해도 브로커는 시장 단위에 맞춰 잘라내고, 전량 매도는 보유량까지만
    나간다. 요청 수량만 남겨 두면 장부와 원장이 왜 다른지 나중에 설명할 수가 없다.

    증권사 주문번호가 특히 중요하다. 그게 없으면 우리 기록 한 줄과 증권사 원장 한 줄을
    맞춰 볼 방법이 없다 — 주문이 실제로 나갔는지를 영원히 확인 못 한다.
    """
    sent = fill.get("broker") or {}
    conf = fill.get("confirm") or {}
    # 상태는 창구가 말한 것을 적는다. 전에는 무조건 FILLED 였고, 접수만 된 주문도
    # 체결로 남았다 — 그러면 우리 기록과 증권사 원장이 왜 다른지 설명할 수 없다.
    # ASSUMED 는 확인을 지원하지 않는 창구라 요청대로 가정했다는 뜻이다.
    out = {
        "status": conf.get("state") or "FILLED",
        "open_qty": conf.get("open_qty"),                   # 아직 남은 미체결 수량
        "confirm_detail": conf.get("detail"),
        "filled_qty": fill.get("qty"),                      # 실제 체결 수량
        "fill_price": fill.get("price"),
        "amount": fill.get("cost", fill.get("proceeds")),   # 수수료·세금 포함 금액
        "realized_pnl": fill.get("realized_pnl"),
        "order_no": sent.get("ord_no"),                     # 증권사 주문번호 — 원장 대조의 열쇠
        "venue": sent.get("venue"),
        "broker_response": sent or None,                    # 주문번호 필드명이 바뀌어도 원본은 남는다
    }
    if C.market_of(symbol) == "US":
        # 환산율을 안 적으면 원화 금액을 나중에 재현할 수 없다.
        out["usd_krw"] = C.USD_KRW
    if fill.get("remainder"):
        out["remainder"] = fill["remainder"]   # 따로 보낸 소수점 부분 — 거부됐으면 그 이유
    return out


def with_theses(snapshot: dict) -> dict:
    """보유마다 마지막으로 산 이유(bought_because)와 틀렸다고 볼 조건(wrong_if)을 붙인다.

    LLM 은 처음 낸 '사라'를 '팔라'로 바꾸려면 훨씬 많은 반대 근거를 요구한다(보유 편향).
    살 때 적은 조건을 매 사이클 눈앞에 둔다. 체결된 매수만 센다 — 거부된 매수의 이유는 보유의 이유가 아니다.
    """
    bought = {r["symbol"]: r for r in journal.read("decisions")
              if r.get("action") == "BUY" and did_fill(r)}
    for pos in snapshot["positions"]:
        rec = bought.get(pos["symbol"])
        if rec:
            pos["bought_because"] = rec.get("reason") or ""
            pos["wrong_if"] = rec.get("invalidation") or ""
    return snapshot


def enforce_stop_loss(broker, prices: dict[str, float]) -> list[dict]:
    """손절선을 넘긴 보유를 전량 정리한다. brain 에게 묻지 않는다 — 사람이 정한 경계다.

    매도가 실패해도 랩은 서지 않는다. 실패했다는 사실을 기록하고 다음 사이클에 다시 시도한다
    (보유가 남아 있으면 다음 사이클에도 같은 종목이 다시 걸린다).
    """
    out = []
    for hit in broker.stop_loss_breaches(prices):
        rec = {"symbol": hit["symbol"], "action": "SELL", "sleeve": hit["sleeve"],
               "quantity": hit["qty"], "confidence": None, "forced": "stop_loss",
               "reason": f"손절 가드레일 {C.STOP_LOSS_PCT}% — 평가손익 {hit['pnl_pct']}%",
               "price": round(hit["price"], 1), "brain": "guardrail", "mode": broker.mode}
        try:
            fill = broker.sell(hit["symbol"], hit["qty"], hit["price"])
            rec.update(_filled(fill, hit["symbol"]))
        except bk.Rejected as exc:
            rec.update(status="REJECTED", reason_rejected=str(exc))
        except Exception as exc:
            rec.update(status="ERROR", reason_rejected=f"{type(exc).__name__}: {exc}")
        journal.jot("incidents", {"kind": "stop_loss", "symbol": hit["symbol"],
                                  "pnl_pct": hit["pnl_pct"], "status": rec["status"]})
        out.append(journal.jot("decisions", rec))
        broker.save()   # 체결 직후에 남긴다 — 여기서 죽으면 판 사실이 사라진다
    return out


def _react(broker, prices: dict[str, float], base: dict[str, float]) -> str:
    """보유 시세 한 번으로 사건을 잰다. 판단이 필요한 사건이면 그 이유, 아니면 빈 문자열."""
    if broker.check_kill_switch(prices):
        journal.jot("incidents", {"kind": "kill_switch", "detail": "감시 중 당일 손실 한도"})
        return "kill_switch"
    if enforce_stop_loss(broker, prices):
        return "stop_loss"            # 현금이 생겼다 — 무엇을 할지는 brain 이 정한다

    for pos in broker.positions.values():
        now = prices.get(pos.symbol)
        if not now:
            continue
        pnl = (now - pos.avg) / pos.avg * 100
        if pnl >= C.TAKE_PROFIT_PCT:
            journal.jot("incidents", {"kind": "take_profit_reached",
                                      "symbol": pos.symbol, "pnl_pct": round(pnl, 2)})
            return f"take_profit:{pos.symbol}"
        first = base.setdefault(pos.symbol, now)
        jolt = (now - first) / first * 100
        if abs(jolt) >= C.WATCH_JOLT_PCT:
            journal.jot("incidents", {"kind": "price_jolt", "symbol": pos.symbol,
                                      "detail": f"감시 중 {jolt:+.2f}%"})
            return f"jolt:{pos.symbol}"
    return ""


JEV_EVERY = 60        # JEV 에게 묻는 간격(초) — 1분봉 하나에 한 번
_jev_error = ""


def _jev_shadow(broker, feed, prices: dict[str, float]) -> None:
    """JEV 에게 보유 매도 여부를 묻고 기록만 한다(jev.py). 실패해도 감시는 계속 간다.

    키가 틀렸거나 TypeSafe 가 죽으면 매분 같은 실패가 난다 — 바뀔 때만 남긴다.
    """
    global _jev_error
    if not C.TYPESAFE_API_KEY:
        return
    try:
        jev.shadow(with_theses(broker.snapshot(prices)), feed, prices)
        _jev_error = ""
    except Exception as exc:
        msg = f"{type(exc).__name__}: {str(exc)[:160]}"
        if msg != _jev_error:
            journal.jot("incidents", {"kind": "jev_failed", "detail": msg})
        _jev_error = msg


def _held(broker, feed) -> list[str]:
    # 닫힌 시장의 보유는 보지 않는다. 미장 시간에 국장 보유를 어제 종가로 재면
    # 익절·손절이 계속 다시 걸려 LLM 을 밤새 깨우고, 닫힌 시장에 주문을 낸다.
    return [p.symbol for p in broker.positions.values() if data.feed_open_for(feed, p.symbol)]


def _rest_prices(feed, held: list[str]) -> dict[str, float]:
    if not held:
        return {}
    try:
        return {s: v for s, v in feed.prices(held).items() if v > 0 and s in held}
    except Exception:
        return {}                     # 조회 실패는 사건이 아니다


def watch(broker, feed, seconds: int) -> str:
    """사이클 사이를 자지 않고 시세를 본다. 사람이 화면 앞에 앉아 있는 자리다.

    여기서는 LLM 을 부르지 않는다 — 비용이 0 이고, 손절 반응이 다음 사이클(최대 15분)이
    아니라 체결 한 건으로 줄어든다. 판단이 필요한 사건을 만나면 남은 시간을 버리고
    그 이유를 돌려준다. 무사히 다 기다렸으면 빈 문자열이다.

    토스 키가 있으면 웹소켓 실시간 체결을 받아 **체결마다** 잰다. 합성 시장이나
    웹소켓을 못 쓸 때만 WATCH_SECONDS 마다 REST 로 묻는다.
    """
    stream = feed.trade_stream() if hasattr(feed, "trade_stream") else None
    if stream is None:
        return _watch_poll(broker, feed, seconds)
    try:
        return _watch_stream(broker, feed, stream, seconds)
    finally:
        stream.close()                # 계정당 연결 2개 한도 — 남겨 두면 다음 연결이 밀어낸다


def _watch_poll(broker, feed, seconds: int) -> str:
    deadline = time.time() + seconds
    base: dict[str, float] = {}
    next_jev = 0.0
    while time.time() < deadline:
        time.sleep(min(C.WATCH_SECONDS, max(0.0, deadline - time.time())))
        held = _held(broker, feed)
        if not held:
            continue                      # 들고 있는 게 없으면 볼 것도 없다
        prices = _rest_prices(feed, held)
        if not prices:
            continue
        if not feed.is_open():
            return "market_closed"
        woke = _react(broker, prices, base)
        if woke:
            return woke
        if time.time() >= next_jev:
            next_jev = time.time() + JEV_EVERY
            _jev_shadow(broker, feed, prices)
    return ""


STREAM_RECHECK = 60   # 볼 종목(열린 시장의 보유)을 다시 정하는 간격. 가격 반응과는 무관하다.


def _watch_stream(broker, feed, stream, seconds: int) -> str:
    """체결이 올 때마다 잰다. 끊기면 그 사이는 REST 폴링으로 메우고 1→2→4… 초 뒤 다시 붙는다."""
    import random
    deadline = time.time() + seconds
    base: dict[str, float] = {}
    prices: dict[str, float] = {}
    checked, backoff, next_jev = 0.0, 1.0, 0.0
    while time.time() < deadline:
        try:
            if time.time() - checked >= STREAM_RECHECK or stream.ws is None:
                checked = time.time()
                if not feed.is_open():
                    return "market_closed"
                held = _held(broker, feed)
                if stream.ws is None or set(held) != stream.subscribed:
                    # 웹소켓은 첫 시세를 주지 않는다 — 시작가는 REST 로 잡고 한 번 잰다.
                    prices = _rest_prices(feed, held)
                    woke = _react(broker, prices, base) if prices else ""
                    if woke:
                        return woke
                    if stream.ws is None:
                        if held:
                            stream.open(held)
                    else:
                        stream.subscribe(held)
            if stream.ws is None:          # 열린 시장에 보유가 없다 — 볼 것이 없다
                time.sleep(max(0.0, min(deadline, checked + STREAM_RECHECK) - time.time()))
                continue
            tick = stream.next_tick(timeout=max(0.05, min(1.0, deadline - time.time())))
            if tick is None:
                continue
            sym, px = tick
            if px <= 0 or sym not in stream.subscribed:
                continue
            backoff = 1.0
            prices[sym] = px
            woke = _react(broker, prices, base)
            if woke:
                return woke
            if time.time() >= next_jev:
                next_jev = time.time() + JEV_EVERY
                _jev_shadow(broker, feed, prices)
        except Exception as exc:
            if backoff == 1.0:            # 연속 실패는 처음 한 번만 남긴다 — 기록이 묻히지 않게
                journal.jot("incidents", {"kind": "ws_disconnected",
                                          "detail": f"{type(exc).__name__}: {str(exc)[:160]}"})
            stream.close()
            # 다시 붙기 전까지 손을 놓지 않는다 — 그 사이는 WATCH_SECONDS 마다 REST 로 본다.
            wait = min(backoff * (1 + random.random() * 0.2), max(0.0, deadline - time.time()))
            woke = _watch_poll(broker, feed, wait)
            if woke:
                return woke
            backoff = min(backoff * 2, 60.0)
    return ""


def cycle(broker, feed, mlf=None, step: int | None = None, with_news: bool = True) -> dict:
    """한 사이클: 관측 → 판단 → 집행 → 기록. 어떤 단계가 죽어도 랩은 다음 사이클로 간다."""
    active = [s for s in C.UNIVERSE if data.feed_open_for(feed, s)]
    prices = feed.prices(active)
    broker.roll_day(prices)
    snapshot = broker.snapshot(prices)
    snapshot["diversification"] = held_correlation(broker, feed, active)

    killed = broker.check_kill_switch(prices)
    if killed:
        journal.jot("incidents", {"kind": "kill_switch", "detail": killed,
                                  "equity": snapshot["equity"]})

    # 손절은 brain 보다 먼저다. 경계는 판단을 기다리지 않는다.
    active_prices = {s: prices.get(s, 0) for s in active}
    results = enforce_stop_loss(broker, active_prices)
    if results:
        # 손절이 보유와 현금을 바꿨다. 위에서 뜬 스냅샷은 이제 거짓이다 — 그걸 그대로
        # 넘기면 brain 은 방금 정리된 보유를 아직 있다고 보고 없는 것을 팔라고 하며,
        # validate 도 팔아서 생긴 현금을 모른 채 한도를 계산한다. 다시 뜬다.
        # 손절은 드물게 일어나므로 이 재조회 비용은 사이클마다 나가지 않는다.
        snapshot = broker.snapshot(prices)
        snapshot["diversification"] = held_correlation(broker, feed, active)

    observations = data.observe(feed, active, with_news=with_news)
    verdict = brain.decide(with_theses(snapshot), observations, recent_history(feed, symbols=active))
    orders = brain.validate(verdict.get("decisions", []), snapshot, active_prices,
                            universe=active)

    for d in orders:
        sym = d["symbol"]
        price = prices.get(sym, 0)
        rec = {"symbol": sym, "action": d["action"], "sleeve": d["sleeve"],
               "quantity": d["quantity"], "confidence": d.get("confidence"),
               "reason": d.get("reason", "")[:400], "price": round(price, 1),
               "brain": verdict.get("brain"), "mode": broker.mode}
        if d["action"] == "BUY":
            rec["invalidation"] = str(d.get("invalidation") or "")[:300]   # 보유하는 동안 다시 보여 준다
        try:
            fill = (broker.buy(sym, d["sleeve"], d["quantity"], price) if d["action"] == "BUY"
                    else broker.sell(sym, d["quantity"], price))
            rec.update(_filled(fill, sym))
        except bk.Rejected as exc:
            rec.update(status="REJECTED", reason_rejected=str(exc))
        except Exception as exc:  # 브로커가 예상 못 한 이유로 죽어도 랩은 계속 돈다
            rec.update(status="ERROR", reason_rejected=f"{type(exc).__name__}: {exc}")
            journal.jot("incidents", {"kind": "order_error", "symbol": sym,
                                      "trace": traceback.format_exc()[-800:]})
        results.append(journal.jot("decisions", rec))
        # 주문 하나마다 장부를 남긴다. 사이클 끝에 한 번만 저장하면, 체결과 저장 사이에
        # 관측·판단·다음 주문이 다 들어가서 1분 넘는 구간이 생긴다. 그 사이에 프로세스가
        # 죽으면 증권사에는 체결이 남고 우리 장부에는 안 남는다 — 그 다음부터 모든
        # 숫자가 거짓말이 된다(이미 쓴 현금을 남아 있다고 여긴다).
        broker.save()

    prices = feed.prices(active)
    after = broker.snapshot(prices)
    broker.save()

    journal.jot("cycles", {
        "mode": broker.mode, "brain": verdict.get("brain"),
        "market_view": verdict.get("market_view", "")[:600],
        "lesson": verdict.get("lesson", "")[:400],
        "watchlist": verdict.get("watchlist", [])[:8],
        "proposed": len(verdict.get("decisions", [])), "executed": len(results),
        "filled": sum(1 for r in results if did_fill(r)),
        "equity": after["equity"], "day_return_pct": after["day_return_pct"],
        "usage": verdict.get("usage", {}), "error": verdict.get("error"),
    })
    brain.remember_lesson(verdict.get("lesson", ""), verdict.get("brain", ""))
    journal.log_metrics(mlf, {
        "equity": after["equity"],
        "day_return_pct": after["day_return_pct"],
        "stable_equity": after["sleeves"]["STABLE"]["equity"],
        "aggressive_equity": after["sleeves"]["AGGRESSIVE"]["equity"],
        "filled_orders": sum(1 for r in results if did_fill(r)),
    }, step=step)

    return {"snapshot": after, "verdict": verdict, "decisions": orders, "results": results}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ai_trader.loop", description="다크랩 매매 루프")
    ap.add_argument("--paper", action="store_true", help="모의 계좌로 실행 (기본값)")
    ap.add_argument("--live", action="store_true",
                    help="실계좌 — 국내·해외 모두 토스로 주문 (AI_TRADER_LIVE=1 필요)")
    ap.add_argument("--live-data", action="store_true",
                    help="모의투자: 페이퍼 계좌 + 토스 실시세 (주문은 안 나간다)")
    ap.add_argument("--once", action="store_true", help="한 사이클만 돌고 종료")
    ap.add_argument("--no-news", action="store_true", help="뉴스 수집 건너뛰기")
    args = ap.parse_args(argv)

    paper = not args.live
    broker = bk.make_broker(paper=paper)
    feed = data.make_feed(paper=paper, live_data=args.live_data)
    if args.live:
        # 내부 장부가 실계좌와 어긋나면 가드레일이 허구 위에서 계산된다. 시작 전에 맞춘다.
        try:
            synced = broker.sync()
            print(f"[darklab] 실계좌 동기화: 보유 {synced['positions']}종목 "
                  f"현금 {synced['cash']:,}원 {synced['by_market']}")
        except Exception as exc:
            journal.jot("incidents", {"kind": "sync_failed", "detail": str(exc)[:300]})
            print(f"[darklab] 중단 — {exc}")
            return 1

    brain_name = C.brain_name()
    print(f"[darklab] broker={broker.mode} feed={feed.source} brain={brain_name}")

    with journal.mlflow_run("darklab-loop", params={
            "broker": broker.mode, "feed": feed.source, "model": brain_name,
            "sleeves": C.SLEEVES, "universe": len(C.UNIVERSE)}) as mlf:
        step, was_open = 0, True
        while True:
            if not feed.is_open():
                # 장이 닫힌 동안의 가격은 어제 종가다. 그걸로 판단시키면 없는 매매를 만든다.
                if was_open:  # 마감 순간에만 남긴다 — 15분마다 쌓으면 킬스위치 기록이 묻힌다
                    journal.jot("incidents", {"kind": "market_closed", "source": feed.source})
                was_open = False
                print("[darklab] 장 마감 — 사이클 건너뜀")
                if args.once:
                    return 0
                time.sleep(C.CYCLE_SECONDS)   # 닫힌 장은 들여다볼 것이 없다
                continue
            if args.live and not was_open:
                # 미체결로 남긴 지정가가 그 뒤에 체결됐거나 장 마감에 취소됐을 수 있다.
                # 시작할 때 한 번만 맞추면 며칠 도는 동안 장부가 원장과 계속 벌어진다.
                try:
                    broker.sync()
                except Exception as exc:
                    journal.jot("incidents", {"kind": "sync_failed", "detail": str(exc)[:300]})
                    print(f"[darklab] 장 시작 동기화 실패 — 사이클 건너뜀: {exc}")
                    time.sleep(C.CYCLE_SECONDS)
                    continue
            was_open = True
            started = time.time()
            try:
                out = cycle(broker, feed, mlf, step=step, with_news=not args.no_news)
                journal.note("daily_log",
                             f"cycle {step} · {out['verdict'].get('brain')}",
                             (out["verdict"].get("market_view", "") + "\n\n" +
                              journal.cycle_report(out["snapshot"], out["decisions"], out["results"])))
                print(f"[darklab] cycle {step}: 자산 {out['snapshot']['equity']:,}원 "
                      f"({out['snapshot']['day_return_pct']:+.2f}%), "
                      f"체결 {sum(1 for r in out['results'] if r['status'] == 'FILLED')}건")
            except Exception:
                journal.jot("incidents", {"kind": "cycle_crash",
                                          "trace": traceback.format_exc()[-1500:]})
                print("[darklab] 사이클 실패 — 기록하고 계속 간다")
            step += 1
            if args.once:
                return 0
            # 다음 판단까지 자지 않고 본다. 사건이 나면 남은 시간을 버리고 바로 깨운다.
            # 사이클에 쓴 시간을 빼야 CYCLE_SECONDS 가 '주기'가 된다. 안 빼면 판단에
            # 걸린 48초가 매번 더해져, 60초로 맞춰도 실제로는 108초마다 돈다.
            woke = watch(broker, feed, max(0.0, C.CYCLE_SECONDS - (time.time() - started)))
            if woke:
                print(f"[darklab] 감시 중 사건 — {woke} · 판단을 앞당긴다")


if __name__ == "__main__":
    raise SystemExit(main())
